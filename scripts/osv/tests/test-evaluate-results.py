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
    return {
        "package": {key: package[key] for key in ("ecosystem", "name")},
        "ranges": [{"type": range_type, "events": list(events)}] if events else [],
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
    def evaluate(self, document, scanner_code=1, *, unwritable_summary=False, no_version_tool=False):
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
            result = subprocess.run(
                [sys.executable, str(EVALUATOR), "--results", str(results_file),
                 "--scanner-exit-code", str(scanner_code), "--summary", str(summary_file)],
                capture_output=True, encoding="utf-8", check=False,
                env=os.environ | {"PATH": ""} if no_version_tool else None,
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
            (advisory(affected(versions=["7.0.5"])),),
            (advisory(affected({"introduced": "0"}, {"fixed": "7.1.x"})),),
            (advisory(affected({"introduced": "0"}, {"fixed": "7.1.0"}, range_type="GIT")),),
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
        self.assertIn("No applicable fix", summary)

    def test_ecosystem_ordering_and_prereleases(self):
        for ecosystem, name, installed, fixed, range_type in (
            ("npm", "pkg", "2.0.0-rc.2", "2.0.0-rc.10", "SEMVER"),
            ("npm", "pkg", "2.0.0-rc.10", "2.0.0", "SEMVER"),
            ("PyPI", "Mixed.Name", "1!2.0rc2", "1!2.0rc10", "ECOSYSTEM"),
            ("PyPI", "pkg", "1.0.post2", "1.0.post10", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.0-rc2", "2.0-final", "ECOSYSTEM"),
            ("Maven", "org.example:package", "2.9", "2.10", "ECOSYSTEM"),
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
        result, summary = self.evaluate(report(advisory(FIXED)), no_version_tool=True)
        self.assertEqual(2, result.returncode)
        self.assertIn("Ecosystem version ordering failed", result.stderr)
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
        self.assertRegex(scan, re.compile(r"name: Validate and summarize dependency results\s+if: always\(\).*?python scripts/osv/evaluate-results.py", re.S))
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
