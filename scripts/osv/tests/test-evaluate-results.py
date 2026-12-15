from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
EVALUATOR = REPOSITORY_ROOT / "scripts" / "osv" / "evaluate-results.py"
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
            ("Maven", "org.example:package", "2.0-SNAPSHOT", "2.0.RELEASE", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-ga", "2.0-sp1", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-b9", "2.0-m1", "ECOSYSTEM"),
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

    def test_unsupported_maven_form_is_indeterminate(self):
        package = {"ecosystem": "Maven", "name": "org.example:package", "version": "2.0-rc-1"}
        entry = affected({"introduced": "0"}, {"fixed": "2.0"}, package=package, range_type="ECOSYSTEM")
        result, summary = self.evaluate(report(advisory(entry), package=package))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Indeterminate", summary)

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


class OsvWorkflowContractTest(unittest.TestCase):
    def test_advisory_scan_runs_on_every_pr_and_preserves_a_real_failure(self):
        workflows = REPOSITORY_ROOT / ".github" / "workflows"
        scan = (workflows / "osv-scan.yml").read_text(encoding="utf-8")
        self.assertEqual("  pull_request:\n  workflow_dispatch:", scan.split("\non:\n")[1].split("\n\n")[0])
        self.assertIn("name: OSV dependency scan (advisory)", scan)
        self.assertIn("permissions:\n  contents: read", scan)
        self.assertIn("persist-credentials: false", scan)
        for forbidden in ("pull_request_target", "continue-on-error", "|| true", "secrets.", "id-token:", "google-github-actions"):
            self.assertNotIn(forbidden, scan)
        self.assertIn("ghcr.io/google/osv-scanner-action:v2.3.8", scan)
        for candidate in (".osv-pnpm-lockfiles/environment/pnpm-lock.yaml", ".osv-pnpm-lockfiles/project/pnpm-lock.yaml",
                          "osv-scanner:osv-maven-dependencies.json", "apps/ai-service/pylock.toml",
                          "apps/ai-service/pylock.test.toml"):
            self.assertIn(candidate, scan)
        self.assertIn("scanner_exit_code=$?", scan)
        self.assertRegex(scan, re.compile(r'name: Validate and summarize dependency results\s+if: always\(\).*?bin/python" scripts/osv/evaluate-results.py', re.S))
        self.assertIn('--only-binary=:all: --require-hashes -r scripts/osv/requirements.txt', scan)
        self.assertIn('"$RUNNER_TEMP/osv-evaluator/bin/python" scripts/osv/tests/test-evaluate-results.py', scan)
        self.assertLess(scan.index("Install isolated OSV policy dependencies"), scan.index("Verify OSV policy"))
        self.assertIn('--scanner-exit-code "$SCANNER_EXIT_CODE"', scan)
        self.assertIn("name: Upload OSV results\n        if: always()", scan)
        self.assertIn("retention-days: 3", scan)
        for workflow in ("ci.yml", "deploy-staging.yml", "staging-lifecycle.yml"):
            with self.subTest(workflow=workflow):
                text = (workflows / workflow).read_text(encoding="utf-8").lower()
                for forbidden in ("osv", "verify_workflow_run", "workflow_run:"):
                    self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
