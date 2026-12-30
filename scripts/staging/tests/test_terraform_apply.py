from __future__ import annotations

import os
import subprocess
import sys
from unittest.mock import patch

from staging_fixtures import DOMAIN, FakeHttp, OWNER, SENTINEL
import lifecycle as lc
import terraform_apply as guard
import terraform_plan as policy
from terraform_fixtures import CORE, LOCAL, MAIL, PIN, TerraformCase, maintenance_plan, plan


class TerraformApplyTest(TerraformCase):
    def test_exact_apply_under_lock_pins_old_traffic_and_fences_release(self):
        self.run_guard()
        self.assertEqual(["plan", "show", "apply"], self.commands)
        self.assertIsNone(self.http.state["lock"])
        self.assertIsNone(self.http.state["mail_release"])
        self.assertEqual("PAUSED", self.http.schedule["state"])
        self.assertEqual([PIN], self.http.services["core"]["traffic"])
        self.assertFalse(self.http.resource_writes())
        self.assertTrue(any(url.endswith("core-unpromoted") for _, url, _ in self.http.calls))

    @patch.dict(os.environ, {"AI_ID_TOKEN": SENTINEL})
    def test_short_lease_after_drain_preserves_release_for_on_renewal(self):
        release = self.http.state["mail_release"]
        self.http.state["expires_at"] = lc.stamp(self.clock.now() + lc.timedelta(minutes=21))
        with self.assertRaisesRegex(lc.Failure, "20 minutes"):
            self.run_guard()
        self.assertNotIn("apply", self.commands)
        self.assertIsNone(self.http.state["lock"])
        self.assertEqual("PAUSED", self.http.schedule["state"])
        self.assertEqual(release, self.http.state["mail_release"])
        self.assertEqual("on", self.controller(OWNER).execute("on", renew=True))
        self.assertEqual("ENABLED", self.http.schedule["state"])

    def test_lost_edge_ack_requires_unique_operation_and_terminal_proof_under_infra_lock(self):
        self.http.maintenance = False
        self.http.defer_edge = True
        deploy = self.controller(OWNER)
        deploy.acquire("deploy")
        deploy.phase_start("deploy")
        submit = deploy.edge.submit

        def lose_reply(*args):
            submit(*args)
            raise KeyboardInterrupt

        with patch.object(deploy.edge, "submit", side_effect=lose_reply), self.assertRaises(KeyboardInterrupt):
            deploy.deploy_maintenance()
        deploy.release()
        pending = self.http.state["edge_write"]
        operation = self.http.edge_operations["edge-change-1"]
        self.assertIsNone(pending["operation"])
        for matches in ({}, {"a": operation, "b": operation}, {"a": dict(operation, targetLink="wrong")}):
            with patch.dict(self.http.edge_operations, matches, clear=True), self.assertRaises(lc.Failure):
                guard.guarded(self.controller(), "runtime.local.tfvars", recover_edge=True)
            self.assertEqual(pending, self.http.state["edge_write"])
            self.assertIsNone(self.http.state["lock"])
        with self.assertRaises(lc.Failure):
            guard.guarded(self.controller(), "runtime.local.tfvars", recover_edge=True)
        self.assertEqual("edge-change-1", self.http.state["edge_write"]["operation"])
        self.http.finish_edge("edge-change-1")
        guard.guarded(self.controller(), "runtime.local.tfvars", recover_edge=True)
        self.assertIsNone(self.http.state.get("edge_write"))
        self.assertIsNone(self.http.state["lock"])
        self.assertTrue(self.http.maintenance)
        self.assertEqual(1, len(self.http.resource_writes()))
        self.assertFalse(self.commands)

    def test_terraform_cannot_trust_visible_gates_while_an_edge_write_is_unresolved(self):
        pending = {"intent": "reopen", "operation": "edge-old",
                   "request_id": "77777777-1111-4444-8111-0123456789ab"}
        self.http.state["edge_write"] = pending
        for candidate in (plan(policy.EDGE, close=False), plan(CORE, MAIL)):
            self.plan = candidate
            with self.assertRaisesRegex(lc.Failure, "Unresolved URL map"):
                self.run_guard()
            self.assertNotIn("apply", self.commands)
            self.assertEqual(pending, self.http.state["edge_write"])
            self.assertEqual("ENABLED", self.http.schedule["state"])
            self.assertIsNone(self.http.state["lock"])

    def test_guard_can_take_over_failed_deployment_without_reopening_or_hiding_drift(self):
        self.plan = plan(policy.EDGE, close=False)
        edge = self.plan["resource_changes"][0]["change"]
        for matcher, live in zip(edge["before"]["path_matcher"], self.http.edge["pathMatchers"]):
            matcher["route_rules"][-1]["priority"] = policy.DEPLOYMENT_GATE
            live["routeRules"][-1]["priority"] = policy.DEPLOYMENT_GATE
        with self.assertRaises(lc.Failure):
            self.run_guard()
        self.plan["variables"]["auth_maintenance_enabled"]["value"] = True
        edge["after"] = plan(policy.EDGE)["resource_changes"][0]["change"]["after"]
        with patch.dict(edge["after"], header_action=[]), self.assertRaises(lc.Failure):
            self.run_guard()
        gate = edge["after"]["path_matcher"][0]["route_rules"][-1]
        with patch.dict(gate, service="unexpected"), self.assertRaises(lc.Failure):
            self.run_guard()
        self.assertFalse(self.http.lock_writes())
        self.run_guard()
        self.assertIn("apply", self.commands)
        self.assertTrue(self.http.maintenance)

    def test_close_then_reopen_requires_a_verified_pair(self):
        self.http.maintenance = False
        self.plan = maintenance_plan(True)
        self.run_guard()
        self.assertTrue(self.http.maintenance)
        self.assertEqual([{}, {s: f"offertrack-stg-{s}-ready-1" for s in lc.SERVICES}], self.revisions)
        self.assertEqual(["plan", "show", "plan", "show", "apply"], self.commands)
        self.plan = maintenance_plan(False)
        self.http.state["mail_release"] = None
        with self.assertRaises(lc.Failure):
            self.run_guard()
        self.assertTrue(self.http.maintenance)
        self.http.state["mail_release"] = self.http.release_marker()
        self.run_guard()
        self.assertFalse(self.http.maintenance)

    def test_isolated_maintenance_can_close_but_cannot_reopen_while_off(self):
        self.http = FakeHttp()
        self.http.maintenance = False
        self.plan = maintenance_plan(True)
        self.run_guard()
        self.assertTrue(self.http.maintenance)
        self.plan = maintenance_plan(False)
        with self.assertRaisesRegex(lc.Failure, "OFF"):
            self.run_guard()
        self.assertEqual(1, self.commands.count("apply"))
        self.assertEqual("NEVER", self.http.sql["settings"]["activationPolicy"])

    def test_runtime_update_leaves_name_unset_then_deployment_allows_reopening(self):
        self.plan = plan(CORE, MAIL)
        self.plan["resource_changes"].extend(e for e in maintenance_plan(True)["resource_changes"]
                                              if e["address"] == "google_cloud_run_v2_service.ai[0]")
        self.run_guard()
        self.assertEqual([{}, {"ai": "offertrack-stg-ai-ready-1"}], self.revisions)
        core = self.http.services["core"]
        self.assertEqual(PIN["revision"], guard.serving(core))
        self.assertIsNone(self.http.state["mail_release"])
        deployed = "offertrack-stg-core-deployed-2"
        full = core["name"] + "/revisions/" + deployed
        core.update(traffic=[dict(PIN, revision=deployed)], trafficStatuses=[{"percent": 100, "revision": full}],
                    latestReadyRevision=full, latestCreatedRevision=full, generation="3", observedGeneration="3")
        self.http.state["mail_release"] = self.http.release_marker()
        self.http.schedule["state"] = "ENABLED"
        self.plan = maintenance_plan(False, deployed)
        self.run_guard()
        self.assertEqual(deployed, self.revisions[-1]["core"])
        self.assertFalse(self.http.maintenance)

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

    def test_runtime_checks_take_fresh_snapshots_across_pause_and_apply(self):
        controller = self.controller()
        read = controller.service
        observations = []

        def service(name):
            if name == "core":
                observations.append((self.http.schedule["state"], self.http.services[name]["generation"]))
            return read(name)

        controller.service = service
        guard.guarded(controller, "runtime.local.tfvars")
        self.assertEqual([("ENABLED", "1"), ("PAUSED", "1"), ("PAUSED", "2")], observations)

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

    def test_approval_never_holds_lock_and_expiry_invalidates_stale_plan(self):
        def abandoned(_prompt):
            self.assertIsNone(self.http.state["lock"])
            self.clock.pause(9 * 3600)
            self.assertEqual("off", self.controller(OWNER).execute("expire"))
            return "apply"

        with patch("builtins.input", side_effect=abandoned), self.assertRaisesRegex(lc.Failure, "replan"):
            self.run_guard()
        self.assertIsNone(self.http.state["lock"])
        self.assertEqual("NEVER", self.http.sql["settings"]["activationPolicy"])
        self.assertNotIn("apply", self.commands)

    def test_cancelled_approval_never_writes_lifecycle_or_terraform(self):
        for error in (EOFError, KeyboardInterrupt, TimeoutError):
            with self.subTest(error=error), patch("builtins.input", side_effect=error), self.assertRaises(error):
                self.run_guard()
            self.assertEqual(1, self.http.generation)
            self.assertIsNone(self.http.state["lock"])
            self.assertNotIn("apply", self.commands)

    def test_verification_failure_never_unlocks_an_ambiguous_apply(self):
        controller = self.controller()

        def unexpected_rollout():
            self.apply()
            controller.phase = "ready"
            self.http.services["core"]["trafficStatuses"][0]["revision"] += "-unexpected"
        self.run_apply = unexpected_rollout
        with self.assertRaises(lc.Failure):
            guard.guarded(controller, "runtime.local.tfvars")
        self.assertIsNotNone(self.http.state["lock"])
        self.assertIsNone(self.http.state["mail_release"])
        self.assertEqual("PAUSED", self.http.schedule["state"])

    def test_template_change_requires_a_fresh_revision_even_with_new_generation(self):
        def reused_revision():
            self.apply()
            self.http.services["core"]["latestCreatedRevision"] = PIN["revision"]
        self.run_apply = reused_revision
        with self.assertRaisesRegex(lc.Failure, "fresh revision"):
            self.run_guard()
        self.assertIsNotNone(self.http.state["lock"])
        self.assertIsNone(self.http.state["mail_release"])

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
