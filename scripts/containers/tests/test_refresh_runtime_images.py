from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest import mock

from test_container_contracts import (
    check_apk_minimums,
    check_base_image,
    check_debian_packages,
    reviewed_apk_version,
)

ROOT = Path(__file__).resolve().parents[3]
SPEC = spec_from_file_location(
    "runtime_refresh", ROOT / "scripts/containers/refresh-runtime-images.py"
)
refresh = module_from_spec(SPEC)
sys.modules[SPEC.name] = refresh
SPEC.loader.exec_module(refresh)

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64


def index(digest=DIGEST, architecture="amd64"):
    return {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "digest": digest,
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": OTHER_DIGEST,
                "platform": {"os": "linux", "architecture": architecture},
            }
        ],
    }


def dockerfile(component):
    return (ROOT / "apps" / component / "Dockerfile").read_bytes()


def layout(component, original=None, root=ROOT):
    path = root / "apps" / component / "Dockerfile"
    return refresh.parse_layout(
        component, path, original if original is not None else path.read_bytes()
    )


class ImageAndPackageContractTests(unittest.TestCase):
    def test_package_block_formatting_and_missing_terminator_are_bounded(self):
        # A long continued package list makes backtracking on a missing tail
        # impractical. Exercise valid and invalid layouts in a bounded process.
        for component in refresh.COMPONENTS:
            item = layout(component)
            extra = {
                f"fixture-pkg-{i}": "1.0-r0" if item.alpine else "1.0-1"
                for i in range(60)
            }
            packages = item.packages | extra
            expanded = refresh.render(item, packages, item.stamps)
            tail = b"&& addgroup" if item.alpine else b"&& rm -rf /var/lib/apt/lists/*"
            formatted = expanded.replace(tail, tail.replace(b"&& ", b"&&  "))
            self.assertNotEqual(expanded, formatted)
            malformed = expanded.replace(tail, b"&& unexpected-terminator")
            self.assertNotEqual(expanded, malformed)
            for fixture, expected in ((formatted, 0), (malformed, 2)):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import runpy,sys; from pathlib import Path; module=runpy.run_path(sys.argv[1]);\ntry: module['parse_layout'](sys.argv[2], Path('Dockerfile'), sys.stdin.buffer.read())\nexcept module['RefreshError']: sys.exit(2)",
                        str(ROOT / "scripts/containers/refresh-runtime-images.py"),
                        component,
                    ],
                    input=fixture,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(
                    expected, result.returncode, result.stderr.decode(errors="replace")
                )
            parsed = layout(component, formatted)
            self.assertEqual(packages, parsed.packages)
            self.assertEqual(formatted, refresh.render(parsed, packages, item.stamps))
            updated = refresh.render(
                parsed,
                packages | {"fixture-extra": "1.0-r0" if item.alpine else "1.0-1"},
                item.stamps,
            )
            self.assertIn(tail.replace(b"&& ", b"&&  "), updated)

    def test_legitimate_bot_tag_and_digest_updates(self):
        tags = {
            "core-api": b"eclipse-temurin:25.0.6_9-jre-alpine-3.23",
            "web": b"node:24.50.0-bookworm-slim",
            "ai-service": b"python:3.11.99-slim-trixie",
        }
        for component, new_tag in tags.items():
            original = layout(component)
            with self.subTest(component=component):
                for tag in (original.image.encode(), new_tag):
                    updated = original.original.replace(
                        original.image.encode(), tag
                    ).replace(original.digest.encode(), DIGEST.encode())
                    check_base_image(self, component, updated.decode())
                    parsed = layout(component, updated)
                    self.assertEqual(DIGEST, parsed.digest)
                    self.assertEqual(original.packages, parsed.packages)

    def test_invalid_images_and_stage_ancestry(self):
        web = layout("web")
        mutations = (
            web.original.replace(web.digest.encode(), b"sha256:abc"),
            web.original.replace(b"@" + web.digest.encode(), b""),
            web.original.replace(b"node:", b"registry.invalid/node:"),
            web.original.replace(b"node:24.", b"node:25."),
            web.original.replace(b"bookworm-slim", b"trixie-slim"),
            web.original.replace(
                b"FROM --platform=linux/amd64 base AS runtime",
                b"FROM builder AS runtime",
            ),
            web.original.replace(
                b"FROM base AS build-base",
                b"RUN npm install --global pnpm\nFROM base AS build-base",
            ),
            web.original.replace(
                b"FROM base AS build-base", b"FROM busybox AS build-base"
            ),
        )
        for updated in mutations:
            with self.subTest(updated=updated.splitlines()[2]):
                with self.assertRaises((AssertionError, IndexError)):
                    check_base_image(self, "web", updated.decode())
                with self.assertRaises(refresh.RefreshError):
                    layout("web", updated)
        leaked = web.original.replace(
            b"COPY --from=builder --chown=1000:1000 /workspace/apps/web/.next/standalone/ /app/",
            b"COPY --from=builder /workspace/ /app/",
        )
        with self.assertRaises(AssertionError):
            check_base_image(self, "web", leaked.decode())

    def test_wrong_core_and_python_lines(self):
        core = layout("core-api")
        for component, old, new in (
            ("core-api", b"-jre-", b"-jdk-"),
            ("core-api", b"alpine-3.23", b"alpine-3.24"),
            ("core-api", core.version.encode(), b"25.0.5.1_1"),
            ("ai-service", b"python:3.11.", b"python:3.12."),
            ("ai-service", b"slim-trixie", b"slim-bookworm"),
        ):
            updated = dockerfile(component).replace(old, new)
            with self.subTest(component=component, replacement=new):
                with self.assertRaises(AssertionError):
                    check_base_image(self, component, updated.decode())
                with self.assertRaises(refresh.RefreshError):
                    layout(component, updated)

    def test_package_contracts_allow_additions_and_reject_unsafe_edits(self):
        core = layout("core-api")
        declared = re.search(
            rb"(['\"])busybox>="
            + re.escape(core.packages["busybox"].encode())
            + rb"\1",
            core.original,
        )
        self.assertIsNotNone(declared)
        fixture = layout(
            "core-api", core.original.replace(declared[0], b"'busybox>=1.37.0-r34'")
        )
        floor = b"'busybox>=1.37.0-r34'"
        newer = fixture.packages | {"busybox": "1.37.0-r35", "apk-tools": "3.0.13-r0"}
        rendered = refresh.render(fixture, newer, None)
        self.assertNotEqual(fixture.original, rendered)
        check_apk_minimums(self, rendered.decode())
        self.assertEqual(newer, layout("core-api", rendered).packages)
        for value in (
            b"'busybox=1.37.0-r34'",
            b"busybox>=1.37.0-r34",
            b"'busybox>=1.37.0-r33'",
            b"'busybox>=1.37.0-r34;id'",
        ):
            with self.subTest(value=value):
                changed = fixture.original.replace(floor, value)
                self.assertNotEqual(fixture.original, changed)
                with self.assertRaises(AssertionError):
                    check_apk_minimums(self, changed.decode())
        reformatted = (
            rendered.decode()
            .replace("'busybox>=1.37.0-r35'", '"busybox>=1.37.0-r35"')
            .replace("RUN apk add", "RUN  apk  add")
        )
        self.assertNotEqual(rendered.decode(), reformatted)
        check_apk_minimums(self, reformatted)

    def test_debian_package_only_update_and_invalid_snapshot(self):
        web = layout("web")
        pins = web.packages | {"new-package": "1:2.0~rc1-1+deb12u1"}
        updated = refresh.render(web, pins, ("20261201T000000Z", "20261201T010000Z"))
        check_debian_packages(self, "web", updated.decode())
        self.assertEqual(pins, layout("web", updated).packages)
        self.assertEqual(
            web.original,
            refresh.render(web, web.packages, ("20261201T000000Z", "20261201T010000Z")),
        )
        invalid = updated.replace(b"20261201T000000Z", b"20261301T000000Z")
        with self.assertRaises((AssertionError, ValueError)):
            check_debian_packages(self, "web", invalid.decode())
        with self.assertRaises(refresh.RefreshError):
            layout("web", invalid)
        for edit in (
            updated.replace(b"new-package=", b"new-package>=", 1),
            updated.replace(b"Signed-By:", b"Trusted:", 1),
        ):
            with self.assertRaises(refresh.RefreshError):
                layout("web", edit)

    def test_index_validation(self):
        self.assertEqual((DIGEST, OTHER_DIGEST), refresh.image_index(index(), DIGEST))
        for invalid in (
            index(architecture="arm64"),
            index(digest="sha256:abc"),
            index(OTHER_DIGEST),
        ):
            with self.assertRaises(refresh.RefreshError):
                refresh.image_index(invalid, DIGEST)
        for key, value in (
            ("mediaType", []),
            ("manifests", []),
            ("manifests", index()["manifests"] * 2),
        ):
            malformed = index()
            malformed[key] = value
            with self.assertRaises(refresh.RefreshError):
                refresh.image_index(malformed)
        malformed = index()
        malformed["manifests"][0]["mediaType"] = {}
        with self.assertRaises(refresh.RefreshError):
            refresh.image_index(malformed)

    def test_compare_index_and_legacy_child_digests(self):
        for component in ("core-api", "web", "ai-service"):
            item = layout(component)
            for legacy in (False, True) if not item.alpine else (False,):
                for changed in (False, True):
                    upstream = index(OTHER_DIGEST if changed or legacy else item.digest)
                    upstream["manifests"][0]["digest"] = (
                        OTHER_DIGEST if changed or not legacy else item.digest
                    )
                    if legacy:
                        pinned = {
                            "mediaType": "application/vnd.oci.image.manifest.v1+json",
                            "digest": item.digest,
                        }
                        responses = [
                            pinned,
                            {"os": "linux", "architecture": "amd64"},
                            upstream,
                        ]
                    else:
                        responses = [index(item.digest), upstream]
                    with (
                        self.subTest(
                            component=component, legacy=legacy, changed=changed
                        ),
                        mock.patch.object(
                            refresh,
                            "command",
                            side_effect=[
                                mock.Mock(stdout=json.dumps(data)) for data in responses
                            ],
                        ),
                    ):
                        self.assertEqual(
                            OTHER_DIGEST if changed else item.digest,
                            refresh.inspect_image(item),
                        )
                for bad in (
                    index(architecture="arm64"),
                    {**index(), "manifests": index()["manifests"] * 2},
                ):
                    responses = responses[:-1] + [bad]
                    with (
                        mock.patch.object(
                            refresh,
                            "command",
                            side_effect=[
                                mock.Mock(stdout=json.dumps(data)) for data in responses
                            ],
                        ),
                        self.assertRaises(refresh.RefreshError),
                    ):
                        refresh.inspect_image(item)
        item = layout("web")
        with (
            mock.patch.object(
                refresh,
                "command",
                side_effect=[
                    mock.Mock(stdout=json.dumps(data))
                    for data in (
                        {
                            "mediaType": "application/vnd.oci.image.manifest.v1+json",
                            "digest": item.digest,
                        },
                        {"os": "linux", "architecture": "arm64"},
                    )
                ],
            ),
            self.assertRaises(refresh.RefreshError),
        ):
            refresh.inspect_image(item)

    def test_probe_blanks_all_proxy_variables_and_suppresses_command_output(self):
        with (
            mock.patch.object(
                refresh, "command", return_value=mock.Mock(returncode=0)
            ) as run,
            mock.patch.object(refresh.Container, "verify_runtime"),
            refresh.probe(layout("core-api")),
        ):
            pass
        args = run.call_args_list[0].args[0]
        env = [args[i + 1] for i, arg in enumerate(args) if arg == "--env"]
        self.assertCountEqual(
            ["LC_ALL=C"]
            + [
                name + "="
                for base in (
                    "HTTP_PROXY",
                    "HTTPS_PROXY",
                    "FTP_PROXY",
                    "NO_PROXY",
                    "ALL_PROXY",
                )
                for name in (base, base.lower())
            ],
            env,
        )
        self.assertNotIn("--privileged", args)
        self.assertNotIn("--volume", args)
        with (
            mock.patch.object(
                refresh.subprocess,
                "run",
                return_value=mock.Mock(
                    returncode=1,
                    stderr="https://user:secret@proxy.invalid",
                    stdout="sensitive",
                ),
            ),
            self.assertRaises(refresh.RefreshError) as error,
        ):
            refresh.command(["docker", "exec", "fixture", "apk", "update"])
        self.assertNotIn("secret", str(error.exception))
        self.assertNotIn("sensitive", str(error.exception))

    def test_apt_error_and_removal_options_are_required(self):
        for component in ("web", "ai-service"):
            item = layout(component)
            for flag in (b" --error-on=any", b" --no-remove"):
                changed = item.original.replace(flag, b"")
                self.assertNotEqual(item.original, changed)
                with self.assertRaises(AssertionError):
                    check_debian_packages(self, component, changed.decode())
                with self.assertRaises(refresh.RefreshError):
                    layout(component, changed)

    def test_rejects_malformed_package_and_timeout(self):
        for name, value in (
            ("--untrusted", "1-r0"),
            ("pkg", "1-r0;id"),
            ("pkg", "1-r0\n"),
        ):
            with self.assertRaises(refresh.RefreshError):
                refresh.package_valid(name, value, True)
        with (
            mock.patch.object(
                refresh.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("docker", 1),
            ),
            self.assertRaisesRegex(refresh.RefreshError, "Timed out"),
        ):
            refresh.command(["docker", "inspect", "image"], timeout=1)

    def test_snapshot_api_requires_complete_unambiguous_archives(self):
        valid = {
            "result": {
                "debian": ["20261201T000000Z"],
                "debian-security": ["20261201T010000Z"],
            }
        }
        for data in (
            valid,
            {"result": {"debian": []}},
            {
                "result": {
                    "debian": ["20261201T000000Z"] * 2,
                    "debian-security": ["20261201T010000Z"],
                }
            },
        ):
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.geturl.return_value = "https://snapshot.debian.org/mr/timestamp/"
            response.read.return_value = json.dumps(data).encode()
            with mock.patch.object(
                refresh.urllib.request, "urlopen", return_value=response
            ):
                if data == valid:
                    self.assertEqual(
                        {"20261201T000000Z"}, refresh.snapshots()["debian"]
                    )
                else:
                    with self.assertRaises(refresh.RefreshError):
                        refresh.snapshots()

    def test_apt_versions_require_exact_snapshot_and_suite(self):
        instance = mock.Mock()
        instance.apt_sources = {
            "https://snapshot.debian.org/archive/debian/20261201T000000Z": {
                "bookworm/main"
            }
        }
        origin = "https://snapshot.debian.org/archive/debian/20261201T000000Z bookworm/main amd64 Packages"
        instance.output.return_value = f"pkg | 1:2.0-1 | {origin}\n"
        self.assertEqual({"pkg": {"1:2.0-1"}}, refresh.apt_versions(instance, ["pkg"]))
        for changed in (
            origin.replace("20261201", "20261202"),
            origin.replace("bookworm", "trixie"),
            origin.replace("amd64", "arm64"),
            origin.replace("snapshot.debian.org", "deb.debian.org"),
        ):
            instance.output.return_value = f"pkg | 1:2.0-1 | {changed}\n"
            with self.assertRaises(refresh.RefreshError):
                refresh.apt_versions(instance, ["pkg"])


