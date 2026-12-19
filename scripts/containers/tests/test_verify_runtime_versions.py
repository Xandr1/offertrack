from __future__ import annotations

import importlib.util
import subprocess
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "runtime_versions", ROOT / "scripts/containers/verify-runtime-versions.py"
)
versions = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(versions)
DIGEST = "sha256:" + "a" * 64
FLOORS = {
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


def dockerfile(tag):
    return f"FROM {tag}@{DIGEST}\n"


def java_output(version):
    return f'openjdk version "{version.split("+")[0]}" 2026-11-17 LTS\nOpenJDK Runtime Environment Temurin-{version} (build {version}-LTS)\n'


class RuntimeVerificationTest(unittest.TestCase):
    def core(
        self, tag="25.0.5.1_2", runtime="25.0.5.1+2", inventory=None, comparison="="
    ):
        inventory = FLOORS if inventory is None else inventory
        data = "\n\n".join(
            f"P:{name}\nV:{version}" for name, version in inventory.items()
        )

        def output(container, *args):
            self.assertEqual("core", container)
            if args == ("java", "-version"):
                return java_output(runtime)
            if args == ("cat", "/lib/apk/db/installed"):
                return data
            self.assertEqual(("apk", "version", "-t"), args[:3])
            return comparison(args[3], args[4]) if callable(comparison) else comparison

        with mock.patch.object(
            versions, "container_output", side_effect=output
        ) as probe:
            versions.verify(
                "core-api", dockerfile(f"eclipse-temurin:{tag}-jre-alpine-3.23"), "core"
            )
        self.assertCountEqual(
            [
                mock.call("core", "apk", "version", "-t", inventory[name], floor)
                for name, floor in FLOORS.items()
            ],
            [call for call in probe.call_args_list if call.args[1] == "apk"],
        )

    def test_java_build_and_every_reviewed_minimum(self):
        self.core()
        self.core(tag="25.0.6_1", runtime="25.0.6+1", comparison=">")
        for tag, actual in (
            ("25.0.5.1_1", "25.0.5.1+1"),
            ("25.0.5.1_2", "25.0.5.1+1"),
            ("25.0.6_1", "25.0.5.1+2"),
            ("26.0.1_2", "26.0.1+2"),
        ):
            with self.subTest(tag=tag, actual=actual), self.assertRaises(ValueError):
                self.core(tag=tag, runtime=actual)
        for name in FLOORS:
            missing = dict(FLOORS)
            del missing[name]
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.core(inventory=missing)
            lowered = dict(FLOORS)
            lowered[name] = "0.1-r0"
            with self.subTest(lowered=name), self.assertRaises(ValueError):
                self.core(
                    inventory=lowered,
                    comparison=lambda installed, floor: (
                        "<" if installed == "0.1-r0" else "="
                    ),
                )
        with (
            mock.patch.object(versions, "container_output", return_value=""),
            self.assertRaises(ValueError),
        ):
            versions.verify(
                "core-api",
                dockerfile("eclipse-temurin:25.0.5.1_2-jre-alpine-3.23"),
                "core",
            )

    def test_node_and_python_match_updated_tags(self):
        for component, tag, actual, stale, unsupported in (
            (
                "web",
                "node:24.50.0-bookworm-slim",
                "v24.50.0",
                "v24.21.0",
                "node:25.0.0-bookworm-slim",
            ),
            (
                "ai-service",
                "python:3.11.99-slim-trixie",
                "Python 3.11.99",
                "Python 3.11.16",
                "python:3.12.0-slim-trixie",
            ),
        ):
            with mock.patch.object(versions, "container_output", return_value=actual):
                versions.verify(component, dockerfile(tag), component)
                with self.assertRaises(ValueError):
                    versions.verify(component, dockerfile(unsupported), component)
            for value in (stale, "", actual + "\n" + stale):
                with (
                    mock.patch.object(versions, "container_output", return_value=value),
                    self.assertRaises(ValueError),
                ):
                    versions.verify(component, dockerfile(tag), component)

    def test_native_commands_are_local_and_failure_is_sanitized(self):
        with mock.patch.object(
            versions.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "v24.50.0\n", ""),
        ) as run:
            versions.verify("web", dockerfile("node:24.50.0-bookworm-slim"), "web-id")
        self.assertEqual(
            ["docker", "exec", "web-id", "node", "--version"], run.call_args.args[0]
        )
        with (
            mock.patch.object(
                versions.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 1, "", "secret credential"
                ),
            ),
            self.assertRaisesRegex(ValueError, "Runtime command failed") as error,
        ):
            versions.container_output("web-id", "node", "--version")
        self.assertNotIn("secret", str(error.exception))
        smoke = (ROOT / "scripts/containers/run-smoke.sh").read_text(encoding="utf-8")
        self.assertIn(
            '"$PYTHON_BIN" "$REPO_ROOT/scripts/containers/verify-runtime-versions.py"',
            smoke,
        )
        self.assertIn(
            '"$(container_id core-api)" "$(container_id web)" "$(container_id ai-service)"',
            smoke,
        )


if __name__ == "__main__":
    unittest.main()
