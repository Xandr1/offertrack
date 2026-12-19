#!/usr/bin/env python3
"""Resolve OS package updates for the checked-out application base images."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPONENTS = ("core-api", "web", "ai-service")
TAGS = {
    "core-api": r"eclipse-temurin:(25\.\d+\.\d+(?:\.\d+)?_\d+)-jre-alpine-3\.23",
    "web": r"node:(24\.\d+\.\d+)-bookworm-slim",
    "ai-service": r"python:(3\.11\.\d+)-slim-trixie",
}
SUITES = {"web": "bookworm", "ai-service": "trixie"}
DIGEST = r"sha256:[0-9a-f]{64}"
INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
MANIFEST_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
CORE_FLOORS = {
    "brotli-libs": "1.2.1-r0",
    "busybox": "1.37.0-r34",
    "busybox-binsh": "1.37.0-r34",
    "ssl_client": "1.37.0-r34",
    "libcrypto3": "3.5.10-r0",
    "libexpat": "2.8.5-r0",
    "libfontenc": "1.1.10-r0",
    "libssl3": "3.5.10-r0",
    "musl-utils": "1.2.5-r24",
    "openssl": "3.5.10-r0",
    "p11-kit": "0.26.2-r0",
    "p11-kit-trust": "0.26.2-r0",
    "zlib": "1.4-r0",
}
DEBIAN_REQUIRED = {
    "web": {"libpcre2-8-0", "perl-base"},
    "ai-service": {
        "gzip",
        "libpcre2-8-0",
        "libsqlite3-0",
        "libssl3t64",
        "openssl",
        "openssl-provider-legacy",
        "perl-base",
    },
}
SNAPSHOT_ARGS = ("DEBIAN_SNAPSHOT", "DEBIAN_SECURITY_SNAPSHOT")
ARCHIVES = ("debian", "debian-security")
TIMEOUT = 600


class RefreshError(RuntimeError):
    pass


def require(condition, message: str) -> None:
    if not condition:
        raise RefreshError(message)


def package_valid(name: str, version: str, alpine: bool) -> None:
    name_pattern = r"[a-zA-Z0-9][a-zA-Z0-9+_.-]*" if alpine else r"[a-z0-9][a-z0-9+.-]+"
    version_pattern = (
        r"[0-9][a-zA-Z0-9._+]*-r[0-9]+"
        if alpine
        else r"(?:[0-9]+:)?[0-9](?:[a-zA-Z0-9.+~-]*[a-zA-Z0-9.+~])?"
    )
    require(
        len(name) <= 128 and re.fullmatch(name_pattern, name), "Invalid package name"
    )
    require(
        len(version) <= 256 and re.fullmatch(version_pattern, version),
        f"Invalid version for {name}",
    )


def timestamp(value: str) -> str:
    require(
        isinstance(value, str) and re.fullmatch(r"\d{8}T\d{6}Z", value),
        "Invalid snapshot timestamp",
    )
    try:
        dt.datetime.strptime(value, "%Y%m%dT%H%M%SZ")
    except ValueError as error:
        raise RefreshError(f"Invalid snapshot timestamp: {value}") from error
    return value


def unique_json(raw: str):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=object_pairs)


def image_index(data, expected: str | None = None) -> str:
    require(
        isinstance(data, dict) and data.get("schemaVersion") == 2, "Invalid image index"
    )
    digest = data.get("digest")
    require(
        isinstance(digest, str) and re.fullmatch(DIGEST, digest), "Missing index digest"
    )
    require(expected is None or digest == expected, "Pinned index digest mismatch")
    require(
        data.get("mediaType") in INDEX_TYPES,
        "Expected an immutable multi-platform index",
    )
    manifests = data.get("manifests")
    require(isinstance(manifests, list), "Missing index manifests")
    amd64 = []
    for manifest in manifests:
        require(isinstance(manifest, dict), "Invalid manifest descriptor")
        platform = manifest.get("platform")
        require(isinstance(platform, dict), "Missing manifest platform")
        if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
            require(
                manifest.get("mediaType") in MANIFEST_TYPES,
                "Invalid amd64 manifest type",
            )
            require(
                re.fullmatch(DIGEST, str(manifest.get("digest"))),
                "Invalid amd64 digest",
            )
            amd64.append(manifest)
    require(len(amd64) == 1, "Expected exactly one linux/amd64 image manifest")
    return digest


def inspect_image(layout: Layout, pinned: bool) -> str:
    reference = f"{layout.image}@{layout.digest}" if pinned else layout.image
    prefix = ["docker", "buildx", "imagetools", "inspect", reference, "--format"]
    data = unique_json(command([*prefix, "{{json .Manifest}}"], timeout=60).stdout)
    # The existing Web and AI pins are platform-specific manifests. Validate
    # their immutable digest and image config as well as the runtime itself.
    if (
        pinned
        and not layout.alpine
        and isinstance(data, dict)
        and data.get("mediaType") in MANIFEST_TYPES
    ):
        require(data.get("digest") == layout.digest, "Pinned manifest digest mismatch")
        config = unique_json(command([*prefix, "{{json .Image}}"], timeout=60).stdout)
        require(
            isinstance(config, dict)
            and config.get("os") == "linux"
            and config.get("architecture") == "amd64",
            "Pinned manifest is not linux/amd64",
        )
        return layout.digest
    return image_index(data, layout.digest if pinned else None)


def snapshots() -> dict[str, set[str]]:
    url = "https://snapshot.debian.org/mr/timestamp/"
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.geturl() == url, "Unexpected snapshot API redirect")
        raw = response.read(16 * 1024 * 1024 + 1)
    require(len(raw) <= 16 * 1024 * 1024, "Snapshot response exceeds size limit")
    data = unique_json(raw.decode("utf-8"))
    require(
        isinstance(data, dict) and isinstance(data.get("result"), dict),
        "Invalid snapshot response",
    )
    result = {}
    for archive in ARCHIVES:
        values = data["result"].get(archive)
        require(isinstance(values, list) and values, f"Missing {archive} timestamps")
        parsed = {timestamp(value) for value in values}
        require(len(parsed) == len(values), f"Duplicate {archive} timestamps")
        result[archive] = parsed
    return result


def source_file(suite: str, stamps: tuple[str, str]) -> str:
    return (
        f"Types: deb\nURIs: https://snapshot.debian.org/archive/debian/{stamps[0]}/\n"
        f"Suites: {suite} {suite}-updates\nComponents: main\n"
        "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg\nCheck-Valid-Until: no\n\n"
        f"Types: deb\nURIs: https://snapshot.debian.org/archive/debian-security/{stamps[1]}/\n"
        f"Suites: {suite}-security\nComponents: main\n"
        "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg\nCheck-Valid-Until: no\n"
    )


@dataclass(frozen=True)
class Layout:
    component: str
    path: Path
    original: bytes
    text: str
    newline: str
    image: str
    version: str
    digest: str
    packages: dict[str, str]
    package_span: tuple[int, int]
    stamps: tuple[str, str] | None

    @property
    def alpine(self) -> bool:
        return self.component == "core-api"


def parse_layout(component: str, path: Path, original: bytes) -> Layout:
    text = original.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    require(
        newline == "\n" or "\n" not in text.replace("\r\n", ""), "Mixed line endings"
    )
    text = text.replace("\r\n", "\n")
    require("\r" not in text, "Unsupported line ending")
    stages = re.findall(r"(?im)^\s*FROM[ \t]+([^\n]+)$", text)
    require(stages, "Missing FROM instruction")
    first = re.fullmatch(
        r"(?:--platform=linux/amd64[ \t]+)?("
        + TAGS[component]
        + r")@("
        + DIGEST
        + r")(?:[ \t]+AS[ \t]+base)?",
        stages[0],
        re.IGNORECASE,
    )
    require(first is not None, f"Unsupported pinned base for {component}")
    image, version, digest = first.groups()
    # Registry names, version tags and digests are literal, case-sensitive values.
    require(
        re.fullmatch(TAGS[component], image) and re.fullmatch(DIGEST, digest),
        "Invalid literal base reference",
    )
    expected_stages = {
        "core-api": [],
        "web": [
            "base AS build-base",
            "build-base AS dependencies",
            "dependencies AS builder",
            "--platform=linux/amd64 base AS runtime",
        ],
        "ai-service": ["base AS dependencies", "base AS runtime"],
    }
    require(
        [" ".join(stage.split()).lower() for stage in stages[1:]]
        == [stage.lower() for stage in expected_stages[component]],
        "Unsupported stage ancestry",
    )
    runtime_start = list(re.finditer(r"(?im)^\s*FROM[ \t]+", text))[-1].start()
    runtime = text[runtime_start:]
    require(
        len(re.findall(r"(?im)^\s*RUN[ \t]+", runtime)) == 1,
        "Unsupported runtime RUN layout",
    )
    if component == "core-api":
        require(stages[0] == f"{image}@{digest}", "Unsupported Core stage")
        java = tuple(map(int, version.replace("_", ".").split(".")))
        release = java[:-1] + (0,) * (5 - len(java)) + (java[-1],)
        require(
            release >= (25, 0, 5, 1, 2), "Java build is below the security baseline"
        )
        pattern = r"(?m)^RUN[ \t]+apk[ \t]+add[ \t]+--no-cache[ \t]+--upgrade[ \t]+\\\n(?P<packages>(?:[ \t]+[^\n]+\\\n)+?)(?=[ \t]+&&[ \t]+addgroup)"
        package_pattern = r"(['\"])([a-zA-Z0-9+_.-]+)>=([^'\"]+)\1[ \t]+\\"
        stamps = None
    else:
        expected_first = f"{image}@{digest} AS base"
        if component == "web":
            expected_first = "--platform=linux/amd64 " + expected_first
        require(
            " ".join(stages[0].split()) == expected_first,
            "Expected pristine named base",
        )
        first_end = text.index(stages[0]) + len(stages[0])
        second_from = re.search(r"(?im)^FROM\s+", text[first_end:])
        require(
            second_from is not None
            and not any(
                line.strip() and not line.lstrip().startswith("#")
                for line in text[
                    first_end : first_end + second_from.start()
                ].splitlines()
            ),
            "Base stage is not pristine",
        )
        pattern = r"(?m)^[ \t]+&& DEBIAN_FRONTEND=noninteractive apt-get install --yes --no-install-recommends[ \t]+\\\n(?P<packages>(?:[ \t]+[^\n]+\\\n)+?)(?=[ \t]+&& rm -rf /var/lib/apt/lists/\*)"
        package_pattern = r"()([a-z0-9+.-]+)=([^\s]+)[ \t]+\\"
        stamps_list = []
        for argument in SNAPSHOT_ARGS:
            matches = re.findall(rf"(?m)^ARG[ \t]+{argument}=([^\n]+)$", text)
            require(len(matches) == 1, f"Expected one {argument}")
            stamps_list.append(timestamp(matches[0]))
        stamps = tuple(stamps_list)
        # Compare the source recipe as shell tokens. The probe constructs its own
        # fixed sources file and never evaluates Dockerfile shell text.
        logical = re.sub(r"\\\n", " ", runtime)
        source = re.findall(
            r"(?m)printf\s+'%s\\n'\s+(.*?)\s*>\s*/etc/apt/sources.list.d/debian.sources",
            logical,
        )
        expected_source = source_file(
            SUITES[component], ("${DEBIAN_SNAPSHOT}", "${DEBIAN_SECURITY_SNAPSHOT}")
        )
        require(
            len(source) == 1 and shlex.split(source[0]) == expected_source.splitlines(),
            "Unsupported Debian source recipe",
        )
        require(
            logical.count("apt-get update") == 1
            and logical.count("apt-get install") == 1,
            "Unexpected APT command layout",
        )
        for unsafe in (
            "trusted=yes",
            "--allow-unauthenticated",
            "--allow-downgrades",
            "Verify-Peer=false",
            "Verify-Host=false",
            "deb.debian.org",
            "security.debian.org",
        ):
            require(unsafe not in text, f"Unsafe Debian option: {unsafe}")
        if component == "web":
            require(
                'require("node:tls").rootCertificates' in text
                and "> /etc/ssl/certs/ca-certificates.crt" in text,
                "Unsupported Web CA bootstrap",
            )
    matches = list(re.finditer(pattern, text))
    require(len(matches) == 1, "Unsupported package install layout")
    packages = {}
    for line in matches[0]["packages"].splitlines():
        match = re.fullmatch(package_pattern, line.strip())
        require(match is not None, "Unsupported package argument")
        _, name, value = match.groups()
        package_valid(name, value, component == "core-api")
        require(name not in packages, f"Duplicate package argument: {name}")
        packages[name] = value
    required = (
        set(CORE_FLOORS) - {"busybox-binsh", "ssl_client", "musl-utils"}
        if component == "core-api"
        else DEBIAN_REQUIRED[component]
    )
    require(required <= packages.keys(), "Missing required package constraint")
    if component == "core-api":
        require(
            len(re.findall(r"\bapk\s+add\b", text)) == 1
            and not re.search(r"\bapk\s+upgrade\b", text)
            and "--allow-untrusted" not in text,
            "Unsupported APK commands",
        )
    return Layout(
        component,
        path,
        original,
        text,
        newline,
        image,
        version,
        digest,
        packages,
        matches[0].span("packages"),
        stamps,
    )


def render(
    layout: Layout, packages: dict[str, str], stamps: tuple[str, str] | None
) -> bytes:
    if packages == layout.packages:
        return layout.original
    lines = []
    for name, value in sorted(packages.items()):
        package_valid(name, value, layout.alpine)
        argument = f"'{name}>={value}'" if layout.alpine else f"{name}={value}"
        lines.append(f"        {argument} \\\n")
    start, end = layout.package_span
    text = layout.text[:start] + "".join(lines) + layout.text[end:]
    if not layout.alpine:
        require(stamps is not None, "Missing Debian snapshots")
        for argument, value in zip(SNAPSHOT_ARGS, stamps):
            text = re.sub(
                rf"(?m)^(ARG[ \t]+{argument}=)[^\n]+$",
                rf"\g<1>{timestamp(value)}",
                text,
            )
    return text.replace("\n", layout.newline).encode("utf-8")


def command(
    args: list[str],
    *,
    input_text: str | None = None,
    allow_failure: bool = False,
    timeout: int = TIMEOUT,
):
    try:
        result = subprocess.run(
            args,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RefreshError(f"Timed out: {' '.join(args[:3])}") from error
    if not allow_failure and result.returncode:
        detail = (result.stderr or result.stdout).strip()[-1500:]
        raise RefreshError(
            f"Command failed ({result.returncode}): {' '.join(args[:3])}: {detail}"
        )
    return result


class Probe:
    def __init__(self, layout: Layout):
        self.layout = layout
        self.name = f"offertrack-runtime-refresh-{uuid.uuid4().hex}"
        self.apt_sources: dict[str, set[str]] = {}

    def exec(
        self, *args: str, input_text: str | None = None, allow_failure: bool = False
    ):
        options = ["-i"] if input_text is not None else []
        return command(
            ["docker", "exec", *options, self.name, *args],
            input_text=input_text,
            allow_failure=allow_failure,
        )

    def output(self, *args: str) -> str:
        return self.exec(*args).stdout

    def compare(self, first: str, second: str) -> int:
        if first == second:
            return 0
        if self.layout.alpine:
            result = self.output("apk", "version", "-t", first, second).strip()
            require(result in ("<", "=", ">"), "Unexpected apk comparison")
            return {"<": -1, "=": 0, ">": 1}[result]
        for op, value in (("lt", -1), ("gt", 1)):
            result = self.exec(
                "dpkg", "--compare-versions", first, op, second, allow_failure=True
            )
            require(
                result.returncode in (0, 1) and not result.stderr,
                "Invalid dpkg comparison",
            )
            if result.returncode == 0:
                return value
        return 0

    def verify_runtime(self) -> None:
        require(
            self.output("uname", "-m").strip() == "x86_64",
            "Incorrect runtime architecture",
        )
        os_release = self.output("cat", "/etc/os-release")
        if self.layout.alpine:
            require(
                re.search(r"(?m)^ID=alpine$", os_release)
                and self.output("cat", "/etc/alpine-release")
                .strip()
                .startswith("3.23."),
                "Incorrect Alpine release",
            )
            java = self.exec("java", "-version")
            expected = self.layout.version.replace("_", "+")
            require(
                re.search(
                    rf"\(build {re.escape(expected)}(?:-LTS)?\)",
                    java.stderr + java.stdout,
                ),
                "Java runtime does not match tag",
            )
            self.exec("sh", "-ec", "! command -v javac >/dev/null 2>&1")
            require(
                self.output("apk", "--print-arch").strip() == "x86_64",
                "Incorrect APK architecture",
            )
            repositories = {
                line.strip()
                for line in self.output("cat", "/etc/apk/repositories").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            }
            require(
                repositories
                == {
                    f"https://dl-cdn.alpinelinux.org/alpine/v3.23/{part}"
                    for part in ("main", "community")
                },
                "Unexpected Alpine repositories",
            )
        else:
            suite = SUITES[self.layout.component]
            require(
                re.search(r"(?m)^ID=debian$", os_release)
                and re.search(rf"(?m)^VERSION_CODENAME={suite}$", os_release),
                "Incorrect Debian suite",
            )
            require(
                self.output("dpkg", "--print-architecture").strip() == "amd64",
                "Incorrect dpkg architecture",
            )
            runtime = (
                self.output("node", "--version").strip()
                if self.layout.component == "web"
                else self.output("python", "--version").strip()
            )
            expected = (
                "v" + self.layout.version
                if self.layout.component == "web"
                else "Python " + self.layout.version
            )
            require(runtime == expected, "Runtime version does not match tag")
            self.exec(
                "sh",
                "-ec",
                "! command -v gcc >/dev/null 2>&1 && ! command -v make >/dev/null 2>&1",
            )

    def inventory(self) -> dict[str, str]:
        packages = {}
        if self.layout.alpine:
            records = self.output("cat", "/lib/apk/db/installed").strip().split("\n\n")
            rows = []
            for record in records:
                fields = {
                    key: re.findall(rf"(?m)^{key}:(.+)$", record)
                    for key in ("P", "V", "A")
                }
                require(
                    all(len(values) == 1 for values in fields.values()),
                    "Invalid APK inventory record",
                )
                rows.append((fields["P"][0], fields["V"][0], fields["A"][0]))
        else:
            rows = []
            for line in self.output(
                "dpkg-query",
                "-W",
                "-f=${Package}\t${Version}\t${Architecture}\t${db:Status-Status}\n",
            ).splitlines():
                fields = line.split("\t")
                require(
                    len(fields) == 4
                    and fields[3] in ("installed", "config-files", "not-installed"),
                    "Unexpected dpkg inventory state",
                )
                if fields[3] == "installed":
                    rows.append(tuple(fields[:3]))
        for name, value, architecture in rows:
            package_valid(name, value, self.layout.alpine)
            allowed = ("x86_64", "noarch") if self.layout.alpine else ("amd64", "all")
            require(
                architecture in allowed and name not in packages,
                f"Unsupported package architecture or duplicate: {name}",
            )
            packages[name] = value
        require(packages, "Empty installed package inventory")
        return packages


@contextlib.contextmanager
def probe(layout: Layout):
    instance = Probe(layout)
    # Explicitly blank Docker's proxy injection variables, and pass no host mounts
    # or credentials. The only root operations occur in this disposable container.
    proxy_args = [
        arg
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
        )
        for arg in ("--env", f"{name}=")
    ]
    try:
        command(
            [
                "docker",
                "run",
                "--detach",
                "--name",
                instance.name,
                "--rm",
                "--platform",
                "linux/amd64",
                "--user",
                "0:0",
                "--security-opt",
                "no-new-privileges",
                "--env",
                "LC_ALL=C",
                *proxy_args,
                "--entrypoint",
                "/bin/sh",
                f"{layout.image}@{layout.digest}",
                "-c",
                "sleep 3600",
            ]
        )
        instance.verify_runtime()
        yield instance
    finally:
        result = command(
            ["docker", "rm", "--force", instance.name], allow_failure=True, timeout=30
        )
        require(
            result.returncode == 0 or "No such container" in result.stderr,
            "Unable to clean up disposable probe",
        )


def no_regression(
    instance: Probe, before: dict[str, str], after: dict[str, str]
) -> None:
    for name, old in before.items():
        require(
            name in after and instance.compare(after[name], old) >= 0,
            f"Package removed or downgraded: {name}",
        )


def check_floors(
    instance: Probe, inventory: dict[str, str], floors: dict[str, str]
) -> None:
    for name, floor in floors.items():
        require(
            name in inventory and instance.compare(inventory[name], floor) >= 0,
            f"Unsatisfied package floor: {name}>={floor}",
        )


def apk_install(instance: Probe, floors: dict[str, str], *, simulate: bool = False):
    args = ["apk", "add", "--no-cache", "--upgrade"]
    if simulate:
        args.append("--simulate")
    result = instance.exec(
        *args,
        *(f"{name}>={value}" for name, value in sorted(floors.items())),
        allow_failure=simulate,
    )
    require(
        not re.search(r"(?m)^WARNING:", result.stderr),
        "APK reported a repository warning",
    )
    return result


def apk_candidates(instance: Probe, inventory: dict[str, str]) -> dict[str, str]:
    update = instance.exec("apk", "update")
    require(
        not update.stderr.strip() and "distinct packages available" in update.stdout,
        "APK indexes unavailable",
    )
    output = instance.output("apk", "version", "-l", "<").splitlines()
    require(
        output and re.fullmatch(r"Installed:\s+Available:\s*", output[0]),
        "Invalid APK version listing",
    )
    installed = {f"{name}-{value}": name for name, value in inventory.items()}
    candidates = {}
    for line in output[1:]:
        parts = line.split()
        require(
            len(parts) == 3 and parts[1] == "<" and parts[0] in installed,
            "Unexpected APK upgrade record",
        )
        name, value = installed[parts[0]], parts[2]
        package_valid(name, value, True)
        require(
            name not in candidates and instance.compare(value, inventory[name]) > 0,
            "Invalid APK upgrade candidate",
        )
        candidates[name] = value
    return candidates


@dataclass(frozen=True)
class Resolution:
    packages: dict[str, str]
    stamps: tuple[str, str] | None
    held: list[str]
    before: dict[str, str]
    after: dict[str, str]


def resolve_alpine(layout: Layout) -> Resolution:
    with probe(layout) as instance:
        for name, floor in CORE_FLOORS.items():
            if name in layout.packages:
                require(
                    instance.compare(layout.packages[name], floor) >= 0,
                    f"Lowered security floor: {name}",
                )
        pristine = instance.inventory()
        apk_install(instance, layout.packages)
        baseline = instance.inventory()
        no_regression(instance, pristine, baseline)
        check_floors(instance, baseline, CORE_FLOORS | layout.packages)
        candidates = apk_candidates(instance, baseline)
        floors = dict(layout.packages)
        held = []
        # Let APK solve each additional target against the accumulated constraints.
        for name, value in sorted(candidates.items()):
            trial = floors | {name: value}
            result = apk_install(instance, trial, simulate=True)
            output = result.stdout + result.stderr
            require(
                not re.search(r"\b(?:Purging|Removing|Downgrading)\b", output),
                f"APK planned an unsafe transaction for {name}",
            )
            if result.returncode:
                require(
                    "unable to select packages" in output
                    and "no such package" not in output,
                    f"APK simulation failed for {name}",
                )
                held.append(
                    f"{name} {value}: APK cannot install safely ({output.strip()[-300:]})"
                )
                continue
            floors = trial
    # Reproduce the rendered transaction on the pristine pinned base.
    with probe(layout) as instance:
        apk_install(instance, floors)
        actual = instance.inventory()
        no_regression(instance, baseline, actual)
        check_floors(instance, actual, CORE_FLOORS | floors)
    return Resolution(floors, None, held, baseline, actual)


def configure_apt(instance: Probe, stamps: tuple[str, str]) -> None:
    # A new base with additional source files needs explicit review before use.
    files = instance.output("ls", "-A", "/etc/apt/sources.list.d").splitlines()
    require(files == ["debian.sources"], "Unexpected APT source files")
    instance.exec(
        "sh",
        "-ec",
        "test ! -s /etc/apt/sources.list; test -r /usr/share/keyrings/debian-archive-keyring.gpg; rm -rf /var/lib/apt/lists/*",
    )
    if instance.layout.component == "web":
        instance.exec(
            "sh",
            "-ec",
            'mkdir -p /etc/ssl/certs; node -p \'require("node:tls").rootCertificates.join("\\n")\' > /etc/ssl/certs/ca-certificates.crt',
        )
    instance.exec("test", "-s", "/etc/ssl/certs/ca-certificates.crt")
    instance.exec(
        "tee",
        "/etc/apt/sources.list.d/debian.sources",
        input_text=source_file(SUITES[instance.layout.component], stamps),
    )
    result = instance.exec(
        "apt-get",
        "-o",
        "APT::Update::Error-Mode=any",
        "-o",
        "Acquire::Retries=0",
        "update",
    )
    require(
        not re.search(r"(?m)^[WE]:", result.stderr),
        "APT reported an index or signature warning",
    )
    suite = SUITES[instance.layout.component]
    instance.apt_sources = {
        f"https://snapshot.debian.org/archive/debian/{stamps[0]}": {
            f"{suite}/main",
            f"{suite}-updates/main",
        },
        f"https://snapshot.debian.org/archive/debian-security/{stamps[1]}": {
            f"{suite}-security/main"
        },
    }


def apt_install(instance: Probe, pins: dict[str, str], *, simulate: bool = False):
    options = ["-s"] if simulate else ["--yes"]
    args = ["apt-get", *options, "--no-remove", "--no-install-recommends", "install"]
    return instance.exec(
        *args,
        *(f"{name}={value}" for name, value in sorted(pins.items())),
        allow_failure=simulate,
    )


def apt_versions(instance: Probe, names: list[str]) -> dict[str, set[str]]:
    available = {name: set() for name in names}
    for line in instance.output("apt-cache", "madison", *names).splitlines():
        parts = [part.strip() for part in line.split("|")]
        require(len(parts) == 3 and parts[0] in available, "Invalid APT version record")
        name, version, origin = parts
        package_valid(name, version, False)
        fields = origin.split()
        require(
            len(fields) == 4 and fields[0].rstrip("/") in instance.apt_sources,
            "Unexpected APT version origin",
        )
        require(
            fields[1] in instance.apt_sources[fields[0].rstrip("/")]
            and fields[2] in ("amd64", "all")
            and fields[3] == "Packages",
            "Unexpected APT suite or architecture",
        )
        available[name].add(version)
    return available


def best_version(instance: Probe, versions: set[str]) -> str | None:
    best = None
    for value in sorted(versions):
        if best is None or instance.compare(value, best) > 0:
            best = value
    return best


def apt_upgrade(instance: Probe, *, simulate: bool = False):
    options = ["-s"] if simulate else ["--yes"]
    return instance.exec(
        "apt-get",
        *options,
        "--no-remove",
        "--no-install-recommends",
        "--with-new-pkgs",
        "upgrade",
    )


def safe_apt_simulation(result) -> None:
    require(
        result.returncode == 0, "APT cannot satisfy the mandatory package transaction"
    )
    require(
        not re.search(r"(?im)^Remv |will be DOWNGRADED|will be REMOVED", result.stdout),
        "APT planned a removal or downgrade",
    )


def resolve_debian(layout: Layout, archives: dict[str, set[str]]) -> Resolution:
    require(layout.stamps is not None, "Missing snapshots")
    stamps = tuple(max(archives[archive]) for archive in ARCHIVES)
    for archive, old in zip(ARCHIVES, layout.stamps):
        require(
            old in archives[archive], f"Unknown checked-out snapshot: {archive}/{old}"
        )
    with probe(layout) as instance:
        pristine = instance.inventory()
        configure_apt(instance, layout.stamps)
        available = apt_versions(instance, sorted(layout.packages))
        require(
            all(value in available[name] for name, value in layout.packages.items()),
            "Checked-out exact pin missing from its signed snapshots",
        )
        stale = [
            name
            for name, value in layout.packages.items()
            if name in pristine and instance.compare(pristine[name], value) > 0
        ]
        if stale:
            # A bot may bump the base past old exact pins. Resolve those pins
            # against current snapshots using the pristine inventory as a floor.
            print(
                f"{layout.component}: base is ahead of checked-out pins: {', '.join(sorted(stale))}"
            )
            baseline = pristine
        else:
            safe_apt_simulation(apt_install(instance, layout.packages, simulate=True))
            apt_install(instance, layout.packages)
            baseline = instance.inventory()
            no_regression(instance, pristine, baseline)
    with probe(layout) as instance:
        configure_apt(instance, stamps)
        available = apt_versions(instance, sorted(layout.packages))
        pins = {}
        for name, old in sorted(layout.packages.items()):
            candidate = best_version(instance, available[name])
            require(
                candidate is not None
                and instance.compare(candidate, old) >= 0
                and instance.compare(candidate, pristine.get(name, old)) >= 0,
                f"Cannot resolve mandatory pin without downgrade: {name}",
            )
            pins[name] = candidate
        safe_apt_simulation(apt_install(instance, pins, simulate=True))
        apt_install(instance, pins)
        safe_apt_simulation(apt_upgrade(instance, simulate=True))
        apt_upgrade(instance)
        actual = instance.inventory()
        no_regression(instance, baseline, actual)
        # Freeze every effective upgrade and any newly required package, including
        # inherited packages and dependencies upgraded by the original transaction.
        for name, value in actual.items():
            if (
                name not in baseline
                or instance.compare(value, baseline[name]) > 0
                or name in pins
            ):
                pins[name] = value
        available = apt_versions(instance, sorted(pins))
        require(
            all(value in available[name] for name, value in pins.items()),
            "Resolved pin missing from signed indexes",
        )
        held = []
        for name, values in apt_versions(instance, sorted(actual)).items():
            candidate = best_version(instance, values)
            if candidate is None:
                held.append(
                    f"{name} {actual[name]}: no candidate in the selected signed snapshots"
                )
            elif instance.compare(candidate, actual[name]) > 0:
                held.append(
                    f"{name} {actual[name]} -> {candidate}: held by APT upgrade policy or dependency constraints"
                )
            elif instance.compare(candidate, actual[name]) < 0:
                held.append(
                    f"{name} {actual[name]}: installed version exceeds available {candidate}"
                )
    if pins != layout.packages:
        with probe(layout) as instance:
            configure_apt(instance, stamps)
            safe_apt_simulation(apt_install(instance, pins, simulate=True))
            apt_install(instance, pins)
            require(
                instance.inventory() == actual,
                "Rendered exact pins did not reproduce resolved package inventory",
            )
    return Resolution(pins, stamps, held, baseline, actual)


@dataclass(frozen=True)
class Change:
    layout: Layout
    updated: bytes


def publish(changes: list[Change]) -> None:
    """Prepare all replacements and roll back completed replacements on failure."""
    require(bool(changes), "Missing write transaction")
    lock = changes[0].layout.path.parents[2] / ".runtime-refresh-write"
    lock.mkdir()
    staged = []
    published = []
    retained = set()

    def temporary(path: Path, content: bytes) -> Path:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".runtime-refresh-", delete=False
        ) as handle:
            result = Path(handle.name)
            try:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                result.unlink(missing_ok=True)
                raise
        try:
            result.chmod(path.stat().st_mode & 0o777)
        except BaseException:
            result.unlink(missing_ok=True)
            raise
        return result

    try:
        for change in changes:
            path = change.layout.path
            require(
                path.is_file()
                and not path.is_symlink()
                and path.read_bytes() == change.layout.original,
                f"Concurrent edit: {path}",
            )
            if change.updated != change.layout.original:
                new = temporary(path, change.updated)
                staged.append((change, new, None))
                backup = temporary(path, change.layout.original)
                staged[-1] = (change, new, backup)
        for change in changes:
            require(
                change.layout.path.read_bytes() == change.layout.original,
                f"Concurrent edit: {change.layout.path}",
            )
        for change, new, backup in staged:
            require(
                change.layout.path.read_bytes() == change.layout.original,
                f"Concurrent edit: {change.layout.path}",
            )
            os.replace(new, change.layout.path)
            published.append((change, backup))
        for change in changes:
            require(
                change.layout.path.read_bytes() == change.updated,
                f"Concurrent edit: {change.layout.path}",
            )
    except BaseException:
        failures = []
        for change, backup in reversed(published):
            try:
                require(
                    change.layout.path.read_bytes() == change.updated,
                    f"Concurrent edit during rollback: {change.layout.path}",
                )
                os.replace(backup, change.layout.path)
            except (OSError, RefreshError) as error:
                retained.add(backup)
                failures.append(f"{error}; original saved at {backup}")
        if failures:
            raise RefreshError("Rollback incomplete: " + "; ".join(failures))
        raise
    finally:
        for _, new, backup in staged:
            new.unlink(missing_ok=True)
            if backup is not None and backup not in retained:
                backup.unlink(missing_ok=True)
        lock.rmdir()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--check", action="store_true", help="Print proposed changes (default)"
    )
    modes.add_argument(
        "--write", action="store_true", help="Write all validated package updates"
    )
    parser.add_argument("--component", choices=COMPONENTS)
    args = parser.parse_args(argv)
    try:
        selected = (args.component,) if args.component else COMPONENTS
        layouts = []
        for component in selected:
            path = ROOT / "apps" / component / "Dockerfile"
            require(
                path.is_file() and not path.is_symlink(),
                f"Invalid Dockerfile path: {path}",
            )
            layouts.append(parse_layout(component, path, path.read_bytes()))
        archives = snapshots() if any(not layout.alpine for layout in layouts) else {}
        changes = []
        for layout in layouts:
            inspect_image(layout, pinned=True)
            digest = inspect_image(layout, pinned=False)
            print(
                f"{layout.component}: checked-out {layout.digest}, upstream {digest}"
                + (" (digest drift; Dependabot)" if digest != layout.digest else ""),
                flush=True,
            )
            if layout.alpine:
                resolution = resolve_alpine(layout)
            else:
                resolution = resolve_debian(layout, archives)
            updated = render(layout, resolution.packages, resolution.stamps)
            parse_layout(layout.component, layout.path, updated)
            for name in sorted(resolution.packages.keys() | resolution.after.keys()):
                old = layout.packages.get(name)
                new = resolution.packages.get(name)
                before = resolution.before.get(name, "(absent)")
                after = resolution.after[name]
                if old != new:
                    print(
                        f"  {name}: {before} -> {after}; constraint {old or '(inherited)'} -> {new}"
                    )
                elif before != after:
                    print(f"  {name}: {before} -> {after}; package dependency")
            if updated != layout.original and resolution.stamps is not None:
                for archive, old, new in zip(
                    ARCHIVES, layout.stamps, resolution.stamps
                ):
                    print(f"  {archive} snapshot: {old} -> {new}")
            for message in sorted(resolution.held):
                print(f"  Held: {message}")
            if updated == layout.original:
                print("  No OS package edits")
            changes.append(Change(layout, updated))
        if args.write:
            publish(changes)
        else:
            for change in changes:
                require(
                    change.layout.path.read_bytes() == change.layout.original,
                    f"Concurrent edit: {change.layout.path}",
                )
        return int(
            not args.write
            and any(change.updated != change.layout.original for change in changes)
        )
    except (RefreshError, OSError, ValueError, UnicodeError) as error:
        print(f"Runtime refresh failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
