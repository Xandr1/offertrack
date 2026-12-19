#!/usr/bin/env python3
"""Verify actual production container runtimes against the checked-out tags."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Independent runtime security baseline. Verify inherited packages as well as floors.
ALPINE_MINIMUMS = {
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
TAG_PATTERNS = {
    "core-api": r"eclipse-temurin:(25\.[0-9]+\.[0-9]+(?:\.[0-9]+)?_[0-9]+)-jre-alpine-3\.23",
    "web": r"node:(24\.[0-9]+\.[0-9]+)-bookworm-slim",
    "ai-service": r"python:(3\.11\.[0-9]+)-slim-trixie",
}


def expected_version(component: str, dockerfile: str) -> str:
    stages = re.findall(r"(?im)^[ \t]*FROM[ \t]+([^\n]+)", dockerfile)
    if not stages:
        raise ValueError(f"Missing {component} base tag")
    match = re.fullmatch(
        r"(?:--platform=linux/amd64\s+)?"
        + TAG_PATTERNS[component]
        + r"@sha256:[0-9a-f]{64}(?:\s+AS\s+base)?",
        stages[0].strip(),
    )
    if match is None:
        raise ValueError(f"Unsupported {component} base tag")
    version = match[1]
    if component == "core-api":
        release, build = version.split("_")
        parts = tuple(map(int, release.split(".")))
        if parts + (0,) * (4 - len(parts)) + (int(build),) < (25, 0, 5, 1, 2):
            raise ValueError("Core Java tag is below the security baseline")
        return version.replace("_", "+")
    return version


def container_output(container: str, *args: str) -> str:
    result = subprocess.run(
        ["docker", "exec", container, *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise ValueError(f"Runtime command failed: {args[0]}")
    return result.stdout + result.stderr


def verify(component: str, dockerfile: str, container: str) -> None:
    expected = expected_version(component, dockerfile)
    if component == "core-api":
        output = container_output(container, "java", "-version")
        releases = re.findall(r'(?m)^openjdk version "([^"\n]+)"', output)
        builds = re.findall(
            r"(?m)^OpenJDK Runtime Environment Temurin-(\S+) \(build ([^\s)]+)\)$",
            output,
        )
        if (
            releases != [expected.split("+")[0]]
            or len(builds) != 1
            or builds[0][0] != expected
            or builds[0][1] not in (expected, expected + "-LTS")
        ):
            raise ValueError("Core Java runtime version/build does not match tag")
        records = container_output(container, "cat", "/lib/apk/db/installed").split(
            "\n\n"
        )
        for name, minimum in ALPINE_MINIMUMS.items():
            versions = [
                re.findall(r"(?m)^V:(\S+)$", record)
                for record in records
                if re.findall(r"(?m)^P:(\S+)$", record) == [name]
            ]
            if len(versions) != 1 or len(versions[0]) != 1:
                raise ValueError(f"Missing or ambiguous Alpine package: {name}")
            installed = versions[0][0]
            if not re.fullmatch(r"[0-9][A-Za-z0-9._+]*-r[0-9]+", installed):
                raise ValueError(f"Malformed installed Alpine version: {name}")
            if container_output(
                container, "apk", "version", "-t", installed, minimum
            ).strip() not in ("=", ">"):
                raise ValueError(
                    f"Alpine package below minimum or comparison failed: {name}"
                )
    else:
        executable, prefix = (
            ("node", "v") if component == "web" else ("python", "Python ")
        )
        if (
            container_output(container, executable, "--version").strip()
            != prefix + expected
        ):
            raise ValueError(f"{component} runtime version does not match tag")


def main() -> int:
    if len(sys.argv) != 4:
        print("Expected Core, Web and AI container IDs", file=sys.stderr)
        return 1
    try:
        for component, container in zip(TAG_PATTERNS, sys.argv[1:]):
            verify(
                component,
                (ROOT / "apps" / component / "Dockerfile").read_text(encoding="utf-8"),
                container,
            )
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        # Native command output may contain environment or credential details.
        print(f"Runtime verification failed: {error}", file=sys.stderr)
        return 1
    print("Final runtime versions and all reviewed Alpine minima passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