class ResolutionTests(unittest.TestCase):
    def test_apk_holds_optional_conflict_and_reproduces_safe_upgrade(self):
        item = layout("core-api")
        before = (
            refresh.CORE_FLOORS
            | item.packages
            | {"held-pkg": "1.0-r0", "safe-pkg": "1.0-r0"}
        )
        after = before | {"safe-pkg": "2.0-r0"}
        first, second = mock.Mock(), mock.Mock()
        first.inventory.side_effect = [before, before]
        second.inventory.return_value = after

        def compare(a, b):
            first_version, second_version = (
                reviewed_apk_version(a),
                reviewed_apk_version(b),
            )
            return (first_version > second_version) - (first_version < second_version)

        first.compare.side_effect = second.compare.side_effect = compare
        contexts = [contextlib.nullcontext(first), contextlib.nullcontext(second)]

        def install(_, floors, simulate=False):
            if simulate and "held-pkg" in floors:
                return mock.Mock(
                    returncode=1,
                    stdout="",
                    stderr="ERROR: unable to select packages\nhttps://user:secret@proxy.invalid",
                )
            return mock.Mock(returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(refresh, "probe", side_effect=contexts),
            mock.patch.object(refresh, "apk_install", side_effect=install),
            mock.patch.object(
                refresh,
                "apk_candidates",
                return_value={"held-pkg": "2.0-r0", "safe-pkg": "2.0-r0"},
            ),
        ):
            result = refresh.resolve_alpine(item)
        self.assertEqual("2.0-r0", result.packages["safe-pkg"])
        self.assertNotIn("held-pkg", result.packages)
        self.assertIn("held-pkg", result.held[0])
        self.assertNotIn("secret", result.held[0])
        self.assertEqual(before, result.before)
        self.assertEqual(after, result.after)

    def test_newer_base_repairs_stale_debian_pin_and_keeps_inherited_upgrade(self):
        item = layout("web")
        first, second, replay = mock.Mock(), mock.Mock(), mock.Mock()
        before = item.packages | {"libpcre2-8-0": "98.0-1", "extra": "1.0-1"}
        after = before | {"libpcre2-8-0": "99.0-1", "extra": "2.0-1"}
        first.inventory.return_value = before
        second.inventory.return_value = after
        replay.inventory.return_value = after

        def compare(a, b):
            # Only synthetic versions and equality are used in this fixture.
            if a == b:
                return 0
            av, bv = int(a.split(".")[0]), int(b.split(".")[0])
            return (av > bv) - (av < bv)

        first.compare.side_effect = second.compare.side_effect = (
            replay.compare.side_effect
        ) = compare
        latest = ("20990101T000000Z", "20990101T010000Z")
        archives = {
            archive: {old, new}
            for archive, old, new in zip(refresh.ARCHIVES, item.stamps, latest)
        }

        def versions(instance, names):
            inventory = item.packages if instance is first else after
            return {name: {inventory[name]} for name in names}

        success = mock.Mock(returncode=0, stdout="", stderr="")
        with (
            mock.patch.object(
                refresh,
                "probe",
                side_effect=[
                    contextlib.nullcontext(probe) for probe in (first, second, replay)
                ],
            ),
            mock.patch.object(refresh, "configure_apt") as configure,
            mock.patch.object(refresh, "apt_versions", side_effect=versions),
            mock.patch.object(refresh, "apt_install", return_value=success) as install,
            mock.patch.object(refresh, "apt_upgrade", return_value=success),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = refresh.resolve_debian(item, archives)
        self.assertEqual(latest, result.stamps)
        self.assertEqual(after, result.packages)
        self.assertEqual(
            [
                mock.call(first, item.stamps),
                mock.call(second, latest),
                mock.call(replay, latest),
            ],
            configure.call_args_list,
        )
        self.assertFalse(any(call.args[0] is first for call in install.call_args_list))


class WriteTransactionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.layouts = []
        for component in refresh.COMPONENTS:
            path = self.root / "apps" / component / "Dockerfile"
            path.parent.mkdir(parents=True)
            path.write_bytes(dockerfile(component))
            self.layouts.append(layout(component, root=self.root))

    def changes(self):
        result = []
        for item in self.layouts:
            value = "2.0-r0" if item.alpine else "2.0-1"
            result.append(
                refresh.Change(
                    item,
                    refresh.render(
                        item, item.packages | {"inherited-example": value}, item.stamps
                    ),
                )
            )
        return result

    def test_malformed_manifest_returns_failure_without_writes(self):
        malformed = index(self.layouts[0].digest)
        malformed["mediaType"] = []
        with (
            mock.patch.object(refresh, "ROOT", self.root),
            mock.patch.object(
                refresh, "command", return_value=mock.Mock(stdout=json.dumps(malformed))
            ),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, refresh.main(["--write", "--component", "core-api"]))
        for item in self.layouts:
            self.assertEqual(item.original, item.path.read_bytes())

    def test_digest_only_drift_is_not_an_os_change(self):
        for item in self.layouts:
            for digest in (item.digest, OTHER_DIGEST):
                resolution = refresh.Resolution(
                    item.packages, item.stamps, [], item.packages, item.packages
                )
                if item.alpine:
                    responses = [index(item.digest), index(digest)]
                else:
                    upstream = index(OTHER_DIGEST)
                    upstream["manifests"][0]["digest"] = digest
                    responses = [
                        {
                            "mediaType": "application/vnd.oci.image.manifest.v1+json",
                            "digest": item.digest,
                        },
                        {"os": "linux", "architecture": "amd64"},
                        upstream,
                    ]
                with (
                    mock.patch.object(refresh, "ROOT", self.root),
                    mock.patch.object(
                        refresh,
                        "command",
                        side_effect=[
                            mock.Mock(stdout=json.dumps(data)) for data in responses
                        ],
                    ),
                    mock.patch.object(
                        refresh,
                        "resolve_alpine" if item.alpine else "resolve_debian",
                        return_value=resolution,
                    ),
                    mock.patch.object(refresh, "snapshots", return_value={}),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    self.assertEqual(
                        0, refresh.main(["--check", "--component", item.component])
                    )
                self.assertEqual(item.original, item.path.read_bytes())
                self.assertEqual(
                    digest != item.digest,
                    "digest drift; Dependabot" in output.getvalue(),
                )
                self.assertIn("No OS package edits", output.getvalue())

    def test_write_all_and_second_write_is_noop(self):
        changes = self.changes()
        refresh.publish(changes)
        for change in changes:
            updated = layout(change.layout.component, root=self.root)
            self.assertEqual(change.updated, updated.original)
            self.assertEqual(
                updated.original,
                refresh.render(updated, updated.packages, updated.stamps),
            )
            refresh.publish([refresh.Change(updated, updated.original)])
        self.assertEqual([], list(self.root.rglob(".runtime-refresh-*")))

    def test_partial_replace_failure_restores_all(self):
        replace = os.replace
        calls = 0

        def fail_second(source, destination):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated second replacement failure")
            replace(source, destination)

        with (
            mock.patch.object(refresh.os, "replace", side_effect=fail_second),
            self.assertRaises(OSError),
        ):
            refresh.publish(self.changes())
        for item in self.layouts:
            self.assertEqual(item.original, item.path.read_bytes())
        self.assertEqual([], list(self.root.rglob(".runtime-refresh-*")))

    def test_concurrent_edit_prevents_all_writes(self):
        edited = self.layouts[1]
        edited.path.write_bytes(edited.original + b"\n# editor change\n")
        with self.assertRaisesRegex(refresh.RefreshError, "Concurrent edit"):
            refresh.publish(self.changes())
        self.assertEqual(self.layouts[0].original, self.layouts[0].path.read_bytes())
        self.assertTrue(edited.path.read_bytes().endswith(b"# editor change\n"))

    def test_check_default_write_then_noop_and_resolution_failure(self):
        def alpine(item):
            packages = item.packages | {"inherited-example": "2.0-r0"}
            return refresh.Resolution(packages, None, [], item.packages, packages)

        with (
            mock.patch.object(refresh, "ROOT", self.root),
            mock.patch.object(refresh, "inspect_image", return_value=DIGEST),
            mock.patch.object(refresh, "resolve_alpine", side_effect=alpine),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(1, refresh.main(["--component", "core-api"]))
            self.assertEqual(
                self.layouts[0].original, self.layouts[0].path.read_bytes()
            )
            self.assertEqual(0, refresh.main(["--write", "--component", "core-api"]))
            self.assertEqual(0, refresh.main(["--check", "--component", "core-api"]))
        self.layouts[0].path.write_bytes(self.layouts[0].original)
        stamps = self.layouts[1].stamps
        archives = {
            archive: {stamp} for archive, stamp in zip(refresh.ARCHIVES, stamps)
        }
        with (
            mock.patch.object(refresh, "ROOT", self.root),
            mock.patch.object(refresh, "inspect_image", return_value=DIGEST),
            mock.patch.object(refresh, "snapshots", return_value=archives),
            mock.patch.object(refresh, "resolve_alpine", side_effect=alpine),
            mock.patch.object(
                refresh,
                "resolve_debian",
                side_effect=refresh.RefreshError("index unavailable"),
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, refresh.main(["--write"]))
        for item in self.layouts:
            self.assertEqual(item.original, item.path.read_bytes())


if __name__ == "__main__":
    unittest.main()
