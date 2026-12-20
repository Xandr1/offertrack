from __future__ import annotations

import contextlib
import io
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from test_refresh_runtime_images import layout, refresh

ROOT = Path(__file__).resolve().parents[3]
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


def tagged_layout(component, tag):
    original = layout(component)
    changed = original.original.replace(original.image.encode(), tag.encode())
    return layout(component, changed)


def java_output(version):
    return f'openjdk version "{version.split("+")[0]}" 2026-11-17 LTS\nOpenJDK Runtime Environment Temurin-{version} (build {version}-LTS)\n'


def native_output(component, args, runtime, inventory=None, comparison="="):
    alpine = component == "core-api"
    suite = "bookworm" if component == "web" else "trixie"
    fixed = {
        ("uname", "-m"): "x86_64\n",
        ("cat", "/etc/os-release"): "ID=alpine\n"
        if alpine
        else f"ID=debian\nVERSION_CODENAME={suite}\n",
        ("cat", "/etc/alpine-release"): "3.23.8\n",
        ("apk", "--print-arch"): "x86_64\n",
        ("dpkg", "--print-architecture"): "amd64\n",
        (
            "cat",
            "/etc/apk/repositories",
        ): "https://dl-cdn.alpinelinux.org/alpine/v3.23/main\nhttps://dl-cdn.alpinelinux.org/alpine/v3.23/community\n",
        ("node", "--version"): runtime,
        ("python", "--version"): runtime,
        ("cat", "/lib/apk/db/installed"): "\n\n".join(
            f"P:{name}\nV:{version}\nA:x86_64"
            for name, version in (FLOORS if inventory is None else inventory).items()
        ),
    }
    if args == ("java", "-version"):
        return subprocess.CompletedProcess(
            args, 0, "", java_output(runtime) if runtime else ""
        )
    if args[:3] == ("apk", "version", "-t"):
        result = comparison(args[3], args[4]) if callable(comparison) else comparison
    elif args[:2] == ("sh", "-ec"):
        result = ""
    else:
        result = fixed[args]
    return subprocess.CompletedProcess(args, 0, result, "")


class RuntimeVerificationTest(unittest.TestCase):
    def core(
        self, tag="25.0.5.1_2", runtime="25.0.5.1+2", inventory=None, comparison="="
    ):
        inventory = FLOORS if inventory is None else inventory
        item = tagged_layout("core-api", f"eclipse-temurin:{tag}-jre-alpine-3.23")
        container = refresh.Container(item, "core", timeout=30)
        with mock.patch.object(
            refresh,
            "command",
            side_effect=lambda argv, **_: native_output(
                "core-api", tuple(argv[3:]), runtime, inventory, comparison
            ),
        ) as run:
            container.verify_runtime()
            refresh.check_floors(container, container.inventory(), refresh.CORE_FLOORS)
        self.assertCountEqual(
            [
                [
                    "docker",
                    "exec",
                    "core",
                    "apk",
                    "version",
                    "-t",
                    inventory[name],
                    floor,
                ]
                for name, floor in FLOORS.items()
            ],
            [
                call.args[0]
                for call in run.call_args_list
                if call.args[0][3:6] == ["apk", "version", "-t"]
            ],
        )

    def test_java_build_and_every_reviewed_minimum(self):
        self.core()
        self.core(tag="25.0.6_1", runtime="25.0.6+1", comparison=">")
        for tag, actual in (
            ("25.0.5.1_1", "25.0.5.1+1"),
            ("25.0.5.1_2", "25.0.5.1+1"),
            ("25.0.6_1", "25.0.5.1+2"),
            ("26.0.1_2", "26.0.1+2"),
            ("25.0.5.1_2", ""),
        ):
            with (
                self.subTest(tag=tag, actual=actual),
                self.assertRaises(refresh.RefreshError),
            ):
                self.core(tag=tag, runtime=actual)
        for name in FLOORS:
            missing = dict(FLOORS)
            del missing[name]
            with self.subTest(name=name), self.assertRaises(refresh.RefreshError):
                self.core(inventory=missing)
            lowered = dict(FLOORS)
            lowered[name] = "0.1-r0"
            with self.subTest(lowered=name), self.assertRaises(refresh.RefreshError):
                self.core(
                    inventory=lowered,
                    comparison=lambda installed, floor: (
                        "<" if installed == "0.1-r0" else "="
                    ),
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
            instance = refresh.Container(
                tagged_layout(component, tag), component, timeout=30
            )
            with mock.patch.object(
                refresh,
                "command",
                side_effect=lambda argv, component=component, actual=actual, **_: (
                    native_output(component, tuple(argv[3:]), actual)
                ),
            ):
                instance.verify_runtime()
            with self.assertRaises(refresh.RefreshError):
                tagged_layout(component, unsupported)
            for value in (stale, "", actual + "\n" + stale):
                with (
                    mock.patch.object(
                        refresh,
                        "command",
                        side_effect=lambda argv, component=component, value=value, **_: (
                            native_output(component, tuple(argv[3:]), value)
                        ),
                    ),
                    self.assertRaises(refresh.RefreshError),
                ):
                    instance.verify_runtime()

    def test_verify_running_uses_only_local_read_commands(self):
        expected = {
            item.component: item.version for item in map(layout, refresh.COMPONENTS)
        }

        def output(argv, **kwargs):
            self.assertEqual(["docker", "exec"], argv[:2])
            self.assertEqual(30, kwargs["timeout"])
            component = argv[2]
            version = expected[component]
            runtime = (
                version.replace("_", "+")
                if component == "core-api"
                else ("v" if component == "web" else "Python ") + version
            )
            return native_output(component, tuple(argv[3:]), runtime)

        originals = {
            component: layout(component).original for component in refresh.COMPONENTS
        }
        with (
            mock.patch.object(refresh, "command", side_effect=output) as run,
            mock.patch.object(
                refresh, "inspect_image", side_effect=AssertionError("registry access")
            ),
            mock.patch.object(
                refresh, "snapshots", side_effect=AssertionError("snapshot access")
            ),
            mock.patch.object(refresh, "publish", side_effect=AssertionError("write")),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(0, refresh.main(["--verify-running", *refresh.COMPONENTS]))
        self.assertIn(
            "Final runtime versions and all reviewed Alpine minima passed.",
            stdout.getvalue(),
        )
        self.assertTrue(run.called)
        for component, original in originals.items():
            self.assertEqual(original, layout(component).original)
        with (
            mock.patch.object(
                refresh.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 1, "", "secret credential"
                ),
            ),
            self.assertRaises(refresh.RefreshError) as error,
        ):
            refresh.Container(layout("web"), "web-id", timeout=30).exec(
                "node", "--version"
            )
        self.assertNotIn("secret", str(error.exception))
        smoke = (ROOT / "scripts/containers/run-smoke.sh").read_text(encoding="utf-8")
        self.assertIn(
            '"$PYTHON_BIN" "$REPO_ROOT/scripts/containers/refresh-runtime-images.py" --verify-running',
            smoke,
        )
        self.assertIn(
            '"$(container_id core-api)" "$(container_id web)" "$(container_id ai-service)"',
            smoke,
        )


if __name__ == "__main__":
    unittest.main()
