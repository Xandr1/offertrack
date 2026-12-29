from __future__ import annotations

import copy
import os
import subprocess
import sys
from unittest.mock import patch

from staging_fixtures import Clock, FakeHttp, OWNER, SENTINEL
import lifecycle as lc
import terraform_apply as guard
from terraform_fixtures import LOCAL, PIN, TerraformCase


class TerraformRecoveryTest(TerraformCase):
    def interrupted_on(self, lost_ack=False):
        self.http, self.clock = FakeHttp(), Clock()
        request = self.http.request

        def fail_core(method, url, **kwargs):
            self.http.run_patch_failed = method == "PATCH" and "/services/offertrack-stg-core?" in url
            result = request(method, url, **kwargs)
            if lost_ack and self.http.run_patch_failed:
                core = self.http.services["core"]
                core.update(reconciling=True, uid=self.http.mail_job["uid"])
                self.http.operations[result["name"]]["metadata"] = {k: core[k] for k in ("name", "uid", "generation")}
                return {}
            return result

        error = "Invalid Cloud Run operation acknowledgement" if lost_ack else "Cloud Run update failed"
        with patch.object(self.http, "request", side_effect=fail_core), self.assertRaisesRegex(
                lc.Failure, error + " service=core"):
            self.controller(OWNER).execute("on", hours=1)
        self.assertEqual("ALWAYS", self.http.sql["settings"]["activationPolicy"])
        self.assertEqual("AUTOMATIC", self.http.services["ai"]["scaling"]["scalingMode"])
        self.assertEqual("MANUAL", self.http.services["web"]["scaling"]["scalingMode"])
        self.assertEqual({"core"}, set(self.http.state["run_writes"]))

    def rollback(self):
        guard.guarded(self.controller(), "runtime.local.tfvars", reserve="offertrack-stg-core-prior")
        core = self.http.services["core"]
        core.update(traffic=[dict(PIN, revision="offertrack-stg-core-prior")],
                    trafficStatuses=[{"revision": "offertrack-stg-core-prior", "percent": 100}],
                    generation="3", observedGeneration="3", reconciling=False)
        return core

    def recovery_command(self, generation, *args):
        # A separate CLI invocation must reuse the recorded owner.
        with patch.object(guard, "Lifecycle", side_effect=lambda *a: self.controller(a[3])), \
                patch.object(guard.shutil, "which", return_value="gcloud"), \
                patch("terraform_apply.subprocess.run", return_value=subprocess.CompletedProcess(
                    ["gcloud"], 0, SENTINEL, "")), \
                patch.object(sys, "argv", ["guard", "--recover", LOCAL["id"], generation, *args]):
            self.assertEqual(0, guard.main(), self.output.getvalue())

    @patch.dict(os.environ, {"AI_ID_TOKEN": SENTINEL})
    @patch("builtins.input", return_value=LOCAL["id"])
    def test_recovered_partial_on_can_stop_and_start_again(self, _confirm):
        for action in ("off", "expire"):
            with self.subTest(action=action):
                self.interrupted_on()
                core = self.rollback()
                self.recovery_command(str(self.http.generation))
                self.assertIsNone(self.http.state["lock"])
                self.assertFalse(self.http.state["run_writes"])
                if action == "expire":
                    self.clock.pause(3600)
                self.assertEqual("off", self.controller(OWNER).execute(action))
                self.assertFalse(self.http.state["run_writes"])
                self.assertEqual("NEVER", self.http.sql["settings"]["activationPolicy"])
                self.assertEqual("on", self.controller(OWNER).execute("on"))
                self.assertEqual("offertrack-stg-core-prior", guard.serving(core))
                self.assertEqual("PAUSED", self.http.schedule["state"])

    def test_lost_patch_ack_requires_exact_terminal_evidence_then_allows_shutdown(self):
        self.interrupted_on(lost_ack=True)
        name = next(reversed(self.http.operations))
        result = self.http.operations[name]
        with self.assertRaisesRegex(lc.Failure, "core is still reconciling"):
            self.controller(OWNER).execute("off")
        target = result["metadata"]
        for fault in ({"done": False}, {"metadata": {}}, {"metadata": dict(target, uid="other")},
                      {"response": target, "metadata": dict(target, generation="1")}):
            with self.subTest(fault=fault), patch.dict(result, fault), patch("builtins.input", return_value=name), \
                    self.assertRaises(lc.Failure):
                result.pop("error")
                self.rollback()
            self.assertIsNone(self.http.state["lock"])
            self.assertIsNone(self.http.state["run_writes"]["core"]["operation"])
        with patch("builtins.input", return_value=name):
            self.rollback()
        self.assertEqual(name, self.http.state["run_writes"]["core"]["operation"])
        with patch("builtins.input", return_value=LOCAL["id"]):
            self.recovery_command(str(self.http.generation))
        self.assertFalse(self.http.state["run_writes"])
        self.assertEqual("off", self.controller(OWNER).execute("off"))
        self.assertEqual("NEVER", self.http.sql["settings"]["activationPolicy"])

    def test_ambiguous_reservation_keeps_lock_independent_of_phase(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                self.interrupted_on()
                controller = self.controller()
                write = controller.store.write

                def interrupt(snapshot, generation):
                    if (snapshot["lock"] or {}).get("recovery"):
                        if committed:
                            write(snapshot, generation)
                        controller.phase = "ready"
                        raise KeyboardInterrupt
                    return write(snapshot, generation)

                with patch.object(controller.store, "write", interrupt), self.assertRaises(KeyboardInterrupt):
                    guard.guarded(controller, "runtime.local.tfvars", reserve="offertrack-stg-core-prior")
                lock = self.http.state["lock"]
                self.assertEqual(LOCAL["id"], lock["id"])
                self.assertEqual(committed, "recovery" in lock)

    def test_reservation_requires_original_state_and_known_terminal_operation(self):
        for fault in ("missing", "pending", "wrong operation", "template", "no prior"):
            with self.subTest(fault=fault):
                self.interrupted_on()
                write = self.http.state["run_writes"]["core"]
                operation = self.http.operations[write["operation"]]
                if fault == "missing":
                    write["operation"] = None
                elif fault == "pending":
                    operation.pop("error")
                    operation["done"] = False
                elif fault == "wrong operation":
                    operation["name"] += "-other"
                elif fault == "template":
                    self.http.services["core"]["template"]["timeout"] = "120s"
                with self.assertRaises(lc.Failure):
                    guard.guarded(self.controller(), "runtime.local.tfvars",
                                  reserve=True if fault == "no prior" else "offertrack-stg-core-prior")
                self.assertIsNone(self.http.state["lock"])
                self.assertEqual(write, self.http.state["run_writes"]["core"])

    @patch("builtins.input", return_value=LOCAL["id"])
    def test_recovery_checks_exact_approved_delta_and_preserves_unrelated_writes(self, _confirm):
        self.interrupted_on()
        other = dict(self.http.state["run_writes"]["core"], operation=None)
        self.http.state["run_writes"]["ai"] = other
        core = self.rollback()
        write = self.http.state["run_writes"]["core"]
        operation = self.http.operations[write["operation"]]
        generation = str(self.http.generation)
        with patch.dict(operation, {"done": False}), self.assertRaises(lc.Failure):
            guard.recover(self.controller(), LOCAL["id"], generation)
        for drift in ({"traffic": [PIN], "trafficStatuses": [PIN]}, {"generation": "2", "observedGeneration": "2"},
                      {"template": dict(core["template"], timeout="120s")}, {"scaling": {"maxInstanceCount": 1}},
                      {"scaling": dict(core["scaling"], scalingMode="MANUAL", manualInstanceCount=0)},
                      {"ingress": "INGRESS_TRAFFIC_ALL"}, {"defaultUriDisabled": False}, {"invokerIamDisabled": False},
                      {"terminalCondition": {"state": "CONDITION_FAILED"}},
                      {"trafficStatuses": [dict(core["trafficStatuses"][0], tag="candidate")]}):
            with self.subTest(field=next(iter(drift))), patch.dict(core, drift), self.assertRaises(lc.Failure):
                guard.recover(self.controller(), LOCAL["id"], generation)
        self.assertEqual(LOCAL["id"], self.http.state["lock"]["id"])
        self.assertEqual(write, self.http.state["run_writes"]["core"])
        guard.recover(self.controller(), LOCAL["id"], generation)
        self.assertEqual({"ai": other}, self.http.state["run_writes"])

    def stuck_apply(self):
        core = self.http.services["core"]
        def partial():
            self.apply()
            core["reconciling"] = True
            raise lc.Failure("Apply failed")
        self.run_apply = partial
        with self.assertRaisesRegex(lc.Failure, "Apply failed"):
            self.run_guard()
        name = lc.PARENT + "/operations/terraform-core"
        self.http.operations[name] = {"name": name, "done": True, "error": {"code": 9},
                                      "metadata": {k: core[k] for k in ("name", "uid", "generation")}}
        return core, name, str(self.http.generation)

    def test_stuck_apply_recovers_under_original_lock_without_an_unlock_gap(self):
        core, operation, generation = self.stuck_apply()
        with patch("builtins.input", return_value=LOCAL["id"]), self.assertRaisesRegex(lc.Failure, "outstanding"):
            guard.recover(self.controller(), LOCAL["id"], generation)
        with self.assertRaisesRegex(lc.Failure, "Terraform owns"):
            guard.guarded(self.controller(), "runtime.local.tfvars", reserve="offertrack-stg-core-prior")
        for action in ("off", "expire"):
            with self.assertRaisesRegex(lc.Failure, "Terraform owns"):
                self.controller(OWNER).execute(action)
        self.assertEqual("ALWAYS", self.http.sql["settings"]["activationPolicy"])
        prior = "offertrack-stg-core-prior"
        with patch("builtins.input", side_effect=[LOCAL["id"], operation]):
            self.recovery_command(generation, "--reserve-recovery", prior)
        self.assertTrue(all(lock and lock["id"] == LOCAL["id"] for lock in self.http.lock_writes()))
        self.assertIsNone(self.http.state["mail_release"])
        self.assertEqual("PAUSED", self.http.schedule["state"])
        with patch("builtins.input", return_value=LOCAL["id"]):
            with self.assertRaises(lc.Failure):
                guard.recover(self.controller(), LOCAL["id"], generation)
            generation = str(self.http.generation)
            with self.assertRaises(lc.Failure):
                guard.recover(self.controller(), LOCAL["id"], generation)
            core.update(reconciling=False, generation="3", observedGeneration="3")
            with self.assertRaises(lc.Failure):
                guard.recover(self.controller(), LOCAL["id"], generation)
            core.update(traffic=[dict(PIN, revision=prior)], trafficStatuses=[{"revision": prior, "percent": 100}])
            guard.recover(self.controller(), LOCAL["id"], generation)
        self.clock.pause(9 * 3600)
        self.assertEqual("off", self.controller(OWNER).execute("expire"))
        self.assertEqual("NEVER", self.http.sql["settings"]["activationPolicy"])

    def test_unverified_terraform_operation_cannot_authorize_routing(self):
        _, operation, generation = self.stuck_apply()
        result = self.http.operations[operation]
        for change in ({"done": False}, {"name": "other"}, {"metadata": {}},
                       {"metadata": dict(result["metadata"], name=self.http.services["web"]["name"])},
                       {"metadata": dict(result["metadata"], generation="1")}):
            with self.subTest(change=change), patch.dict(result, change), \
                    patch("builtins.input", side_effect=[LOCAL["id"], operation]), self.assertRaises(lc.Failure):
                guard.recover(self.controller(), LOCAL["id"], generation, "offertrack-stg-core-prior")
            self.assertEqual(generation, str(self.http.generation))
            self.assertEqual(dict(LOCAL, operation="terraform"), self.http.state["lock"])

    def test_change_during_recovery_drain_preserves_retained_apply_lock(self):
        core, operation, generation = self.stuck_apply()
        controller = self.controller()
        def drift(seconds):
            self.clock.pause(seconds)
            core.update(generation="3", observedGeneration="3")
        controller.pause = drift
        with patch("builtins.input", side_effect=[LOCAL["id"], operation]), self.assertRaisesRegex(lc.Failure, "drain"):
            guard.recover(controller, LOCAL["id"], generation, "offertrack-stg-core-prior")
        self.assertEqual(dict(LOCAL, operation="terraform"), self.http.state["lock"])
        self.assertIsNone(self.http.state["mail_release"])

    @patch("builtins.input", return_value=LOCAL["id"])
    def test_correct_unused_reservation_without_a_lifecycle_write(self, _confirm):
        prior = "offertrack-stg-core-prior"
        guard.guarded(self.controller(), "runtime.local.tfvars", reserve="offertrack-stg-core-wrong")
        guard.recover(self.controller(), LOCAL["id"], str(self.http.generation), prior)
        core = self.http.services["core"]
        core.update(generation="2", observedGeneration="2", traffic=[dict(PIN, revision=prior)],
                    trafficStatuses=[{"revision": prior, "percent": 100}])
        generation = str(self.http.generation)
        with self.assertRaises(lc.Failure):
            guard.recover(self.controller(), LOCAL["id"], generation, "offertrack-stg-core-other")
        with patch.dict(core["template"], timeout="10s"), self.assertRaises(lc.Failure):
            guard.recover(self.controller(), LOCAL["id"], generation)
        guard.recover(self.controller(), LOCAL["id"], generation)
        self.assertIsNone(self.http.state["lock"])

    @patch("builtins.input", return_value=LOCAL["id"])
    def test_cancel_untouched_reservation_keeps_write_and_allows_correction(self, _confirm):
        self.interrupted_on()
        original = copy.deepcopy(self.http.state["run_writes"])
        guard.guarded(self.controller(), "runtime.local.tfvars", reserve="offertrack-stg-core-wrong")
        generation = str(self.http.generation)
        core = self.http.services["core"]
        with patch.dict(core["template"], timeout="10s"), self.assertRaises(lc.Failure):
            guard.recover(self.controller(), LOCAL["id"], generation)
        with patch.dict(core, terminalCondition={"state": "CONDITION_FAILED"}):
            guard.recover(self.controller(), LOCAL["id"], generation)
        self.assertIsNone(self.http.state["lock"])
        self.assertEqual(original, self.http.state["run_writes"])
        self.assertIsNone(self.http.state["mail_release"])
        self.rollback()
        guard.recover(self.controller(), LOCAL["id"], str(self.http.generation))
        self.assertFalse(self.http.state["run_writes"])
