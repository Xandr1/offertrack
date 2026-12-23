from __future__ import annotations

import json
import datetime
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_MANAGER = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))[
    "packageManager"
]
PACKAGE_MANAGER_MATCH = re.fullmatch(r"pnpm@(.+)", PACKAGE_MANAGER)
if PACKAGE_MANAGER_MATCH is None:
    raise RuntimeError("Root packageManager must pin pnpm")
PNPM_VERSION = PACKAGE_MANAGER_MATCH.group(1)

POSTGRES_IMAGE = (
    "postgres:16.14-bookworm@"
    "sha256:c95fd5346040eba2de3c435e14874af18f5d681fb5848d4f081dbead0878af28"
)

# Reviewed security minima, independent of the current resolver and Dockerfiles.
ALPINE_MINIMUMS = {
    "brotli-libs": "1.2.1-r0",
    "busybox": "1.37.0-r34",
    "libcrypto3": "3.5.10-r0",
    "libexpat": "2.8.5-r0",
    "libfontenc": "1.1.10-r0",
    "libssl3": "3.5.10-r0",
    "openssl": "3.5.10-r0",
    "p11-kit": "0.26.2-r0",
    "p11-kit-trust": "0.26.2-r0",
    "zlib": "1.4-r0",
}
DEBIAN_PACKAGE_NAMES = {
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


def instructions(dockerfile: str) -> list[tuple[str, str]]:
    dockerfile = dockerfile.replace("\r\n", "\n")
    without_comments = re.sub(r"(?m)^[ \t]*#[^\n]*\n", "", dockerfile)
    logical = re.sub(r"\\[ \t]*\n", " ", without_comments)
    return [
        (verb.upper(), argument.strip())
        for verb, argument in re.findall(
            r"(?m)^[ \t]*([A-Za-z]+)[ \t]+([^\n]+)", logical
        )
    ]


def reviewed_apk_version(value: str) -> tuple[int, ...]:
    match = re.fullmatch(r"(\d+(?:\.\d+){1,3})-r(\d+)", value)
    if match is None:
        raise AssertionError(f"Unsupported version for reviewed Alpine floor: {value}")
    numbers = tuple(map(int, match[1].split(".")))
    return numbers + (0,) * (4 - len(numbers)) + (int(match[2]),)


def check_base_image(test: unittest.TestCase, component: str, dockerfile: str) -> None:
    commands = instructions(dockerfile)
    stages = [
        (index, shlex.split(argument))
        for index, (verb, argument) in enumerate(commands)
        if verb == "FROM"
    ]
    test.assertTrue(stages)
    first = stages[0][1]
    patterns = {
        "core-api": r"eclipse-temurin:(25\.\d+\.\d+(?:\.\d+)?_\d+)-jre-alpine-3\.23",
        "web": r"node:24\.\d+\.\d+-bookworm-slim",
        "ai-service": r"python:3\.11\.\d+-slim-trixie",
    }
    offset = int(component == "web")
    test.assertGreater(len(first), offset)
    if offset:
        test.assertEqual("--platform=linux/amd64", first[0])
    match = re.fullmatch(patterns[component] + r"@sha256:[0-9a-f]{64}", first[offset])
    test.assertIsNotNone(match, "Expected one official versioned, digest-pinned base")
    if component == "core-api":
        test.assertEqual(1, len(stages))
        test.assertEqual(1, len(first))
        release, build = match[1].split("_")
        parts = tuple(map(int, release.split(".")))
        test.assertGreaterEqual(
            parts + (0,) * (4 - len(parts)) + (int(build),), (25, 0, 5, 1, 2)
        )
        return
    test.assertEqual(["as", "base"], [token.lower() for token in first[offset + 1 :]])
    test.assertGreater(len(stages), 1)
    test.assertEqual(stages[0][0] + 1, stages[1][0], "External base must be pristine")
    expected = {
        "web": [
            ["base", "as", "build-base"],
            ["build-base", "as", "dependencies"],
            ["dependencies", "as", "builder"],
            ["--platform=linux/amd64", "base", "as", "runtime"],
        ],
        "ai-service": [["base", "as", "dependencies"], ["base", "as", "runtime"]],
    }
    test.assertEqual(
        expected[component],
        [[token.lower() for token in tokens] for _, tokens in stages[1:]],
    )
    runtime = commands[stages[-1][0] + 1 :]
    copies = [shlex.split(argument) for verb, argument in runtime if verb == "COPY"]

    def normalized_copy(arguments: list[str]) -> list[str]:
        return sorted(arg for arg in arguments if arg.startswith("--")) + [
            arg for arg in arguments if not arg.startswith("--")
        ]

    expected_copies = {
        "web": [
            [
                "--from=builder",
                "--chown=1000:1000",
                "/workspace/apps/web/.next/standalone/",
                "/app/",
            ],
            [
                "--from=builder",
                "--chown=1000:1000",
                "/workspace/apps/web/public/",
                "/app/apps/web/public/",
            ],
            [
                "--from=builder",
                "--chown=1000:1000",
                "/workspace/apps/web/.next/static/",
                "/app/apps/web/.next/static/",
            ],
        ],
        "ai-service": [
            ["--from=dependencies", "/opt/venv", "/opt/venv"],
            ["--chown=10001:10001", "app", "./app"],
            [
                "--chown=10001:10001",
                "--chmod=0555",
                "docker-entrypoint.sh",
                "/usr/local/bin/docker-entrypoint.sh",
            ],
        ],
    }
    test.assertCountEqual(
        [normalized_copy(copy) for copy in expected_copies[component]],
        [normalized_copy(copy) for copy in copies],
    )
    for verb, argument in runtime:
        if verb == "RUN":
            test.assertNotRegex(
                argument, r"(?:npm|pnpm|pip)\s+install\b|python\s+-m\s+venv\b"
            )


def check_apk_minimums(test: unittest.TestCase, dockerfile: str) -> None:
    runs = [argument for verb, argument in instructions(dockerfile) if verb == "RUN"]
    installs = [
        re.match(r"apk\s+add\s+([^&]+)&&", run)
        for run in runs
        if re.match(r"apk\s+add\b", run)
    ]
    test.assertEqual(1, len(installs))
    test.assertIsNotNone(installs[0])
    arguments = installs[0][1].split()
    test.assertCountEqual(
        ["--no-cache", "--upgrade"], [arg for arg in arguments if arg.startswith("--")]
    )
    packages = {}
    for argument in arguments:
        if argument.startswith("--"):
            continue
        match = re.fullmatch(
            r"(['\"])([a-zA-Z0-9][a-zA-Z0-9+_.-]*)>=([0-9][a-zA-Z0-9._+]*-r\d+)\1",
            argument,
        )
        test.assertIsNotNone(match, f"Expected a quoted APK floor: {argument}")
        test.assertNotIn(match[2], packages)
        packages[match[2]] = match[3]
    for name, minimum in ALPINE_MINIMUMS.items():
        test.assertIn(name, packages)
        test.assertGreaterEqual(
            reviewed_apk_version(packages[name]), reviewed_apk_version(minimum)
        )
    for name, minimum in {
        "busybox-binsh": "1.37.0-r34",
        "ssl_client": "1.37.0-r34",
        "musl-utils": "1.2.5-r24",
    }.items():
        if name in packages:
            test.assertGreaterEqual(
                reviewed_apk_version(packages[name]), reviewed_apk_version(minimum)
            )
    test.assertNotRegex("\n".join(runs), r"apk\s+upgrade\b|--allow-untrusted|/edge/")


def check_debian_packages(
    test: unittest.TestCase, component: str, dockerfile: str
) -> None:
    commands = instructions(dockerfile)
    for argument in ("DEBIAN_SNAPSHOT", "DEBIAN_SECURITY_SNAPSHOT"):
        values = [
            value.split("=", 1)[1]
            for verb, value in commands
            if verb == "ARG" and value.startswith(argument + "=")
        ]
        test.assertEqual(1, len(values))
        test.assertRegex(values[0], r"\A\d{8}T\d{6}Z\Z")
        datetime.datetime.strptime(values[0], "%Y%m%dT%H%M%SZ")
    runs = [argument for verb, argument in commands if verb == "RUN"]
    updates = [
        shlex.split(match[1])
        for run in runs
        for match in re.finditer(r"\bapt-get\s+update\s*([^&]*)&&", run)
    ]
    test.assertEqual([["--error-on=any"]], updates)
    installs = [
        match[1]
        for run in runs
        for match in re.finditer(r"\bapt-get\s+install\s+([^&]+)&&", run)
    ]
    test.assertEqual(1, len(installs))
    arguments = shlex.split(installs[0])
    test.assertCountEqual(
        ["--yes", "--no-remove", "--no-install-recommends"],
        [arg for arg in arguments if arg.startswith("--")],
    )
    packages = set()
    for argument in arguments:
        if argument.startswith("--"):
            continue
        match = re.fullmatch(
            r"([a-z0-9][a-z0-9+.-]+)=(?:[0-9]+:)?[0-9][a-zA-Z0-9.+~:-]*", argument
        )
        test.assertIsNotNone(
            match, f"Expected an exact Debian package version: {argument}"
        )
        test.assertNotIn(match[1], packages)
        packages.add(match[1])
    test.assertTrue(DEBIAN_PACKAGE_NAMES[component] <= packages)
    test.assertNotRegex(
        "\n".join(runs),
        r"apt-get\s+(?:dist-)?upgrade\b|--allow-downgrades|--allow-unauthenticated|trusted=yes",
    )
    source_commands = [
        match[1]
        for run in runs
        for match in re.finditer(
            r"printf\s+'%s\\n'\s+(.*?)\s*>\s*/etc/apt/sources.list.d/debian.sources",
            run,
        )
    ]
    test.assertEqual(1, len(source_commands))
    suite = {"web": "bookworm", "ai-service": "trixie"}[component]
    test.assertEqual(
        [
            "Types: deb",
            "URIs: https://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/",
            f"Suites: {suite} {suite}-updates",
            "Components: main",
            "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg",
            "Check-Valid-Until: no",
            "",
            "Types: deb",
            "URIs: https://snapshot.debian.org/archive/debian-security/${DEBIAN_SECURITY_SNAPSHOT}/",
            f"Suites: {suite}-security",
            "Components: main",
            "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg",
            "Check-Valid-Until: no",
        ],
        shlex.split(source_commands[0]),
    )


def read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def service_block(compose_text: str, service_name: str) -> str:
    match = re.search(
        rf"^  {re.escape(service_name)}:\s*$\n(.*?)(?=^  [a-zA-Z0-9_-]+:\s*$|^volumes:\s*$|\Z)",
        compose_text,
        flags=re.MULTILINE | re.DOTALL,
    )
    if match is None:
        raise AssertionError(f"Compose service {service_name!r} is missing")
    return match.group(1)


class ImageContractTest(unittest.TestCase):
    def test_web_is_a_pinned_standalone_multistage_image(self) -> None:
        dockerfile = read("apps/web/Dockerfile")
        runtime = dockerfile[dockerfile.rindex("FROM ") :]

        check_base_image(self, "web", dockerfile)
        self.assertIn(f"npm install --global pnpm@{PNPM_VERSION}", dockerfile)
        self.assertIn(f"pnpm --version | grep -Fx '{PNPM_VERSION}'", dockerfile)
        self.assertIn("pnpm install --frozen-lockfile", dockerfile)
        self.assertIn("ARG APP_ENV", dockerfile)
        self.assertIn("ARG NEXT_PUBLIC_API_URL", dockerfile)
        self.assertIn("pnpm --dir apps/web run build", dockerfile)
        self.assertIn("/workspace/apps/web/.next/standalone/ /app/", runtime)
        self.assertIn("/app/apps/web/public/", runtime)
        self.assertIn("/app/apps/web/.next/static/", runtime)
        self.assertIn("WORKDIR /app/apps/web", runtime)
        self.assertIn("USER 1000:1000", runtime)
        self.assertIn("HOSTNAME=0.0.0.0", runtime)
        self.assertIn("PORT=3000", runtime)
        self.assertIn('CMD ["node", "server.js"]', runtime)
        for build_only_path in (
            "/usr/local/lib/node_modules/npm",
            "/usr/local/lib/node_modules/corepack",
            "/opt/yarn-v1.22.22",
            "/usr/local/bin/npm",
            "/usr/local/bin/corepack",
        ):
            self.assertIn(build_only_path, runtime)
        self.assertNotIn("ARG APP_ENV", runtime)
        self.assertNotIn("ARG NEXT_PUBLIC_API_URL", runtime)
        self.assertNotRegex(runtime, r"(?m)^\s*ENV\s+.*(?:APP_ENV|NEXT_PUBLIC_API_URL)")

    def test_web_context_allowlist_is_repository_root_relative(self) -> None:
        dockerignore = read("apps/web/Dockerfile.dockerignore")
        patterns = [line.strip() for line in dockerignore.splitlines() if line.strip()]

        self.assertEqual("**", patterns[0])
        for expected in (
            "!package.json",
            "!pnpm-lock.yaml",
            "!pnpm-workspace.yaml",
            "!apps/",
            "!apps/web/",
            "!apps/web/Dockerfile",
            "!apps/web/Dockerfile.dockerignore",
            "!apps/web/package.json",
            "!apps/web/next.config.ts",
            "!apps/web/postcss.config.mjs",
            "!apps/web/tsconfig.json",
            "!apps/web/vendor/lucide-react-0.542.0.tgz",
            "!apps/web/app/**",
            "!apps/web/src/**",
            "!apps/web/public/**",
            "apps/web/**/*.test.*",
        ):
            self.assertIn(expected, patterns)
        self.assertFalse(any(pattern.startswith("!/") for pattern in patterns))
        self.assertIn("**/.env*", patterns)
        self.assertIn("**/.next/**", patterns)
        self.assertIn("**/node_modules/**", patterns)
        self.assertIn("**/playwright-report/**", patterns)
        self.assertEqual("apps/web/**/*.test.*", patterns[-1])

    def test_next_config_retains_roots_and_enables_standalone(self) -> None:
        config = read("apps/web/next.config.ts")
        self.assertIn('output: "standalone"', config)
        self.assertIn("outputFileTracingRoot: repoRoot", config)
        self.assertIn("turbopack: {", config)
        self.assertIn("root: repoRoot", config)

    def test_debian_runtime_apt_sources_are_frozen_and_verified(self) -> None:
        for app, suite in (
            ("web", "bookworm"),
            ("ai-service", "trixie"),
        ):
            with self.subTest(app=app):
                dockerfile = read(f"apps/{app}/Dockerfile")
                runtime = dockerfile[dockerfile.rindex("FROM ") :]
                check_debian_packages(self, app, dockerfile)
                self.assertIn(
                    "https://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/",
                    runtime,
                )
                self.assertIn(
                    "https://snapshot.debian.org/archive/debian-security/${DEBIAN_SECURITY_SNAPSHOT}/",
                    runtime,
                )
                self.assertIn(f"Suites: {suite} {suite}-updates", runtime)
                self.assertIn(f"Suites: {suite}-security", runtime)
                self.assertEqual(2, runtime.count("Types: deb"))
                self.assertEqual(2, runtime.count("Components: main"))
                self.assertEqual(2, runtime.count("Check-Valid-Until: no"))
                self.assertEqual(
                    2,
                    runtime.count(
                        "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg"
                    ),
                )
                self.assertLess(
                    runtime.index("> /etc/apt/sources.list.d/debian.sources"),
                    runtime.index("apt-get update"),
                )
                self.assertIn("--no-install-recommends", runtime)
                self.assertIn("rm -rf /var/lib/apt/lists/*", runtime)
                for insecure in (
                    "deb.debian.org",
                    "security.debian.org",
                    "trusted=yes",
                    "--allow-unauthenticated",
                    "Verify-Peer=false",
                    "Verify-Host=false",
                ):
                    self.assertNotIn(insecure, runtime)
        web = read("apps/web/Dockerfile")
        self.assertIn('require("node:tls").rootCertificates', web)
        self.assertIn("> /etc/ssl/certs/ca-certificates.crt", web)

    def test_core_is_a_runtime_only_pinned_jre_image(self) -> None:
        dockerfile = read("apps/core-api/Dockerfile")
        check_base_image(self, "core-api", dockerfile)
        self.assertIn(
            "COPY --chown=10001:10001 --chmod=0444 app.jar /app/app.jar",
            dockerfile,
        )
        self.assertIn("ENV SERVER_PORT=8080", dockerfile)
        self.assertIn("USER 10001:10001", dockerfile)
        self.assertIn('ENTRYPOINT ["java", "-jar", "/app/app.jar"]', dockerfile)
        self.assertNotIn("mvn", dockerfile.lower())
        self.assertNotIn("jdk", dockerfile.lower())

    def test_core_installs_quoted_alpine_package_minimums(self) -> None:
        check_apk_minimums(self, read("apps/core-api/Dockerfile"))

    def test_core_uses_boot_4_managed_security_dependencies(self) -> None:
        pom = read("apps/core-api/pom.xml")

        parent = ElementTree.fromstring(pom).find("{*}parent")
        self.assertIsNotNone(parent)
        self.assertEqual("org.springframework.boot", parent.findtext("{*}groupId"))
        self.assertEqual("spring-boot-starter-parent", parent.findtext("{*}artifactId"))
        self.assertEqual("4.0.11", parent.findtext("{*}version"))
        for starter in (
            "webmvc",
            "security-oauth2-client",
            "flyway",
            "webmvc-test",
            "security-test",
            "jooq",
        ):
            self.assertIn(
                f"<artifactId>spring-boot-starter-{starter}</artifactId>", pom
            )
        for override in (
            "spring-framework",
            "spring-security",
            "netty",
            "tomcat",
            "jackson-bom",
            "jackson-2-bom",
        ):
            self.assertNotIn(f"<{override}.version>", pom)
        self.assertNotIn("spring-boot-starter-classic", pom)
        self.assertNotIn("spring-boot-properties-migrator", pom)
        self.assertNotIn("spring-boot-jackson2", pom)
        self.assertNotIn("spring-boot-starter-jooq-test", pom)

    def test_core_java_baseline_matches_build_and_workflows(self) -> None:
        self.assertIn("<java.version>25</java.version>", read("apps/core-api/pom.xml"))
        for workflow, setup_count in (
            ("ci.yml", 3),
            ("deploy-staging.yml", 1),
            ("osv-scan.yml", 1),
        ):
            text = read(f".github/workflows/{workflow}")
            self.assertEqual(
                ["25"] * setup_count, re.findall(r"java-version:\s*(\d+)", text)
            )
            self.assertEqual(setup_count, text.count("distribution: temurin"))
        self.assertIn(
            '[[ "$JAVA_SPEC_VERSION" == "25" ]]',
            read("scripts/containers/build-images.sh"),
        )
        self.assertIn(
            "java.specification.version = 25",
            read("scripts/containers/tests/test-build-images-flow.sh"),
        )

    def test_maven_wrapper_distribution_has_official_sha256(self) -> None:
        wrapper = read("apps/core-api/.mvn/wrapper/maven-wrapper.properties")
        match = re.search(
            r"(?m)^distributionSha256Sum=([0-9a-f]{64})$",
            wrapper,
        )

        self.assertIsNotNone(match)
        self.assertEqual(
            "b0d9292f06c5faded31ddcb6cb69099f316d6fea40a7778624b259bad9fed18a",
            match.group(1) if match is not None else None,
        )

    def test_core_runtime_port_and_shutdown_fallbacks_are_explicit(self) -> None:
        application = read("apps/core-api/src/main/resources/application.yml")
        e2e = read("apps/core-api/src/main/resources/application-e2e.yml")
        smoke = read("apps/core-api/src/main/resources/application-container-smoke.yml")

        self.assertIn("port: ${PORT:${SERVER_PORT:8080}}", application)
        self.assertIn("shutdown: graceful", application)
        self.assertIn(
            "timeout-per-shutdown-phase: ${SPRING_LIFECYCLE_TIMEOUT_PER_SHUTDOWN_PHASE:10s}",
            application,
        )
        self.assertIn("port: ${PORT:${SERVER_PORT:18080}}", e2e)
        self.assertIn("include: readinessState,db", smoke)
        self.assertIn("show-components: always", smoke)
        self.assertIn("show-details: never", smoke)
        self.assertIn("enabled: ${SPRING_FLYWAY_ENABLED:true}", application)

    def test_ai_copies_only_an_isolated_virtual_environment(self) -> None:
        dockerfile = read("apps/ai-service/Dockerfile")
        runtime = dockerfile[dockerfile.rindex("FROM ") :]

        check_base_image(self, "ai-service", dockerfile)
        self.assertIn("python -m venv /opt/venv", dockerfile)
        self.assertIn("COPY --from=dependencies /opt/venv /opt/venv", runtime)
        self.assertNotRegex(runtime, r"COPY\s+--from=dependencies\s+/usr/local")
        self.assertIn("HOST=0.0.0.0", runtime)
        self.assertIn("PORT=8000", runtime)
        self.assertIn("USER 10001:10001", runtime)
        self.assertIn("EXPOSE 8000", runtime)
        self.assertIn("CMD []", runtime)
        self.assertEqual(2, dockerfile.count("pip uninstall --yes setuptools wheel"))
        self.assertEqual(2, dockerfile.count("pip uninstall --yes pip"))
        self.assertIn("rm -rf /var/lib/apt/lists/*", runtime)
        entrypoint = read("apps/ai-service/docker-entrypoint.sh")
        self.assertIn(
            'exec /opt/venv/bin/python -m uvicorn app.main:app --host "$HOST" --port "$PORT"',
            entrypoint,
        )

    def test_ai_context_final_denies_follow_app_allow_rule(self) -> None:
        dockerignore = read("apps/ai-service/Dockerfile.dockerignore")
        patterns = [
            line.strip()
            for line in dockerignore.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        app_allow_index = patterns.index("!app/**")

        for expected in (
            "app/**/.env*",
            "app/**/*.pem",
            "app/**/*.key",
            "app/**/*.p12",
            "app/**/*.pfx",
            "app/**/*credentials*.json",
            "app/**/*service-account*.json",
            "app/**/*service_account*.json",
            "app/**/test/",
            "app/**/tests/",
            "app/**/.pytest_cache/",
            "app/**/.ruff_cache/",
            "app/**/.mypy_cache/",
            "app/**/.pyright/",
            "app/**/__pycache__/",
            "app/**/test.py",
            "app/**/test_*.py",
            "app/**/*_test.py",
            "app/**/conftest.py",
        ):
            self.assertIn(expected, patterns)
            self.assertGreater(patterns.index(expected), app_allow_index)

        verifier = read("apps/ai-service/scripts/verify-runtime-image.sh")
        smoke = read("scripts/containers/run-smoke.sh")
        self.assertIn(".env.synthetic-canary", verifier)
        self.assertIn('application_root = Path("/app/app")', verifier)
        self.assertIn('application_root = Path("/app/app")', smoke)
        self.assertIn('for path in application_root.rglob("*")', verifier)
        self.assertIn('for path in application_root.rglob("*")', smoke)
        for package in ("pip", "setuptools", "wheel", "jaraco.context"):
            self.assertIn(f'"{package}"', verifier)


class BuildScriptContractTest(unittest.TestCase):
    def test_validation_occurs_before_any_docker_command(self) -> None:
        script = read("scripts/containers/build-images.sh")
        validation = script.index('node "$ENV_VALIDATOR"')
        first_docker = script.index("command -v docker")
        self.assertLess(validation, first_docker)
        self.assertIn('IMAGE_TAG="local"', script)
        self.assertIn("APP_ENV_SEEN=false", script)
        self.assertIn("API_URL_SEEN=false", script)
        self.assertIn("TAG_SEEN=false", script)

    def test_codegen_is_isolated_and_uses_docker_assigned_port(self) -> None:
        script = read("scripts/containers/build-images.sh")
        compose = read("compose.container-codegen.yml")

        self.assertIn('--env-file "$CODEGEN_ENV_FILE"', script)
        self.assertIn('--project-directory "$CODEGEN_RUNTIME_DIR"', script)
        self.assertIn(
            "env -u POSTGRES_DB -u POSTGRES_USER -u POSTGRES_PASSWORD docker compose",
            script,
        )
        self.assertNotRegex(script, r"(?m)^\s*(?:source|\.)\s+.*CODEGEN_ENV_FILE")
        self.assertIn("'POSTGRES_DB=offertrack_codegen'", script)
        self.assertIn("'POSTGRES_USER=offertrack_codegen'", script)
        self.assertIn(
            "'POSTGRES_PASSWORD=container-codegen-postgres-password-not-for-production'",
            script,
        )
        self.assertIn("port --index 1 codegen-postgres 5432", script)
        self.assertIn(r"^127\.0\.0\.1:([0-9]+)$", script)
        self.assertIn("target: 5432", compose)
        self.assertIn("host_ip: 127.0.0.1", compose)
        self.assertNotIn("published:", compose)
        self.assertNotRegex(compose, r'127\.0\.0\.1:0:5432|["\']0:5432')

    def test_core_packaging_command_and_jar_validation_are_exact(self) -> None:
        script = read("scripts/containers/build-images.sh")
        self.assertIn(
            'DATABASE_URL="jdbc:postgresql://127.0.0.1:${CODEGEN_PORT}/offertrack_codegen"',
            script,
        )
        self.assertIn('DB_USER="offertrack_codegen"', script)
        self.assertIn(
            'DB_PASSWORD="container-codegen-postgres-password-not-for-production"',
            script,
        )
        self.assertIn(
            '"${MAVEN_COMMAND[@]}" clean flyway:migrate package -DskipTests', script
        )
        self.assertIn("[[ ${#CORE_JARS[@]} -ne 1 ]]", script)
        self.assertIn("META-INF/MANIFEST.MF", script)
        self.assertIn("org.springframework.boot.loader.launch.JarLauncher", script)
        self.assertIn(
            "org/springframework/boot/loader/launch/JarLauncher.class", script
        )
        self.assertIn("Start-Class: com.offertrack.CoreApiApplication", script)
        self.assertIn(
            "BOOT-INF/classes/com/offertrack/CoreApiApplication.class", script
        )
        self.assertIn("^BOOT-INF/lib/.*\\.jar$", script)
        self.assertIn('cp -- "$CORE_JAR" "$CORE_CONTEXT/app.jar"', script)

    def test_all_builds_load_linux_amd64_and_verify_architecture(self) -> None:
        script = read("scripts/containers/build-images.sh")
        self.assertEqual(
            3, script.count("docker buildx build --platform linux/amd64 --load")
        )
        for image in ("offertrack/web", "offertrack/core-api", "offertrack/ai-service"):
            self.assertIn(f'--tag "{image}:$IMAGE_TAG"', script)
            self.assertIn(f'verify_image "{image}:$IMAGE_TAG"', script)
        self.assertIn("{{.Os}}/{{.Architecture}}", script)
        self.assertIn('[[ "$platform" == "linux/amd64" ]]', script)

    def test_cleanup_is_scoped_to_validated_project_and_temporary_directory(
        self,
    ) -> None:
        script = read("scripts/containers/build-images.sh")
        self.assertIn("^[a-z0-9][a-z0-9_-]*$", script)
        self.assertIn('--project-name "$CODEGEN_PROJECT"', script)
        self.assertIn("down --volumes --remove-orphans", script)
        self.assertIn('"$TEMP_PARENT"/codegen."$CODEGEN_PROJECT".*', script)
        self.assertNotIn("docker system prune", script)
        self.assertNotIn("docker volume prune", script)


class ComposeContractTest(unittest.TestCase):
    def test_all_postgres_compose_references_are_pinned(self) -> None:
        for relative_path in (
            "docker-compose.yml",
            "docker-compose.e2e.yml",
            "compose.container-codegen.yml",
            "compose.container-smoke.yml",
        ):
            compose = read(relative_path)
            self.assertNotIn("redis", compose.lower())
            self.assertNotIn("AI_DRAFT_CACHE", compose)
            for line in compose.splitlines():
                stripped = line.strip()
                if stripped.startswith("image: postgres:"):
                    self.assertEqual(f"image: {POSTGRES_IMAGE}", stripped)

    def test_pinned_infrastructure_and_portable_codegen_compose(self) -> None:
        codegen = read("compose.container-codegen.yml")
        self.assertIn(f"image: {POSTGRES_IMAGE}", codegen)
        self.assertIn("platform: linux/amd64", codegen)
        self.assertIn("codegen_postgres_data:/var/lib/postgresql/data", codegen)
        for setting in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"):
            self.assertIn(f"{setting}: ${{{setting}:?", codegen)
        self.assertIn("interval: 2s", codegen)
        self.assertIn("timeout: 5s", codegen)
        self.assertIn("retries: 30", codegen)

    def test_smoke_compose_has_exact_images_platform_and_no_pull(self) -> None:
        compose = read("compose.container-smoke.yml")
        self.assertNotIn("redis", compose.lower())
        self.assertIn(f"image: {POSTGRES_IMAGE}", service_block(compose, "postgres"))
        for service in ("postgres", "mailpit"):
            self.assertIn("platform: linux/amd64", service_block(compose, service))
        for service, image in (
            ("web", "web"),
            ("ai-service", "ai-service"),
            ("core-api", "core-api"),
            ("core-api-migrate", "core-api"),
            ("core-api-auth-mail", "core-api"),
        ):
            with self.subTest(service=service):
                block = service_block(compose, service)
                self.assertIn(
                    f"image: offertrack/{image}:${{OFFERTRACK_IMAGE_TAG:?OFFERTRACK_IMAGE_TAG is required}}",
                    block,
                )
                self.assertIn("platform: linux/amd64", block)
                self.assertIn("pull_policy: never", block)

    def test_smoke_literal_ports_and_hardening(self) -> None:
        compose = read("compose.container-smoke.yml")
        expected_ports = (
            "127.0.0.1:55433:5432",
            "127.0.0.1:13001:13001",
            "127.0.0.1:18001:18001",
            "127.0.0.1:18081:18081",
        )
        for port in expected_ports:
            self.assertIn(port, compose)
        for service in ("web", "ai-service", "core-api", "core-api-migrate", "core-api-auth-mail"):
            with self.subTest(service=service):
                block = service_block(compose, service)
                for setting in (
                    "read_only: true",
                    'cap_drop: ["ALL"]',
                    'security_opt: ["no-new-privileges:true"]',
                    "stop_grace_period: 15s",
                    "size=64m,mode=1777",
                ):
                    self.assertIn(setting, block)
        self.assertIn(
            "/app/apps/web/.next/cache:rw,nosuid,nodev,size=128m,mode=0750,uid=1000,gid=1000",
            compose,
        )

    def test_smoke_web_contract_omits_build_only_environment(self) -> None:
        compose = read("compose.container-smoke.yml")
        web = service_block(compose, "web")
        self.assertIn("NODE_ENV: production", web)
        self.assertIn("HOSTNAME: 0.0.0.0", web)
        self.assertIn('PORT: "13001"', web)
        self.assertNotIn("APP_ENV", web)
        self.assertNotIn("NEXT_PUBLIC_API_URL", web)
        self.assertIn("process.env.PORT + '/login'", web)
        for value in ("interval: 2s", "timeout: 5s", "retries: 30"):
            self.assertIn(value, web)

    def test_smoke_ai_and_core_configuration_is_literal_and_complete(self) -> None:
        compose = read("compose.container-smoke.yml")
        ai = service_block(compose, "ai-service")
        core = service_block(compose, "core-api")

        for expected in (
            "APP_ENV: test",
            "HOST: 0.0.0.0",
            'PORT: "18001"',
            'OPENAI_API_KEY: ""',
            "OPENAI_MODEL: gpt-5.4-mini",
            'OPENAI_TIMEOUT_SECONDS: "30"',
            "AI_SERVICE_ALLOWED_HOSTS: ai-service,localhost,127.0.0.1",
            'AI_SERVICE_DOCS_ENABLED: "false"',
        ):
            self.assertIn(expected, ai)
        self.assertIn("assert json.load", ai)
        self.assertIn("{'status': 'ok'}", ai)

        for expected in (
            "SPRING_PROFILES_ACTIVE: container-smoke",
            "OFFERTRACK_RUN_MODE: server",
            'PORT: "18081"',
            'SERVER_PORT: "18081"',
            "DATABASE_URL: jdbc:postgresql://postgres:5432/offertrack_container_smoke",
            "APP_WEB_URL: http://127.0.0.1:13001",
            "CORS_ALLOWED_ORIGINS: http://127.0.0.1:13001",
            "AI_SERVICE_BASE_URL: http://ai-service:18001",
            "AI_SERVICE_AUTH_MODE: internal-key",
            'AI_SERVICE_AUDIENCE: ""',
            'RATE_LIMIT_FAIL_OPEN: "false"',
            "SERVER_FORWARD_HEADERS_STRATEGY: none",
            "SPRING_LIFECYCLE_TIMEOUT_PER_SHUTDOWN_PHASE: 10s",
        ):
            self.assertIn(expected, core)

    def test_migration_service_uses_exact_core_image_and_database_only_environment(
        self,
    ) -> None:
        compose = read("compose.container-smoke.yml")
        migration = service_block(compose, "core-api-migrate")
        environment = migration[
            migration.index("    environment:") : migration.index("    tmpfs:")
        ]
        environment_names = re.findall(r"(?m)^      ([A-Z0-9_]+):", environment)

        self.assertIn('profiles: ["migration"]', migration)
        self.assertIn(
            "image: offertrack/core-api:${OFFERTRACK_IMAGE_TAG:?OFFERTRACK_IMAGE_TAG is required}",
            migration,
        )
        self.assertEqual(
            [
                "OFFERTRACK_RUN_MODE",
                "DATABASE_URL",
                "DB_USER",
                "DB_PASSWORD",
            ],
            environment_names,
        )
        self.assertIn("OFFERTRACK_RUN_MODE: migrate", environment)
        self.assertIn(
            "DATABASE_URL: jdbc:postgresql://postgres:5432/offertrack_container_smoke",
            environment,
        )
        self.assertNotIn("ports:", migration)
        self.assertNotIn("REDIS_", migration)
        self.assertNotIn("SMTP_", migration)
        self.assertNotIn("JWT_", migration)
        self.assertNotIn("AI_SERVICE_", migration)
        for expected in (
            'user: "10001:10001"',
            "read_only: true",
            'cap_drop: ["ALL"]',
            'security_opt: ["no-new-privileges:true"]',
            "size=64m,mode=1777,uid=10001,gid=10001",
        ):
            self.assertIn(expected, migration)

    def test_infrastructure_and_web_health_checks_are_bounded(self) -> None:
        compose = read("compose.container-smoke.yml")
        for service in ("postgres", "web"):
            block = service_block(compose, service)
            self.assertIn("interval: 2s", block)
            self.assertIn("timeout: 5s", block)
            self.assertIn("retries: 30", block)

    def test_auth_mail_smoke_uses_one_shot_core_with_only_mail_and_runtime_database(
        self,
    ) -> None:
        compose = read("compose.container-smoke.yml")
        worker = service_block(compose, "core-api-auth-mail")
        self.assertIn('profiles: ["mail"]', worker)
        self.assertIn("OFFERTRACK_RUN_MODE: auth-mail", worker)
        self.assertIn('SPRING_FLYWAY_ENABLED: "false"', worker)
        self.assertIn("SMTP_HOST: mailpit", worker)
        self.assertNotRegex(worker, r"(?m)^    ports:")
        for unrelated in ("JWT_", "GOOGLE_", "AI_SERVICE_", "OAUTH_", "MIGRATOR"):
            self.assertNotIn(unrelated, worker)
        mailpit = service_block(compose, "mailpit")
        self.assertIn("host_ip: 127.0.0.1", mailpit)

    def test_compose_files_render_without_an_engine_or_build(self) -> None:
        docker = shutil.which("docker")
        if docker is None:
            self.skipTest("Docker Compose CLI is unavailable")

        version = subprocess.run(
            [docker, "compose", "version"],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        if version.returncode != 0:
            self.skipTest("Docker Compose CLI is unavailable")

        environment = os.environ.copy()
        environment["OFFERTRACK_IMAGE_TAG"] = "contract"
        smoke = subprocess.run(
            [
                docker,
                "compose",
                "--project-name",
                "offertrack-contract-123-1",
                "--file",
                str(REPO_ROOT / "compose.container-smoke.yml"),
                "config",
                "--quiet",
            ],
            cwd=REPO_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, smoke.returncode, smoke.stdout + smoke.stderr)

        with tempfile.TemporaryDirectory() as temporary_directory:
            env_file = Path(temporary_directory) / "codegen.env"
            env_file.write_text(
                "POSTGRES_DB=offertrack_codegen\n"
                "POSTGRES_USER=offertrack_codegen\n"
                "POSTGRES_PASSWORD=container-codegen-postgres-password-not-for-production\n",
                encoding="utf-8",
            )
            codegen = subprocess.run(
                [
                    docker,
                    "compose",
                    "--project-name",
                    "offertrack-codegen-123-1",
                    "--env-file",
                    str(env_file),
                    "--file",
                    str(REPO_ROOT / "compose.container-codegen.yml"),
                    "config",
                    "--quiet",
                ],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(0, codegen.returncode, codegen.stdout + codegen.stderr)


class SmokeAndE2EContractTest(unittest.TestCase):
    def test_smoke_builds_with_the_required_public_values_and_always_verifies_images(
        self,
    ) -> None:
        script = read("scripts/containers/run-smoke.sh")
        self.assertIn("--app-env e2e", script)
        self.assertIn("--next-public-api-url http://127.0.0.1:18081", script)
        for image in ("offertrack/web", "offertrack/core-api", "offertrack/ai-service"):
            self.assertIn(f'verify_image "{image}:$IMAGE_TAG"', script)
        self.assertIn("linux/amd64", script)
        self.assertIn("compose down --volumes --remove-orphans", script)
        self.assertIn("^[a-z0-9][a-z0-9_-]*$", script)

    def test_smoke_keeps_bounded_web_api_runtime_and_restart_checks(self) -> None:
        script = read("scripts/containers/run-smoke.sh")
        web_verifier = read("scripts/containers/verify-web-output.py")
        api_verifier = read("scripts/containers/verify-smoke-api.py")

        self.assertIn("--expected-api-url http://127.0.0.1:18081", script)
        self.assertIn("/offertrack-logo.png", web_verifier)
        self.assertIn("/_next/image", web_verifier)
        self.assertIn("Checking session...", web_verifier)
        self.assertIn("script", web_verifier)
        self.assertIn("MAX_SCRIPTS", web_verifier)
        self.assertIn("http://127.0.0.1/", api_verifier)
        self.assertIn("AI_SERVICE_INVALID_URL", api_verifier)
        self.assertIn('json.load(response) == {"status": "ok"}', script)
        self.assertIn("stop_and_start core-api", script)
        self.assertIn("stop_and_start ai-service", script)
        self.assertIn("stop_and_start web", script)
        self.assertIn("wait_for_health web", script)
        self.assertIn("http://127.0.0.1:13001/login", script)
        self.assertIn("{{json .Config.Cmd}}", script)
        self.assertIn('\'["node","server.js"]\'', script)
        self.assertIn("local deadline=$((SECONDS + 120))", script)
        self.assertIn('--max-time "$request_timeout"', script)
        self.assertNotIn("find /", script)

    def test_smoke_proves_migration_idempotency_from_postgresql_state(self) -> None:
        script = read("scripts/containers/run-smoke.sh")
        absent_index = script.index("history_absent=")
        first_index = script.index("run_migration_container first")
        first_snapshot_index = script.index(
            'capture_migration_state "$FIRST_HISTORY" "$FIRST_SCHEMA"'
        )
        second_index = script.index("run_migration_container second")
        second_snapshot_index = script.index(
            'capture_migration_state "$SECOND_HISTORY" "$SECOND_SCHEMA"'
        )
        history_compare_index = script.index(
            'cmp --silent "$FIRST_HISTORY" "$SECOND_HISTORY"'
        )
        full_smoke_index = script.index("compose up --detach", second_index)

        self.assertLess(absent_index, first_index)
        self.assertLess(first_index, first_snapshot_index)
        self.assertLess(first_snapshot_index, second_index)
        self.assertLess(second_index, second_snapshot_index)
        self.assertLess(second_snapshot_index, history_compare_index)
        self.assertLess(history_compare_index, full_smoke_index)
        helper = script[
            script.index("postgres_psql() {") : script.index(
                "\nhistory_absent=", script.index("postgres_psql() {")
            )
        ]
        self.assertIn('PGPASSWORD="$POSTGRES_PASSWORD"', helper)
        self.assertIn("--host 127.0.0.1", helper)
        self.assertIn('--username "$POSTGRES_USER"', helper)
        self.assertIn('--dbname "$POSTGRES_DB"', helper)
        self.assertNotIn("compose exec -T postgres psql", script)
        self.assertEqual(1, len(re.findall(r"\bpsql\b", script)))
        self.assertEqual(7, script.count("postgres_psql \\"))
        self.assertIn("installed_rank, version, description, type, script", script)
        self.assertIn("coalesce(checksum::text", script)
        self.assertIn('cmp --silent "$FIRST_SCHEMA" "$SECOND_SCHEMA"', script)
        self.assertIn(
            "compose --profile migration run --rm --no-deps core-api-migrate",
            script,
        )
        self.assertIn(
            "compose --profile migration ps --all --quiet core-api-migrate",
            script,
        )
        self.assertNotRegex(
            script,
            r"grep[^\n]*(?:core-api-migrate-(?:first|second)|raw_log)",
        )

    def test_e2e_standalone_assets_and_process_scoped_port_are_exact(self) -> None:
        script = read("scripts/e2e/run-e2e.sh")
        self.assertIn(
            'STANDALONE_WEB_ROOT="$WEB_ROOT/.next/standalone/apps/web"', script
        )
        self.assertIn(
            'cp -R "$WEB_ROOT/public/." "$STANDALONE_WEB_ROOT/public/"', script
        )
        self.assertIn(
            'cp -R "$WEB_ROOT/.next/static/." "$STANDALONE_WEB_ROOT/.next/static/"',
            script,
        )
        self.assertIn("env -u PORT java -jar", script)
        self.assertIn("exec env PORT=13000 HOSTNAME=127.0.0.1 node server.js", script)
        self.assertNotRegex(script, r"(?m)^\s*export PORT=")


class CIContractTest(unittest.TestCase):
    def test_pnpm_setup_uses_the_root_package_manager_pin(self) -> None:
        workflow = read(".github/workflows/ci.yml")
        frontend = workflow[
            workflow.index("  frontend:") : workflow.index("\n  backend:")
        ]
        e2e = workflow[workflow.index("  e2e:") :]
        action = "pnpm/action-setup@0ebf47130e4866e96fce0953f49152a61190b271"

        for job in (frontend, e2e):
            setup_start = job.index("      - name: Setup pnpm")
            setup_end = job.index("      - name: Setup Node", setup_start)
            setup = job[setup_start:setup_end]

            self.assertIn(action, setup)
            self.assertNotIn("with:", setup)
            self.assertNotIn("version:", setup)

    def test_container_setup_pins_match_canonical_frontend_and_ai_jobs(self) -> None:
        workflow = read(".github/workflows/ci.yml")
        frontend = workflow[
            workflow.index("  frontend:") : workflow.index("\n  backend:")
        ]
        ai = workflow[
            workflow.index("  ai-service:") : workflow.index("\n  container-smoke:")
        ]
        container = workflow[
            workflow.index("  container-smoke:") : workflow.index("\n  e2e:")
        ]

        node_pin = re.search(r"actions/setup-node@[^\n]+", frontend)
        container_node_pin = re.search(r"actions/setup-node@[^\n]+", container)
        python_pin = re.search(r"actions/setup-python@[^\n]+", ai)
        container_python_pin = re.search(r"actions/setup-python@[^\n]+", container)

        self.assertIsNotNone(node_pin)
        self.assertIsNotNone(container_node_pin)
        self.assertIsNotNone(python_pin)
        self.assertIsNotNone(container_python_pin)
        self.assertEqual(node_pin.group(0), container_node_pin.group(0))
        self.assertEqual(python_pin.group(0), container_python_pin.group(0))
        self.assertIn("node-version: 24", container)
        self.assertIn('python-version: "3.11"', container)

    def test_ai_job_checks_committed_locks_without_regenerating_them(self) -> None:
        workflow = read(".github/workflows/ci.yml")
        job = workflow[
            workflow.index("  ai-service:") : workflow.index("\n  container-smoke:")
        ]

        self.assertEqual(1, job.count("sha256sum --check pylock.toml.sha256"))
        self.assertEqual(1, job.count("sha256sum --check pylock.test.toml.sha256"))
        self.assertIn("python -m pip install --requirement requirements-pip.txt", job)
        self.assertIn("python -m pip install --requirement pylock.test.toml", job)
        self.assertNotIn("lock-dependencies.sh", workflow)
        self.assertNotIn("pip lock", workflow)

    def test_container_job_builds_once_scans_independently_then_smokes_and_gates(
        self,
    ) -> None:
        workflow = read(".github/workflows/ci.yml")
        job = workflow[
            workflow.index("  container-smoke:") : workflow.index("\n  e2e:")
        ]

        self.assertIn("timeout-minutes: 40", job)
        for prerequisite in ("frontend", "backend", "ai-service"):
            self.assertIn(f"- {prerequisite}", job)
        self.assertIn(
            "docker/setup-buildx-action@bb05f3f5519dd87d3ba754cc423b652a5edd6d2c",
            job,
        )
        self.assertIn(
            'run: TMPDIR="$OFFERTRACK_CONTAINER_TEMP_ROOT" bash scripts/containers/test.sh',
            job,
        )
        self.assertEqual(
            3,
            job.count(
                "aquasecurity/trivy-action@ed142fd0673e97e23eac54620cfb913e5ce36c25"
            ),
        )
        for exact_option in (
            "version: v0.70.0",
            "scan-type: image",
            "format: json",
            "scanners: vuln",
            "vuln-type: os,library",
            "severity: HIGH,CRITICAL",
            'ignore-unfixed: "false"',
            'exit-code: "0"',
            'hide-progress: "true"',
            'list-all-pkgs: "false"',
            "timeout: 5m0s",
        ):
            self.assertEqual(3, job.count(exact_option), exact_option)
        self.assertEqual(3, job.count("continue-on-error: true"))

        build_index = job.index("id: build_images")
        web_scan_index = job.index("id: trivy_web")
        core_scan_index = job.index("id: trivy_core")
        ai_scan_index = job.index("id: trivy_ai")
        smoke_index = job.index("id: container_smoke")
        gate_index = job.index("id: trivy_gate")
        self.assertLess(build_index, web_scan_index)
        self.assertLess(web_scan_index, core_scan_index)
        self.assertLess(core_scan_index, ai_scan_index)
        self.assertLess(ai_scan_index, smoke_index)
        self.assertLess(smoke_index, gate_index)
        for component in ("web", "core-api", "ai-service"):
            self.assertIn(
                f'--scan {component} "offertrack/{component}:$OFFERTRACK_IMAGE_TAG"',
                job[gate_index:],
            )
        self.assertIn("steps.trivy_web.outcome", job[gate_index:])
        self.assertIn("steps.trivy_core.outcome", job[gate_index:])
        self.assertIn("steps.trivy_ai.outcome", job[gate_index:])

    def test_ci_scope_and_always_cleanup_are_exact(self) -> None:
        workflow = read(".github/workflows/ci.yml")
        job = workflow[
            workflow.index("  container-smoke:") : workflow.index("\n  e2e:")
        ]

        self.assertIn(
            "offertrack-smoke-${{ github.run_id }}-${{ github.run_attempt }}", job
        )
        self.assertIn(
            "offertrack-codegen-${{ github.run_id }}-${{ github.run_attempt }}", job
        )
        self.assertIn(
            "offertrack-container-${{ github.run_id }}-${{ github.run_attempt }}", job
        )
        self.assertIn("^offertrack-smoke-[0-9]+-[0-9]+$", job)
        self.assertIn("^offertrack-codegen-[0-9]+-[0-9]+$", job)
        cleanup = job[
            job.index("Clean up exact container projects and temporary files") :
        ]
        self.assertIn("if: always()", cleanup)
        self.assertIn("--file compose.container-smoke.yml", cleanup)
        self.assertIn("--file compose.container-codegen.yml", cleanup)
        self.assertEqual(2, cleanup.count("down --volumes --remove-orphans"))
        self.assertIn("codegen-cleanup.env", cleanup)
        self.assertIn(
            "env -u POSTGRES_DB -u POSTGRES_USER -u POSTGRES_PASSWORD docker compose",
            cleanup,
        )
        self.assertIn('rm -rf -- "$OFFERTRACK_CONTAINER_TEMP_ROOT"', cleanup)
        self.assertNotIn("docker system prune", cleanup)
        self.assertNotIn("docker volume prune", cleanup)


if __name__ == "__main__":
    unittest.main()
