from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_lifecycle import Clock, DOMAIN, FakeHttp, OWNER, SENTINEL, lc
from test_staging_contracts import read, resource_block
import terraform_apply as guard

CORE = "google_cloud_run_v2_service.core[0]"
MAIL = "google_cloud_run_v2_job.auth_mail[0]"
IAM = "google_project_iam_custom_role.lifecycle_operation"
LOCAL = {"identity": lc.INFRA, "id": "a" * 32}
PIN = {"type": guard.REVISION, "percent": 100, "revision": "offertrack-stg-core-ready-1"}
IMAGE = f"{lc.REGION}-docker.pkg.dev/{lc.PROJECT}/offertrack/core-api@sha256:" + "a" * 64


def change(address, before, **changes):
    return {"address": address, "mode": "managed", "type": address.split(".")[0],
            "change": {"actions": ["update"], "before": before, "after": dict(copy.deepcopy(before), **changes),
                       "after_unknown": {}}}


def plan(*addresses, close=True):
    variables = {"project_id": lc.PROJECT, "project_number": lc.NUMBER, "region": lc.REGION,
                 "staging_base_domain": DOMAIN, "enable_cloud_run_runtime": True, "auth_maintenance_enabled": close}
    resources = []
    for address in addresses:
        if address == IAM:
            entry = change(address, {"project": lc.PROJECT}, permissions=["run.operations.get"])
        elif address == guard.EDGE:
            gate = {"priority": 1000, "match_rules": [{"prefix_match": "/"}], "route_action": [{
                    "fault_injection_policy": [{"abort": [{"http_status": 503, "percentage": 100}]}]}]}
            def matchers(enabled):
                return [{"name": name, "route_rules": [{"priority": 20}] + ([gate] if enabled else [])}
                        for name in ("web", "core")]
            entry = change(address, {"project": lc.PROJECT, "name": "offertrack-stg-browser",
                                     "path_matcher": matchers(not close)}, path_matcher=matchers(close))
            entry["change"]["after_unknown"] = {"fingerprint": True}
        else:
            template = [{"containers": [{"image": IMAGE, "env": [{"name": "SMTP_HOST", "value": SENTINEL}]}]}]
            before = {"project": lc.PROJECT, "location": lc.REGION, "name": guard.RUNTIME[address], "generation": "1",
                      "uid": "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"}
            if address == CORE:
                before.update(traffic=[PIN.copy()], scaling=[{"scaling_mode": "AUTOMATIC"}], template=template)
            else:
                before.update(template=[{"template": template}])
            entry = change(address, before)
            template[0]["containers"][0]["env"][0]["value"] = "previous"
            entry["change"]["after_unknown"] = {"generation": True, "conditions": True, "template": [{}]}
        resources.append(entry)
    return {"format_version": "1.2", "applyable": True, "errored": False, "complete": True,
            "variables": {k: {"value": v} for k, v in variables.items()}, "resource_changes": resources}


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.http, self.clock = FakeHttp(True), Clock()
        self.http.services["core"].update(traffic=[PIN.copy()], uid=self.http.mail_job["uid"])
        self.http.state["mail_release"] = self.http.release_marker()
        self.http.schedule["state"] = "ENABLED"
        self.plan = plan(CORE, MAIL)
        self.commands = []
        self.output = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(self.output))
        self.stack.enter_context(contextlib.redirect_stderr(self.output))
        self.stack.enter_context(patch("builtins.input", return_value="apply"))
        self.stack.enter_context(patch.dict(os.environ, {"TF_LOG": "TRACE", "TF_CLI_ARGS_apply": "-lock=false"}))
        self.stack.enter_context(patch("terraform_apply.subprocess.run", side_effect=self.cli))
        self.run_apply = self.apply

    def tearDown(self):
        self.assertNotIn(SENTINEL, self.output.getvalue())
        if hasattr(self, "path"):
            self.assertFalse(self.path.exists())

    def controller(self, owner=LOCAL):
        return lc.Lifecycle(self.http, SENTINEL, DOMAIN, owner, now=self.clock.now,
                            monotonic=self.clock.monotonic, pause=self.clock.pause)

    def cli(self, args, **kwargs):
        self.assertEqual(["terraform", "-chdir=" + str(guard.ROOT)], args[:2])
        env = kwargs["env"]
        self.assertTrue(kwargs["capture_output"])
        self.assertFalse(any(k.startswith(("TF_LOG", "TF_CLI_ARGS")) for k in env))
        self.assertEqual(env.get("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT"), env.get("GOOGLE_BACKEND_IMPERSONATE_SERVICE_ACCOUNT"))
        if self.http.state["lock"]:
            self.assertEqual(lc.INFRA, env["GOOGLE_IMPERSONATE_SERVICE_ACCOUNT"])
            self.assertEqual(dict(LOCAL, operation="terraform"), self.http.state["lock"])
        else:
            self.assertNotIn("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", env)
        command = args[2]
        self.commands.append(command)
        if command == "plan":
            self.path = Path(next(a[5:] for a in args if a.startswith("-out=")))
            self.path.write_bytes(SENTINEL.encode())
        else:
            self.assertEqual(str(self.path), args[-1])
            self.assertEqual(SENTINEL.encode(), self.path.read_bytes())
            if command == "show":
                self.assertEqual("-json", args[3])
            else:
                self.assertEqual("apply", command)
                self.run_apply()
        return subprocess.CompletedProcess(args, 0, json.dumps(self.plan).encode(), SENTINEL.encode())

    def apply(self):
        for entry in self.plan["resource_changes"]:
            address = entry["address"]
            if address == guard.EDGE:
                self.http.maintenance = not self.http.maintenance
            if address in guard.RUNTIME:
                self.assertIsNone(self.http.state["mail_release"])
                self.assertEqual("PAUSED", self.http.schedule["state"])
                self.assertGreaterEqual(self.clock.seconds, 120)
                value = self.http.services["core"] if address == CORE else self.http.mail_job
                value.update(generation="2", observedGeneration="2")
                if address == CORE:
                    value["latestCreatedRevision"] = value["name"] + "/revisions/offertrack-stg-core-unpromoted"

    def run_guard(self):
        guard.guarded(self.controller(), "runtime.local.tfvars")

    def test_exact_plan_under_lock_pins_old_traffic_and_fences_release(self):
        self.run_guard()
        self.assertEqual(["plan", "show", "apply"], self.commands)
        self.assertIsNone(self.http.state["lock"])
        self.assertIsNone(self.http.state["mail_release"])
        self.assertEqual("PAUSED", self.http.schedule["state"])
        self.assertEqual([PIN], self.http.services["core"]["traffic"])
        self.assertFalse(self.http.resource_writes())
        self.assertTrue(any(url.endswith("core-unpromoted") for _, url, _ in self.http.calls))

    def test_iam_only_and_restricted_bootstrap_work_while_off(self):
        self.http = FakeHttp()
        self.plan = plan(IAM)
        self.run_guard()
        self.assertEqual(["plan", "show", "apply"], self.commands)
        self.assertTrue(all("storage.googleapis.com" in url for _, url, _ in self.http.calls))
        self.plan["complete"] = False
        guard.run_plan(None, DOMAIN, "runtime.local.tfvars", bootstrap=True)
        self.assertEqual(2, self.commands.count("apply"))
        self.plan = plan(CORE)
        with self.assertRaises(lc.Failure):
            guard.run_plan(None, DOMAIN, "runtime.local.tfvars", bootstrap=True)
        self.assertEqual(2, self.commands.count("apply"))

    def test_close_then_reopen_requires_a_verified_pair(self):
        self.http.maintenance = False
        self.plan = plan(guard.EDGE)
        self.run_guard()
        self.assertTrue(self.http.maintenance)
        self.plan = plan(guard.EDGE, close=False)
        self.http.state["mail_release"] = None
        with self.assertRaises(lc.Failure):
            self.run_guard()
        self.assertTrue(self.http.maintenance)
        self.http.state["mail_release"] = self.http.release_marker()
        self.run_guard()
        self.assertFalse(self.http.maintenance)

    def test_mixed_unknown_replaced_or_unpinned_plans_are_refused(self):
        for scenario in ("mixed", "unknown", "replace", "image", "latest", "traffic", "edge", "other", "incomplete"):
            with self.subTest(scenario=scenario):
                self.plan = plan(CORE, IAM) if scenario == "mixed" else plan(CORE)
                entry = self.plan["resource_changes"][0]
                change = entry["change"]
                if scenario == "unknown":
                    change["after_unknown"]["template"] = [{"containers": [{"env": True}]}]
                elif scenario == "replace":
                    change["actions"] = ["create", "delete"]
                elif scenario == "image":
                    change["after"]["template"][0]["containers"][0]["image"] = IMAGE[:-1] + "b"
                elif scenario == "latest":
                    for stage in ("before", "after"):
                        change[stage]["traffic"][0].update(type="TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST")
                elif scenario == "traffic":
                    change["after"]["traffic"][0]["revision"] += "-new"
                elif scenario == "edge":
                    self.plan = plan(guard.EDGE)
                    self.plan["resource_changes"][0]["change"]["after"]["default_service"] = "other"
                elif scenario == "other":
                    entry["address"] = "google_sql_database_instance.staging"
                elif scenario == "incomplete":
                    self.plan["complete"] = False
                with self.assertRaises(lc.Failure):
                    self.run_guard()
                self.assertNotIn("apply", self.commands)
                self.assertIsNone(self.http.state["lock"])
                self.assertIsNotNone(self.http.state["mail_release"])

    def test_refuses_stale_plan_unsafe_runtime_and_late_drift(self):
        for fault in ("off", "stopped", "pending", "starting", "maintenance", "migration", "stale", "tamper",
                      "readiness", "lock changed", "undrained", "declined"):
            with self.subTest(fault=fault):
                http = self.http
                controller = self.controller()
                def drift(seconds):
                    self.clock.pause(seconds)
                    if fault == "stopped":
                        http.sql["settings"]["activationPolicy"] = "NEVER"
                    elif fault == "pending":
                        http.pending_operations = 1
                    elif fault == "starting":
                        http.sql["state"] = "MAINTENANCE"
                    elif fault == "maintenance":
                        http.maintenance = False
                    elif fault == "migration":
                        http.migration_job["reconciling"] = True
                    elif fault == "stale":
                        http.services["core"].update(generation="2", observedGeneration="2")
                    elif fault == "tamper":
                        self.path.write_bytes(b"other")
                    elif fault == "readiness":
                        http.failure = ("GET", "readiness")
                    elif fault == "lock changed":
                        http.generation += 1
                        http.state["lock"] = dict(OWNER, operation="deploy")
                controller.pause = drift
                if fault == "off":
                    http.sql["settings"]["activationPolicy"] = "NEVER"
                if fault == "undrained":
                    http.mail_job["executionCount"] = 1
                with patch("builtins.input", return_value="no" if fault == "declined" else "apply"), \
                        self.assertRaises(lc.Failure):
                    guard.guarded(controller, "runtime.local.tfvars")
                self.assertNotIn("apply", self.commands)
                if fault == "lock changed":
                    self.assertEqual("deploy", http.state["lock"]["operation"])
                else:
                    self.assertIsNone(http.state["lock"])
                if fault in ("declined", "off"):
                    self.assertEqual("ENABLED", http.schedule["state"])
                self.http = FakeHttp(True)
                self.http.services["core"].update(traffic=[PIN.copy()], uid=self.http.mail_job["uid"])
                self.http.state["mail_release"] = self.http.release_marker()
                self.http.schedule["state"] = "ENABLED"

    def test_lock_excludes_both_directions_even_after_expiry(self):
        controller = self.controller()
        controller.acquire("terraform")
        self.clock.pause(9 * 3600)
        for operation in ("expire", "on", "off", "deploy"):
            with self.subTest(operation=operation), self.assertRaisesRegex(lc.Failure, "Terraform owns"):
                self.controller(OWNER).acquire(operation)
        with self.assertRaises(lc.Failure):
            self.run_guard()
        controller.release()
        self.controller(OWNER).acquire("deploy")
        with self.assertRaisesRegex(lc.Failure, "GitHub owns"):
            self.run_guard()
        self.assertFalse(self.commands)

    def test_reserved_rollback_requires_exact_owner_and_quiescence(self):
        self.http.services["core"]["reconciling"] = True
        guard.guarded(self.controller(), "runtime.local.tfvars", reserve=True)
        self.assertFalse(self.commands)
        self.assertIsNone(self.http.state["mail_release"])
        self.assertEqual("PAUSED", self.http.schedule["state"])
        generation = str(self.http.generation)
        with patch("builtins.input", return_value=LOCAL["id"]):
            with self.assertRaises(lc.Failure):
                guard.recover(self.controller(), LOCAL["id"], generation)
            self.http.services["core"]["reconciling"] = False
            guard.recover(self.controller(), LOCAL["id"], generation)
        self.assertIsNone(self.http.state["lock"])

    def test_verification_failure_never_unlocks_an_ambiguous_apply(self):
        def unexpected_rollout():
            self.apply()
            self.http.services["core"]["trafficStatuses"][0]["revision"] += "-unexpected"
        self.run_apply = unexpected_rollout
        with self.assertRaises(lc.Failure):
            self.run_guard()
        self.assertIsNotNone(self.http.state["lock"])
        self.assertIsNone(self.http.state["mail_release"])
        self.assertEqual("PAUSED", self.http.schedule["state"])

    def test_catch_all_route_before_maintenance_prevents_an_apply(self):
        request = self.http.request

        def changed(method, url, **kwargs):
            response = request(method, url, **kwargs)
            if "/urlMaps/" in url:
                response["pathMatchers"][0]["routeRules"].append(
                    {"priority": 30, "matchRules": [{"prefixMatch": "/"}]})
            return response
        self.http.request = changed
        with self.assertRaisesRegex(lc.Failure, "maintenance bypass"):
            self.run_guard()
        self.assertNotIn("apply", self.commands)

    def test_interruption_and_partial_apply_retain_fence_until_exact_recovery(self):
        for error in (KeyboardInterrupt, RuntimeError, lc.Failure):
            def partial():
                self.apply()
                raise error()
            self.run_apply = partial
            with self.subTest(error=error), self.assertRaises(error):
                self.run_guard()
            self.assertEqual("PAUSED", self.http.schedule["state"])
            self.assertIsNone(self.http.state["mail_release"])
            self.assertIsNotNone(self.http.state["lock"])
            generation = str(self.http.generation)
            with patch("builtins.input", return_value=LOCAL["id"]):
                for owner, version in (("b" * 32, generation), (LOCAL["id"], "0")):
                    with self.assertRaises(lc.Failure):
                        guard.recover(self.controller(), owner, version)
                guard.recover(self.controller(), LOCAL["id"], generation)
            self.assertIsNone(self.http.state["lock"])
            self.http = FakeHttp(True)
            self.http.services["core"].update(traffic=[PIN.copy()], uid=self.http.mail_job["uid"])

    def test_failed_cli_redacts_diagnostics_and_retains_lock(self):
        with patch.object(guard, "Lifecycle", return_value=self.controller()), \
                patch.object(guard.shutil, "which", return_value="gcloud"), \
                patch.dict(os.environ, {"STAGING_BASE_DOMAIN": DOMAIN}), patch.object(sys, "argv", ["guard"]):
            def fail(args, **kwargs):
                if args[0] == "gcloud":
                    self.assertIn("--impersonate-service-account=" + lc.INFRA, args)
                    return subprocess.CompletedProcess(args, 0, SENTINEL, "")
                if args[2] == "apply":
                    return subprocess.CompletedProcess(args, 1, SENTINEL.encode(), SENTINEL.encode())
                return self.cli(args, **kwargs)
            with patch("terraform_apply.subprocess.run", side_effect=fail):
                self.assertEqual(1, guard.main())
        self.assertIn("lock retained", self.output.getvalue())
        self.assertNotIn("runtime.local.tfvars", self.output.getvalue())

    def test_iam_scopes(self):
        tf = read("infra/terraform/staging/lifecycle.tf")
        operation = resource_block(tf, "google_project_iam_custom_role", "lifecycle_operation")
        self.assertIn('permissions = ["run.operations.get"]', operation)
        self.assertIn('staging["lifecycle"]', resource_block(tf, "google_project_iam_member", "lifecycle_operation"))
