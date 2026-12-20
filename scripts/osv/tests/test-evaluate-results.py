from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from io import StringIO
from pathlib import Path

from ruamel.yaml import YAML

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
EVALUATOR = REPOSITORY_ROOT / "scripts" / "osv" / "evaluate-results.py"
WORKFLOWS = REPOSITORY_ROOT / ".github" / "workflows"
CROSS_SPAWN = {"ecosystem": "npm", "name": "cross-spawn", "version": "7.0.6"}
GHSA = "GHSA-ghv9-86vm-4v8m"
CVE = "CVE-2026-137199"


def affected(*events, package=CROSS_SPAWN, range_type="SEMVER", versions=()):
    version_range = {"type": range_type, "events": list(events)}
    if range_type == "GIT":
        version_range["repo"] = "https://example.test/repo.git"
    return {
        "package": {key: package[key] for key in ("ecosystem", "name")},
        "ranges": [version_range] if events else [],
        "versions": list(versions),
    }


def advisory(*entries, advisory_id=GHSA, aliases=(CVE,)):
    return {"id": advisory_id, "aliases": list(aliases), "affected": list(entries)}


def group(score, ids=(GHSA,), aliases=(GHSA, CVE)):
    return {"ids": list(ids), "aliases": list(aliases), "max_severity": score}


def report(*records, groups=None, package=CROSS_SPAWN):
    return {"results": [{
        "source": {"path": "pnpm-lock.yaml", "type": "lockfile"},
        "packages": [{"package": package, "groups": groups or [group("9.2")],
                      "vulnerabilities": list(records)}],
    }]}


FIXED = affected({"introduced": "7.0.0"}, {"fixed": "7.1.0"})
EARLIER = affected({"introduced": "0"}, {"fixed": "6.0.7"})


class OsvPolicyEvaluatorTest(unittest.TestCase):
    def evaluate(self, document, scanner_code=1, *, unwritable_summary=False,
                 empty_path=False, missing_comparator=False, broken_comparator=False):
        with tempfile.TemporaryDirectory(prefix="offertrack-osv-policy-") as directory:
            fixture = Path(directory)
            results_file = fixture / "osv-results.json"
            summary_file = fixture / "summary.md"
            if document is not None:
                results_file.write_text(
                    document if isinstance(document, str) else json.dumps(document), encoding="utf-8"
                )
            if unwritable_summary:
                summary_file.mkdir()
            env = dict(os.environ)
            if empty_path:
                env["PATH"] = ""
            if missing_comparator:
                env["PYTHONPATH"] = ""
            if broken_comparator:
                (fixture / "semver.py").write_text(
                    "class Version:\n"
                    "    @staticmethod\n"
                    "    def parse(value):\n"
                    "        raise RuntimeError('raw comparator diagnostic')\n",
                    encoding="utf-8",
                )
                env["PYTHONPATH"] = str(fixture)
            flags = ["-S"] if missing_comparator else []
            result = subprocess.run(
                [sys.executable, *flags, str(EVALUATOR), "--results", str(results_file),
                 "--scanner-exit-code", str(scanner_code), "--summary", str(summary_file)],
                capture_output=True, encoding="utf-8", check=False,
                env=env,
            )
            summary = summary_file.read_text(encoding="utf-8") if summary_file.is_file() else ""
            return result, summary

    def test_clean_scan_passes(self):
        result, summary = self.evaluate({"results": []}, 0)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("**Total groups:** 0", summary)

    def test_observed_cross_spawn_fails_even_with_an_earlier_version_line(self):
        result, summary = self.evaluate(report(advisory(FIXED, EARLIER)))
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("**Critical groups with a confirmed fix:** 1", summary)
        self.assertIn(f"`npm` `cross-spawn` `7.0.6` · `{GHSA}` · CVSS `9.2` · Confirmed (`7.1.0`)", summary)

    def test_observed_guava_compound_versions_preserve_applicable_fix_evidence(self):
        # Minimal excerpt from PR run 49622711738, artifact 16919370891.
        package = {"ecosystem": "Maven", "name": "com.google.guava:guava", "version": "33.6.0-jre"}
        ghsa, cve, fixed = "GHSA-xxph-c9ww-hj94", "CVE-2026-102554", "33.7.2-android"
        entry = affected({"introduced": "4.0"}, {"fixed": fixed}, package=package, range_type="ECOSYSTEM",
                         versions=("22.0-rc1-android", "23.0-rc1-android", "33.6.0-jre", "33.7.1-jre"))
        finding_group = group("8.2", ids=(ghsa,), aliases=(cve, ghsa))
        document = report(advisory(entry, advisory_id=ghsa, aliases=(cve,)), groups=[finding_group], package=package)
        document["results"][0]["source"]["path"] = "/github/workspace/osv-maven-dependencies.json"
        for score, expected_exit in (("8.2", 0), ("9.2", 1)):
            with self.subTest(score=score):
                finding_group["max_severity"] = score
                result, summary = self.evaluate(document, 1)
                self.assertEqual(expected_exit, result.returncode, result.stderr + summary)
                self.assertIn(f"`{ghsa}` · CVSS `{score}` · Confirmed (`{fixed}`)", summary)

        entry["versions"].append(fixed)
        result, summary = self.evaluate(document, 1)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Indeterminate", summary)
        self.assertIn("still identify the proposed fixed version as affected", summary)
        self.assertNotIn(f"Confirmed (`{fixed}`)", summary)
        self.assertIn("**Critical groups with a confirmed fix:** 0", summary)

    def test_earlier_version_line_alone_and_future_version_line_do_not_fail(self):
        later = affected({"introduced": "8.0.0"}, {"fixed": "8.0.1"})
        for entry in (EARLIER, later):
            with self.subTest(entry=entry):
                result, summary = self.evaluate(report(advisory(entry)))
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn("Indeterminate", summary)

    def test_threshold_numeric_and_string(self):
        for score, expected in ((8.9, 0), ("8.9", 0), (9.0, 1), ("9.0", 1), ("10", 1)):
            with self.subTest(score=score):
                result, summary = self.evaluate(report(advisory(FIXED), groups=[group(score)]))
                self.assertEqual(expected, result.returncode, result.stderr)
                self.assertIn("Confirmed (`7.1.0`)", summary)
                self.assertIn("**High findings:** 1" if expected == 0 else "**Critical findings:** 1", summary)

    def test_critical_without_a_fix_remains_visible(self):
        for entry in (
            affected({"introduced": "0"}),
            affected({"introduced": "0"}, {"last_affected": "7.0.6"}),
            affected({"introduced": "0"}, {"limit": "7.1.0"}),
            affected({"introduced": "0"}, {"limit": "7.0.7"}, {"fixed": "7.1.0"}),
            affected(versions=["7.0.6"]),
        ):
            with self.subTest(entry=entry):
                result, summary = self.evaluate(report(advisory(entry)))
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn("**Critical findings:** 1", summary)
                self.assertIn("No applicable fix", summary)

    def test_indeterminate_metadata_cannot_confirm_a_patch(self):
        for records in (
            (),
            (advisory(),),
            ({"id": GHSA},),
            (advisory(affected(versions=["7.0.5"])),),
            (advisory(affected({"introduced": "0"}, {"fixed": "7.1.x"})),),
            (advisory(affected({"introduced": "0"}, {"fixed": "a" * 40}, range_type="GIT")),),
            (advisory(FIXED, advisory_id="GHSA-unrelated", aliases=()),),
            (advisory(affected(*FIXED["ranges"][0]["events"], package=dict(CROSS_SPAWN, name="other"))),),
            (advisory(affected(*FIXED["ranges"][0]["events"], package=dict(CROSS_SPAWN, ecosystem="Maven"))),),
        ):
            with self.subTest(records=records):
                result, summary = self.evaluate(report(*records))
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn("Indeterminate", summary)
                self.assertNotIn("Confirmed (", summary)
        result, summary = self.evaluate(report(advisory(FIXED), package=dict(CROSS_SPAWN, ecosystem="Unsupported")))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Indeterminate", summary)

    def test_aliases_resolve_to_advisories_in_the_same_package(self):
        linked = advisory(advisory_id=GHSA, aliases=(CVE,))
        fixed = advisory(FIXED, advisory_id=CVE, aliases=())
        result, summary = self.evaluate(report(fixed, linked, groups=[group(9.2, aliases=())]))
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Confirmed (`7.1.0`)", summary)
        result, _ = self.evaluate(report(advisory(FIXED), groups=[group(9.2, ids=(CVE,), aliases=())]))
        self.assertEqual(1, result.returncode, result.stderr)
        result, _ = self.evaluate(report(fixed, groups=[group(9.2, aliases=(CVE,))]))
        self.assertEqual(1, result.returncode, result.stderr)
        third_id = "OSV-transitive"
        middle = advisory(advisory_id=CVE, aliases=(third_id,))
        last = advisory(FIXED, advisory_id=third_id, aliases=())
        result, _ = self.evaluate(report(last, middle, linked, groups=[group(9.2, aliases=())]))
        self.assertEqual(1, result.returncode, result.stderr)

    def test_alias_ranges_choose_earliest_fix_unaffected_by_the_whole_group(self):
        later = affected({"introduced": "7.0.0"}, {"fixed": "7.2.0"})
        first = advisory(FIXED)
        second = advisory(later, advisory_id=CVE, aliases=())
        combined = advisory(dict(FIXED, ranges=FIXED["ranges"] + later["ranges"]))
        for records in ((first, second), (second, first), (combined,)):
            with self.subTest(records=records):
                result, summary = self.evaluate(report(*records))
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertIn("Confirmed (`7.2.0`)", summary)
                self.assertNotIn("Confirmed (`7.1.0`)", summary)
                self.assertIn("**Total groups:** 1", summary)
                self.assertIn("**Critical groups with a confirmed fix:** 1", summary)

    def test_alias_explicitly_listing_the_fix_reports_conflict(self):
        listed = advisory(affected(versions=["7.1.0"]), advisory_id=CVE, aliases=())
        result, summary = self.evaluate(report(listed, advisory(FIXED)))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Indeterminate", summary)
        self.assertIn("still identify the proposed fixed version as affected", summary)
        self.assertIn("**Critical groups with a confirmed fix:** 0", summary)

    def test_unrelated_withdrawn_and_other_package_records_do_not_veto(self):
        open_range = affected({"introduced": "7.0.0"})
        unrelated = advisory(open_range, advisory_id="GHSA-other", aliases=())
        withdrawn = dict(advisory(open_range, advisory_id=CVE, aliases=()), withdrawn="2026-12-14T00:00:00Z")
        other_package = advisory(affected({"introduced": "0"}, package=dict(CROSS_SPAWN, name="other")),
                                 advisory_id="GHSA-other-package", aliases=(CVE,))
        groups = [group(9.2), group(8.9, ids=("GHSA-other",), aliases=())]
        result, summary = self.evaluate(report(unrelated, withdrawn, other_package, advisory(FIXED), groups=groups))
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Confirmed (`7.1.0`)", summary)
        self.assertIn("**Total groups:** 2", summary)
        self.assertIn("**High findings:** 1", summary)

    def test_mixed_groups_are_counted_once_and_unknown_scores_are_visible(self):
        ids = ["GHSA-high", "GHSA-medium", "GHSA-low", "GHSA-unfixed"]
        records = [advisory(FIXED), advisory(advisory_id=ids[-1], aliases=())]
        groups = [group(9.2, ids=(GHSA, CVE))]
        groups.extend(group(score, ids=(identifier,), aliases=())
                      for score, identifier in zip((7, 4, 0, 9.5), ids))
        groups.extend(group(score, ids=(f"GHSA-unknown-{index}",), aliases=())
                      for index, score in enumerate((None, "bad", "NaN", "inf", "10.1", True)))
        result, summary = self.evaluate(report(*records, groups=groups))
        self.assertEqual(1, result.returncode, result.stderr)
        for label, count in (("Critical", 2), ("High", 1), ("Medium", 1), ("Low", 1), ("Unknown", 6)):
            self.assertIn(f"**{label} findings:** {count}", summary)
        self.assertIn("**Total groups:** 11", summary)
        self.assertIn("CVSS `unknown`", summary)

    def test_only_the_applicable_interval_can_prove_the_fix(self):
        current = {"introduced": "7.0.0"}
        old_patch = {"fixed": "6.0.7"}
        very_old = {"introduced": "0"}
        patch = {"fixed": "7.1.0"}
        for entry, expected in (
            (affected(very_old, old_patch, current), 0),
            (affected(very_old, old_patch, current, patch), 1),
            (affected(current, patch, very_old, old_patch), 1),
            (affected(current, {"fixed": "7.0.6"}), 0),
        ):
            with self.subTest(entry=entry):
                result, _ = self.evaluate(report(advisory(entry)))
                self.assertEqual(expected, result.returncode, result.stderr)
        # A proposed patch still inside another applicable range in the same record.
        result, summary = self.evaluate(report(advisory(FIXED, affected(current))))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Indeterminate", summary)

    def test_fixed_and_last_affected_are_legal_in_separate_ranges(self):
        old = affected({"introduced": "0"}, {"last_affected": "6.0.7"})
        combined = dict(FIXED, ranges=FIXED["ranges"] + old["ranges"])
        result, summary = self.evaluate(report(advisory(combined)))
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Confirmed (`7.1.0`)", summary)

    def test_ecosystem_ordering_and_prereleases(self):
        for ecosystem, name, installed, fixed, range_type in (
            ("npm", "pkg", "2.0.0-rc.2", "2.0.0-rc.10", "SEMVER"),
            ("npm", "pkg", "2.0.0-rc.10", "2.0.0", "SEMVER"),
            ("PyPI", "Mixed.Name", "1!2.0rc2", "1!2.0rc10", "ECOSYSTEM"),
            ("PyPI", "pkg", "1.0.post2", "1.0.post10", "ECOSYSTEM"),
            ("PyPI", "pkg", "2.0.post10", "1!1.0", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-rc2", "2.0-final", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.9", "2.10", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-rc2", "2.0.rc10", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0.rc1", "2.0-rc2", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-SNAPSHOT", "2.0.RELEASE", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-ga", "2.0-sp1", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-b9", "2.0-m1", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-rc-1", "2.0", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-rc-2", "2.0-rc-10", "ECOSYSTEM"),
            ("Maven", "com.google.guava:guava", "22.0-rc1-android", "23.0-rc1-android", "ECOSYSTEM"),
            ("Maven", "com.google.guava:guava", "33.7.1-jre", "33.7.2-android", "ECOSYSTEM"),
        ):
            with self.subTest(ecosystem=ecosystem, installed=installed, fixed=fixed):
                package = {"ecosystem": ecosystem, "name": name, "version": installed}
                entry = affected({"introduced": "0"}, {"fixed": fixed},
                                 package=dict(package, name=name.replace("Mixed.Name", "mixed-name")),
                                 range_type=range_type)
                result, summary = self.evaluate(report(advisory(entry), package=package))
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertIn(f"Confirmed (`{fixed}`)", summary)
                package["version"] = fixed
                result, _ = self.evaluate(report(advisory(entry), package=package))
                self.assertEqual(0, result.returncode, result.stderr)
        result, _ = self.evaluate(report(advisory(affected({"introduced": "0"}, {"fixed": "7.0.6+build"}))))
        self.assertEqual(0, result.returncode, result.stderr)
        package = {"ecosystem": "Maven", "name": "org.example:package", "version": "2.0.RELEASE"}
        entry = affected({"introduced": "0"}, {"fixed": "2.0.0"}, package=package, range_type="ECOSYSTEM")
        result, _ = self.evaluate(report(advisory(entry), package=package))
        self.assertEqual(0, result.returncode, result.stderr)

    def test_maven_equivalent_rc_versions_conflict_with_listed_evidence(self):
        package = {"ecosystem": "Maven", "name": "org.example:package", "version": "2.0-beta2"}
        for fixed, listed in (("2.0-rc-1", "2.0-rc1"), ("2.0-rc1", "2.0-rc-1")):
            with self.subTest(fixed=fixed, listed=listed):
                entry = affected({"introduced": "0"}, {"fixed": fixed}, package=package,
                                 range_type="ECOSYSTEM", versions=[listed])
                result, summary = self.evaluate(report(advisory(entry), package=package))
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn("Indeterminate", summary)
                self.assertIn("still identify the proposed fixed version as affected", summary)

    def test_maven_mixed_separator_boundary_is_indeterminate_in_either_alias_order(self):
        package = {"ecosystem": "Maven", "name": "org.example:package", "version": "2.0-beta1"}
        first = advisory(affected({"introduced": "0"}, {"fixed": "2.0-rc2"}, package=package, range_type="ECOSYSTEM"))
        for mixed in ("2.0.rc-1", "2.0.rc-1-android"):
            second = advisory(affected({"introduced": "0"}, {"fixed": mixed}, package=package, range_type="ECOSYSTEM"),
                              advisory_id=CVE, aliases=())
            for records in ((first, second), (second, first)):
                with self.subTest(boundary=mixed, first=records[0]["id"]):
                    result, summary = self.evaluate(report(*records, groups=[group("9.2")], package=package), 1)
                    self.assertEqual(0, result.returncode, result.stderr + summary)
                    self.assertIn("Indeterminate", summary)
                    self.assertIn("unsupported or ambiguous range", summary)
                    self.assertNotIn("Confirmed (", summary)

    def test_unsupported_maven_evidence_is_indeterminate(self):
        package = {"ecosystem": "Maven", "name": "org.example:package", "version": "2.0-rc1"}
        for unsupported in ("[1.0,2.0)", "2.0.*", "${project.version}", "1" * 513, "2.0-a-1",
                            "2.0-rc1-jre-vendor", "2.0.rc-1", "2.0.rc-1-android"):
            with self.subTest(unsupported=unsupported):
                entry = affected({"introduced": "0"}, {"fixed": "2.0"}, package=package,
                                 range_type="ECOSYSTEM", versions=[unsupported])
                result, summary = self.evaluate(report(advisory(entry), package=package))
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn("Indeterminate", summary)
                self.assertIn("unsupported listed version", summary)

    def test_malformed_ranges_are_technical_errors_before_fixability(self):
        untrusted = "advisory-payload\n::warning::unsafe"
        cases = (
            (affected({"fixed": untrusted}), "must contain an introduced event"),
            (dict(affected(), ranges=[{"type": "SEMVER", "events": []}]), "must not be empty"),
            (affected({"introduced": "0", "fixed": untrusted}), "Invalid OSV range event"),
            (affected({"introduced": "0"}, {"fixed": "7.1.0"}, {"last_affected": untrusted}),
             "cannot contain both fixed and last_affected events"),
        )
        for entry, diagnostic in cases:
            for package in (CROSS_SPAWN, dict(CROSS_SPAWN, ecosystem="Unsupported", version=untrusted)):
                with self.subTest(diagnostic=diagnostic, ecosystem=package["ecosystem"]):
                    result, summary = self.evaluate(report(advisory(entry), package=package), 1)
                    self.assertEqual(2, result.returncode)
                    self.assertIn(diagnostic, result.stderr)
                    self.assertNotIn("advisory-payload", result.stderr)
                    self.assertNotIn("::warning", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual("", summary)
        unrelated = advisory(cases[0][0], advisory_id="GHSA-unrelated", aliases=())
        result, summary = self.evaluate(report(advisory(FIXED), unrelated), 1)
        self.assertEqual(2, result.returncode)
        self.assertIn("must contain an introduced event", result.stderr)
        self.assertEqual("", summary)

    def test_malformed_reports_and_summary_errors_use_technical_exit(self):
        for document in (
            None, "", "{", '{"results": {}}', '{"results": [], "results": []}', '{"results": NaN}',
            {"results": [{}]}, {"results": [{"packages": {}}]}, {"results": [{"packages": [{}]}]},
            report(advisory(FIXED), groups=[group(9, ids=(42,))]),
            report(advisory(affected({"introduced": "0", "fixed": "7.1.0"}))),
            report({"id": GHSA, "affected": {}}),
        ):
            with self.subTest(document=document):
                result, summary = self.evaluate(document, 0)
                self.assertEqual(2, result.returncode)
                self.assertIn("error:", result.stderr)
                self.assertEqual("", summary)
        result, _ = self.evaluate({"results": []}, 0, unwritable_summary=True)
        self.assertEqual(2, result.returncode)
        self.assertIn("could not process results or write the summary", result.stderr)

    def test_comparison_succeeds_without_external_executables(self):
        result, summary = self.evaluate(report(advisory(FIXED)), empty_path=True)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Confirmed (`7.1.0`)", summary)

    def test_missing_or_broken_comparator_is_a_sanitized_technical_error(self):
        result, summary = self.evaluate({"results": []}, 0, missing_comparator=True)
        self.assertEqual(2, result.returncode)
        self.assertIn("comparator dependencies are unavailable", result.stderr)
        self.assertEqual("", summary)
        result, summary = self.evaluate(report(advisory(FIXED)), broken_comparator=True)
        self.assertEqual(2, result.returncode)
        self.assertIn("OSV evaluation error", result.stderr)
        self.assertNotIn("raw comparator diagnostic", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual("", summary)

    def test_scanner_exit_code_must_match_findings(self):
        for document, code, error in (
            (report(advisory(FIXED)), 0, "exit code and findings disagree"),
            ({"results": []}, 1, "exit code and findings disagree"),
            ({"results": []}, 127, "Unexpected OSV-Scanner exit code"),
            ({"results": []}, "", "invalid int value"),
        ):
            with self.subTest(code=code):
                result, summary = self.evaluate(document, code)
                self.assertEqual(2, result.returncode)
                self.assertIn(error, result.stderr)
                self.assertEqual("", summary)

    def test_summary_sanitizes_untrusted_fields_and_excludes_advisory_prose(self):
        injection = "`\n::warning::[link](https://example.test) <img>\x1b[31m"
        doc = report(dict(advisory(), details=injection), package={"ecosystem": "npm" + injection,
                     "name": "name" + injection, "version": "7" + injection},
                     groups=[group(9, ids=(GHSA + injection,), aliases=())])
        result, summary = self.evaluate(doc)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("name??::warning::?link??https://example.test?", summary)
        self.assertNotRegex(summary, r"(?m)^::")
        for unsafe in ("[link]", "<img>", "\x1b", injection):
            self.assertNotIn(unsafe, summary + result.stdout + result.stderr)


def load_workflow(source):
    return YAML(typ="safe", pure=True).load(source)


class DependabotPolicyTest(unittest.TestCase):
    def assert_policy(self, config):
        self.assertEqual({"version", "updates"}, set(config))
        self.assertIs(type(config["version"]), int)
        self.assertEqual(2, config["version"])
        entries = config["updates"]
        self.assertCountEqual(["npm", "maven", "pip", "github-actions", "docker"],
                              [entry["package-ecosystem"] for entry in entries])
        updates = {entry["package-ecosystem"]: entry for entry in entries}
        for entry in entries:
            self.assertIs(type(entry["open-pull-requests-limit"]), int)
        for ecosystem, directory, group in (
            ("npm", "/", "npm-security"), ("maven", "/apps/core-api", "maven-security"),
            ("pip", "/apps/ai-service", "python-security"), ("github-actions", "/", "actions-security"),
        ):
            self.assertEqual({
                "package-ecosystem": ecosystem, "directory": directory,
                "schedule": {"interval": "monthly"}, "open-pull-requests-limit": 0,
                "groups": {group: {"applies-to": "security-updates", "patterns": ["*"]}},
            }, updates[ecosystem])
        docker = updates["docker"]
        self.assertEqual({"package-ecosystem", "directories", "schedule", "open-pull-requests-limit", "allow", "ignore"}, set(docker))
        self.assertEqual({"interval": "weekly"}, docker["schedule"])
        self.assertEqual(1, docker["open-pull-requests-limit"])
        self.assertCountEqual(["/apps/core-api", "/apps/web", "/apps/ai-service"], docker["directories"])
        self.assertCountEqual([{"dependency-name": name} for name in ("eclipse-temurin", "node", "python")], docker["allow"])
        ignores = deepcopy(docker["ignore"])
        for entry in ignores:
            entry["versions"] = [re.sub(r"^>=\s*", ">= ", value) for value in entry["versions"]]
        self.assertCountEqual([
            {"dependency-name": name, "versions": [version]}
            for name, version in (("eclipse-temurin", ">= 26"), ("node", ">= 25"), ("python", ">= 3.12"))
        ], ignores)

    def test_application_image_policy(self):
        source = (REPOSITORY_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8")
        config = load_workflow(source)
        self.assert_policy(config)
        for position in range(len(config["updates"])):
            with self.subTest(docker_position=position):
                equivalent = deepcopy(config)
                entries = equivalent["updates"]
                docker = next(entry for entry in entries if entry["package-ecosystem"] == "docker")
                entries.remove(docker)
                entries.insert(position, docker)
                entries.reverse()
                for key in ("directories", "allow", "ignore"):
                    docker[key].reverse()
                docker["ignore"][0]["versions"][0] = docker["ignore"][0]["versions"][0].replace(" ", "")
                emitter = YAML(typ="safe", pure=True)
                emitter.default_flow_style = True
                output = StringIO()
                emitter.dump(equivalent, output)
                self.assertNotEqual(source, output.getvalue())
                self.assert_policy(load_workflow(output.getvalue()))

    def test_policy_regressions(self):
        config = load_workflow((REPOSITORY_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
        for key, value in (
            ("open-pull-requests-limit", 2), ("open-pull-requests-limit", True), ("schedule", {"interval": "daily"}),
            ("directories", ["/"]), ("allow", [{"dependency-name": "*"}]),
            ("ignore", [{"dependency-name": "python", "versions": [">= 3.13"]}]),
        ):
            damaged = deepcopy(config)
            docker = next(entry for entry in damaged["updates"] if entry["package-ecosystem"] == "docker")
            docker[key] = value
            with self.subTest(key=key), self.assertRaises(AssertionError):
                self.assert_policy(damaged)
        for key, value in (("open-pull-requests-limit", 1), ("open-pull-requests-limit", False), ("groups", {})):
            damaged = deepcopy(config)
            next(entry for entry in damaged["updates"] if entry["package-ecosystem"] == "npm")[key] = value
            with self.subTest(key=key), self.assertRaises(AssertionError):
                self.assert_policy(damaged)


def command_lines(step):
    lines = (line.strip() for line in step.get("run", "").splitlines())
    script = "\n".join(line for line in lines if line and not line.startswith("#"))
    return script.replace("\\\n", " ").splitlines()


def action(step):
    return step.get("uses", "").split("@", 1)[0].lower()


def workflow_nodes(workflow):
    yield workflow
    for job in workflow["jobs"].values():
        yield job
        yield from job.get("steps", [])


def execution_fields(node):
    return (*node.get("env", {}).values(), *node.get("with", {}).values(),
            node.get("if", ""), node.get("uses", ""))


def condition_expression(value):
    return str(value).strip().removeprefix("${{").removesuffix("}}").strip()


class OsvWorkflowContractTest(unittest.TestCase):
    def find_step(self, steps, predicate, description):
        matching = [step for step in steps if predicate(step)]
        self.assertEqual(1, len(matching), f"Expected one {description} step")
        return matching[0]

    def run_step(self, steps, marker):
        return self.find_step(steps, lambda step: any(marker in line for line in command_lines(step)), marker)

    def assert_advisory_workflow(self, workflow):
        triggers = workflow["on"]
        self.assertCountEqual(triggers, ("pull_request", "workflow_dispatch"))
        if isinstance(triggers, dict):
            for event, filters in triggers.items():
                self.assertIn(filters, (None, {}), f"Unexpected filters for {event}")

        permissions = {"contents": "read"}
        self.assertEqual(permissions, workflow["permissions"])
        for job in workflow["jobs"].values():
            self.assertEqual(permissions, job.get("permissions", workflow["permissions"]))
        for node in workflow_nodes(workflow):
            self.assertIs(False, node.get("continue-on-error", False))
            self.assertNotIn("secrets", node)
            self.assertNotIn(action(node), {"google-github-actions/auth", "aws-actions/configure-aws-credentials", "azure/login"})
            for value in (*execution_fields(node), *command_lines(node)):
                self.assertNotRegex(str(value), r"(?i)\$\{\{[^}]*\bsecrets\b")
            for line in command_lines(node):
                self.assertNotRegex(line, r"^(?:gcloud auth|aws (?:configure|sts)|az login)\b")

        scan = workflow["jobs"]["scan"]
        self.assertEqual("OSV dependency scan (advisory)", scan["name"])
        self.assertNotIn("if", scan)
        steps = scan["steps"]
        checkout = self.find_step(steps, lambda step: action(step) == "actions/checkout", "checkout")
        self.assertEqual("false", str(checkout["with"]["persist-credentials"]).lower())
        isolate = self.run_step(steps, "-m pip")
        policy_tests = self.run_step(steps, "scripts/osv/tests/test-evaluate-results.py")
        split = self.run_step(steps, "scripts/osv/split-pnpm-lockfile.sh")
        maven = self.run_step(steps, "./mvnw")
        inventory = self.run_step(steps, "target/osv-dependency-tree.json > osv-maven-dependencies.json")
        scanner = self.find_step(steps, lambda step: step.get("id") == "osv", "OSV scanner")
        evaluate = self.run_step(steps, "scripts/osv/evaluate-results.py")
        upload = self.find_step(steps, lambda step: action(step) == "actions/upload-artifact", "artifact upload")
        for earlier, later in ((checkout, isolate), (isolate, policy_tests), (policy_tests, scanner),
                               (split, scanner), (maven, inventory), (inventory, scanner),
                               (scanner, evaluate), (evaluate, upload)):
            self.assertLess(steps.index(earlier), steps.index(later))

        python = '"$RUNNER_TEMP/osv-evaluator/bin/python"'
        self.assertIn('python -m venv "$RUNNER_TEMP/osv-evaluator"', command_lines(isolate))
        pip_install, evaluator_install = (line for line in command_lines(isolate) if "-m pip" in line)
        for command, requirements in (
            (pip_install, "apps/ai-service/requirements-pip.txt"),
            (evaluator_install, "scripts/osv/requirements.txt"),
        ):
            self.assertTrue(command.startswith(python + " -m pip "))
            for required in ("install", "--only-binary=:all:", "--require-hashes", f"-r {requirements}"):
                self.assertIn(required, command)
        self.assertIn(f"{python} scripts/osv/tests/test-evaluate-results.py", command_lines(policy_tests))
        self.assertEqual("apps/core-api", maven["working-directory"])
        tree = " ".join(command_lines(maven))
        for required in ("dependency:tree", "-DoutputType=json", "-DoutputFile=target/osv-dependency-tree.json"):
            self.assertIn(required, tree)
        self.assertIn('ecosystem: "Maven"', command_lines(inventory))

        self.assertEqual("bash", scanner["shell"])
        scanner_lines = command_lines(scanner)
        docker_line = next(line for line in scanner_lines if line.startswith("docker run "))
        docker_args = docker_line.split()
        for required in (
            "ghcr.io/google/osv-scanner-action:v2.3.8", "--format=json", "--output-file=osv-results.json",
            "--config=osv-scanner.toml", "--lockfile=pnpm-lock.yaml:.osv-pnpm-lockfiles/environment/pnpm-lock.yaml",
            "--lockfile=pnpm-lock.yaml:.osv-pnpm-lockfiles/project/pnpm-lock.yaml",
            "--lockfile=osv-scanner:osv-maven-dependencies.json", "--lockfile=apps/ai-service/pylock.toml",
            "--lockfile=pylock.toml:apps/ai-service/pylock.test.toml",
        ):
            self.assertIn(required, docker_args)
        index = scanner_lines.index(docker_line)
        self.assertEqual("set +e", scanner_lines[index - 1])
        self.assertEqual(["scanner_exit_code=$?", "set -e"], scanner_lines[index + 1:index + 3])
        self.assertIn('echo "exit_code=$scanner_exit_code" >> "$GITHUB_OUTPUT"', scanner_lines[index + 3:])

        self.assertEqual("bash", evaluate["shell"])
        self.assertEqual("always()", condition_expression(evaluate.get("if")))
        self.assertRegex(evaluate["env"]["SCANNER_EXIT_CODE"], r"\A\s*\$\{\{\s*steps\.osv\.outputs\.exit_code\s*\}\}\s*\Z")
        evaluate_cli = command_lines(evaluate)[-1]
        self.assertTrue(evaluate_cli.startswith(f"{python} scripts/osv/evaluate-results.py "))
        for required in ("--results osv-results.json", '--scanner-exit-code "$SCANNER_EXIT_CODE"',
                         '--summary "$GITHUB_STEP_SUMMARY"'):
            self.assertIn(required, evaluate_cli)
        for step in (isolate, policy_tests, scanner, evaluate):
            for line in command_lines(step):
                self.assertNotRegex(line, r"\|\|\s*(?:true\b|:\s*$)|(?:^|;\s*)exit\s+0\b")
                if step is not scanner:
                    self.assertNotRegex(line, r"^set\s+\+e\b")
        self.assertEqual("always()", condition_expression(upload.get("if")))
        self.assertEqual("osv-results", upload["with"]["name"])
        self.assertEqual("osv-results.json", upload["with"]["path"])
        self.assertEqual("3", str(upload["with"]["retention-days"]))

    def assert_independent_workflow(self, workflow):
        triggers = workflow.get("on", {})
        if "workflow_run" in triggers:
            producers = (triggers.get("workflow_run") or {}).get("workflows", []) if isinstance(triggers, dict) else []
            self.assertTrue(producers, "An unrestricted workflow_run could receive the advisory result")
            self.assertTrue({"source dependency security", "osv dependency scan (advisory)"}
                            .isdisjoint(producer.lower() for producer in producers))
        osv_ids = {"osv", "osv_scan", "osv-scan"}
        for job in workflow["jobs"].values():
            needs = job.get("needs", [])
            self.assertTrue(osv_ids.isdisjoint([needs] if isinstance(needs, str) else needs))
        reference = re.compile(r"(?i)osv-scan\.yml\b|scripts/osv/|verify_workflow_run\.py\b|\bosv-scanner-action\b|"
                               r"\bosv-results(?:\.json)?\b|\b(?:needs|steps)\.(?:osv|osv_scan|osv-scan)\b")
        for node in workflow_nodes(workflow):
            if action(node).endswith("/download-artifact"):
                self.assertNotEqual("osv-results", node.get("with", {}).get("name"))
            for value in execution_fields(node):
                self.assertNotRegex(str(value), reference)
            for line in command_lines(node):
                if not line.startswith(("echo ", "printf ")):
                    self.assertNotRegex(re.split(r"\s+#", line, maxsplit=1)[0], reference)

    def test_repository_workflow_contracts(self):
        self.assert_advisory_workflow(load_workflow((WORKFLOWS / "osv-scan.yml").read_text(encoding="utf-8")))
        for name in ("ci.yml", "deploy-staging.yml", "staging-lifecycle.yml"):
            with self.subTest(workflow=name):
                self.assert_independent_workflow(load_workflow((WORKFLOWS / name).read_text(encoding="utf-8")))

    def test_equivalent_yaml_layout_and_step_names_pass(self):
        workflow = load_workflow((WORKFLOWS / "osv-scan.yml").read_text(encoding="utf-8"))
        steps = workflow["jobs"]["scan"]["steps"]
        for index, step in enumerate(steps, start=1):
            step["name"] = f"Advisory operation {index}"
            steps[index - 1] = dict(reversed(list(step.items())))
        checkout = self.find_step(steps, lambda step: action(step) == "actions/checkout", "checkout")
        checkout["continue-on-error"] = False
        checkout["with"]["persist-credentials"] = "false"
        self.run_step(steps, "scripts/osv/evaluate-results.py")["if"] = "${{ always() }}"
        emitter = YAML(typ="safe", pure=True)
        emitter.default_flow_style = False
        emitter.default_style = '"'
        emitter.sort_base_mapping_type_on_output = False
        emitter.indent(mapping=4, sequence=6, offset=4)
        stream = StringIO()
        emitter.dump(dict(reversed(list(workflow.items()))), stream)
        self.assert_advisory_workflow(load_workflow("# Equivalent workflow formatting\n" + stream.getvalue()))

    def test_advisory_contract_rejects_changed_behavior(self):
        mapping = load_workflow((WORKFLOWS / "osv-scan.yml").read_text(encoding="utf-8"))
        sequence = {**mapping, **load_workflow("on: [pull_request, workflow_dispatch]")}
        for trigger_form, original in (("mapping", mapping), ("sequence", sequence)):
            with self.subTest(trigger_form=trigger_form):
                self.assert_advisory_workflow(original)
            for change in ("schedule", "PR filter", "scan guard", "literal exit code", "continue-on-error",
                           "scan input", "evaluation guard", "upload guard"):
                with self.subTest(trigger_form=trigger_form, change=change):
                    workflow = deepcopy(original)
                    job = workflow["jobs"]["scan"]
                    steps = job["steps"]
                    if change in {"schedule", "PR filter"} and isinstance(workflow["on"], list):
                        workflow["on"] = dict.fromkeys(workflow["on"])
                    if change == "schedule":
                        workflow["on"]["schedule"] = [{"cron": "0 0 * * *"}]
                    elif change == "PR filter":
                        workflow["on"]["pull_request"] = {"paths": ["scripts/osv/**"]}
                    elif change == "scan guard":
                        job["if"] = "github.event_name == 'workflow_dispatch'"
                    elif change == "literal exit code":
                        evaluate = self.run_step(steps, "scripts/osv/evaluate-results.py")
                        evaluate["env"]["SCANNER_EXIT_CODE"] = "steps.osv.outputs.exit_code"
                    elif change == "continue-on-error":
                        job["continue-on-error"] = True
                    elif change == "scan input":
                        scanner = next(step for step in steps if step.get("id") == "osv")
                        scanner["run"] = scanner["run"].replace("--lockfile=apps/ai-service/pylock.toml", "")
                    elif change == "evaluation guard":
                        self.run_step(steps, "scripts/osv/evaluate-results.py").pop("if")
                    else:
                        next(step for step in steps if action(step) == "actions/upload-artifact").pop("if")
                    with self.assertRaises(AssertionError):
                        self.assert_advisory_workflow(workflow)

    def test_independence_ignores_labels_and_comments_but_rejects_the_freshness_gate(self):
        workflow = load_workflow("""
# Historical references to osv-scan.yml and verify_workflow_run.py.
name: CI
on: pull_request
jobs:
  backend:
    name: OSV notes
    steps:
      - name: Historical osv-scan.yml label
        run: |
          # The old workflow used verify_workflow_run.py.
          python scripts/test_backend.py
""")
        self.assert_independent_workflow(workflow)
        workflow["jobs"]["backend"]["steps"].append({
            "name": "Check release readiness",
            "run": "python scripts/staging/verify_workflow_run.py --workflow osv-scan.yml",
        })
        with self.assertRaises(AssertionError):
            self.assert_independent_workflow(workflow)


if __name__ == "__main__":
    unittest.main()
