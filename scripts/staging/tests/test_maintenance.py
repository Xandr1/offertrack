from __future__ import annotations

import copy
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from staging_fixtures import Clock, FakeHttp, LifecycleCase, SENTINEL, state
import cloud
import lifecycle as lc
from lifecycle_state import validate_state
from maintenance import DEPLOYMENT_GATE


class MaintenanceTest(LifecycleCase):
    def prepare_deploy(self, http):
        result, _, error = self.run_controller("deploy-acquire", self.controller(http))
        self.assertEqual(0, result, error)
        controller = self.controller(http)
        controller.resume("deploy")
        return controller

    def test_deploy_closes_only_for_rollout_and_reopens_only_after_verified_mail(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                http = FakeHttp(True)
                http.maintenance = manual
                before = copy.deepcopy(http.edge)
                deployment = self.prepare_deploy(http)
                self.assertEqual(before, http.edge)
                deployment.deploy_maintenance()
                self.assertTrue(http.maintenance)
                deployment.deploy_check()
                self.assertTrue(http.maintenance)
                result = deployment.deploy_complete(http.release_expected())
                self.assertEqual(manual, http.maintenance)
                self.assertIn("manual" if manual else "verified normal", result)
                self.assertEqual(before, dict(http.edge, fingerprint=before["fingerprint"]))
                self.assertNotIn("edge_write", http.state)
                self.assertEqual("ENABLED", http.schedule["state"])
                self.assertEqual(http.release_marker(), http.state["mail_release"])
                if manual:
                    self.assertFalse(http.resource_writes())
                else:
                    first, last = http.resource_writes()
                    self.assertEqual(["1", "2"], [item[2]["fingerprint"] for item in (first, last)])
                    resume = http.calls.index(("POST", lc.SCHEDULE_URL + ":resume", None))
                    self.assertLess(resume, http.calls.index(last))
                    self.assertIn(("GET", lc.SCHEDULE_URL, None), http.calls[resume + 1:http.calls.index(last)])
                deployment.release()

    def test_redeploy_recovers_interrupted_closure_but_cleanup_never_reopens(self):
        for failure in ("prepare", "interrupted poll", "migration", "resume"):
            with self.subTest(failure=failure):
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                if failure == "interrupted poll":
                    original = http.request

                    def interrupt(method, url, **kwargs):
                        response = original(method, url, **kwargs)
                        if "/operations/edge-change-" in url:
                            raise KeyboardInterrupt
                        return response

                    with patch.object(http, "request", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                        deployment.deploy_maintenance()
                    # A killed attempt did not run cleanup. Only a terminal owner is reclaimable.
                    http.state["lock"]["attempt"] = "2"
                else:
                    if failure != "prepare":
                        deployment.deploy_maintenance()
                        deployment.deploy_check()
                    if failure == "resume":
                        http.failure = ("POST", ":resume", 403)
                        with self.assertRaises(lc.Failure):
                            deployment.deploy_complete(http.release_expected())
                        http.failure = None
                    self.assertEqual(0, self.run_controller("deploy-release", self.controller(http))[0])
                    self.assertIsNone(http.state["lock"])
                self.assertEqual(failure != "prepare", http.maintenance)
                retry = self.prepare_deploy(http)
                retry.deploy_maintenance()
                retry.deploy_check()
                retry.deploy_complete(http.release_expected())
                self.assertFalse(http.maintenance)
                self.assertEqual(2, len(http.resource_writes()))

    def pending_reopen(self, fault="timeout"):
        http = FakeHttp(True)
        http.maintenance = False
        deployment = self.prepare_deploy(http)
        deployment.deploy_maintenance()
        deployment.deploy_check()
        http.defer_edge = True
        original = http.request

        def delayed(method, url, **kwargs):
            result = original(method, url, **kwargs)
            if fault == "lost" and method == "PATCH":
                raise cloud.ApiFailure(503)
            if "/operations/edge-change-2" in url:
                if fault == "503":
                    raise cloud.ApiFailure(503)
                if fault == "cancel":
                    raise KeyboardInterrupt
            return result

        with patch.object(http, "request", side_effect=delayed), self.assertRaises(
                KeyboardInterrupt if fault == "cancel" else lc.Failure):
            deployment.deploy_complete(http.release_expected())
        self.assertTrue(http.maintenance)
        self.assertEqual(2, len(http.resource_writes()))
        self.assertEqual("RUNNING", http.edge_operations["edge-change-2"]["status"])
        self.assertEqual(http.release_marker(), http.state["mail_release"])
        self.assertEqual("ENABLED", http.schedule["state"])
        return http, deployment

    def test_delayed_reopen_must_finish_before_new_deployment_can_trust_closed_hosts(self):
        for fault in ("timeout", "503", "cancel"):
            with self.subTest(fault=fault):
                self.clock = Clock()
                http, deployment = self.pending_reopen(fault)
                deployment.cleanup_lock(operation_failed=True)
                pending = http.state.get("edge_write")
                self.assertIsNotNone(pending)
                self.assertEqual("reopen", pending["intent"])
                self.assertEqual("edge-change-2", pending["operation"])
                self.assertLessEqual(self.clock.seconds, 300)
                code, _, _ = self.run_controller("deploy-acquire", self.controller(http))
                self.assertEqual(1, code)
                self.assertEqual(pending, http.state["edge_write"])
                self.assertIsNone(http.state["lock"])
                self.assertEqual(2, len(http.resource_writes()))

                # The old gates really do disappear after both failed attempts.
                http.finish_edge("edge-change-2")
                self.assertFalse(http.maintenance)
                http.defer_edge = False
                retry = self.prepare_deploy(http)
                self.assertTrue(http.maintenance)
                self.assertIsNone(http.state.get("edge_write"))
                self.assertEqual(http.release_marker(), http.state["mail_release"])
                retry.deploy_maintenance()
                retry.deploy_check()
                retry.deploy_complete(http.release_expected())
                self.assertFalse(http.maintenance)
                self.assertEqual(4, len(http.resource_writes()))

    def test_pending_close_survives_abandoned_owner_and_fences_old_attempt(self):
        http = FakeHttp(True)
        http.maintenance = False
        http.defer_edge = True
        old = self.prepare_deploy(http)
        with self.assertRaises(lc.Failure):
            old.deploy_maintenance()
        self.assertEqual(90, self.clock.seconds)
        self.assertFalse(http.maintenance)
        write = http.state.get("edge_write")
        self.assertIsNotNone(write)
        self.assertEqual("close", write["intent"])
        http.state["lock"]["attempt"] = "2"
        http.active_owner = True
        self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
        http.active_owner = False
        self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
        with self.assertRaises(lc.Failure):
            old.release()
        self.assertEqual(write, http.state["edge_write"])
        self.assertEqual(1, len(http.resource_writes()))
        http.finish_edge("edge-change-1")
        retry = self.prepare_deploy(http)
        retry.deploy_maintenance()
        self.assertEqual(1, len(http.resource_writes()))
        self.assertIsNone(http.state.get("edge_write"))

    def test_edge_intent_precedes_each_patch_and_bad_operation_proof_blocks_routing(self):
        for fault in ("name", "targetLink", "clientOperationId", "status"):
            with self.subTest(fault=fault):
                http, deployment = self.pending_reopen("503")
                deployment.release()
                http.finish_edge("edge-change-2")
                original = http.edge_operations["edge-change-2"]
                for index, (_, url, _) in enumerate(http.resource_writes(), 1):
                    request_id, = parse_qs(urlsplit(url).query)["requestId"]
                    self.assertRegex(request_id, r"^[0-9a-f-]{36}$")
                    patch_index = next(i for i, call in enumerate(http.calls) if call[1] == url)
                    updates = [b for m, u, b in http.calls[:patch_index]
                               if m == "POST" and "storage.googleapis.com" in u]
                    self.assertEqual({"intent": "close" if index == 1 else "reopen", "request_id": request_id,
                                      "operation": None}, updates[-1]["edge_write"])
                self.assertNotEqual(original["clientOperationId"], http.edge_operations["edge-change-1"]["clientOperationId"])
                with patch.dict(original, {fault: SENTINEL}):
                    code, _, error = self.run_controller("deploy-acquire", self.controller(http))
                self.assertEqual(1, code)
                self.assertNotIn(SENTINEL, error)
                self.assertEqual("edge-change-2", http.state["edge_write"]["operation"])
                self.assertEqual(2, len(http.resource_writes()))

    def test_uncertain_reopen_survives_off_and_expiry_and_blocks_on(self):
        for action in ("off", "expire"):
            with self.subTest(action=action):
                self.clock = Clock()
                http, deployment = self.pending_reopen("lost")
                deployment.release()
                write = http.state.get("edge_write")
                self.assertIsNotNone(write)
                self.assertIsNone(write["operation"])
                self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("expire")
                if action == "expire":
                    self.clock.pause(8 * 3600)
                self.assertEqual("off", self.controller(http).execute(action))
                http.finish_edge("edge-change-2")
                self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
                self.assertEqual("PAUSED", http.schedule["state"])
                http.calls.clear()
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("on")
                self.assertFalse(http.resource_writes())
                self.assertEqual(write, http.state["edge_write"])
                self.assertEqual(http.release_marker(), http.state["mail_release"])
                http.defer_edge = False
                infra = self.controller(http, {"identity": lc.INFRA, "id": "c" * 32})
                infra.acquire("terraform")
                infra.recover_edge()
                infra.release()
                self.assertTrue(http.maintenance)
                self.assertIsNone(http.state.get("edge_write"))
                self.assertEqual("PAUSED", http.schedule["state"])
                self.assertEqual("NEVER", http.sql["settings"]["activationPolicy"])
                self.assertEqual("on", self.controller(http).execute("on"))
                self.assertTrue(http.maintenance)
                self.assertEqual("ENABLED", http.schedule["state"])

    def test_failed_compensating_close_is_itself_reconciled_without_another_reopen(self):
        http, deployment = self.pending_reopen("503")
        http.finish_edge("edge-change-2")
        with self.assertRaises(lc.Failure):
            deployment.recover_edge()
        deployment.release()
        self.assertFalse(http.maintenance)
        write = http.state["edge_write"]
        self.assertEqual("close", write["intent"])
        self.assertEqual("edge-change-3", write["operation"])
        http.finish_edge("edge-change-3")
        for path in ("/register", "/auth/csrf"):
            http.failure = ("GET", path, 502)
            self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
            self.assertEqual(write, http.state["edge_write"])
        http.failure = None
        self.prepare_deploy(http)
        self.assertIsNone(http.state.get("edge_write"))
        self.assertEqual(3, len(http.resource_writes()))

    def test_unsent_edge_intent_restores_previous_evidence(self):
        for fault in ("read", "lost-ack", "cancel"):
            for action in ("close", "reopen", "compensate"):
                with self.subTest(fault=fault, action=action):
                    if action == "compensate":
                        http, deployment = self.pending_reopen("503")
                        http.finish_edge("edge-change-2")
                        attempt = deployment.recover_edge
                    else:
                        http = FakeHttp(True)
                        http.maintenance = False
                        deployment = self.prepare_deploy(http)
                        attempt = deployment.deploy_maintenance
                        if action == "reopen":
                            deployment.deploy_maintenance()
                            attempt = deployment.deploy_reopen
                    patches = http.resource_writes()
                    previous = http.state.get("edge_write")
                    read, write = deployment.store.read, deployment.store.write
                    failed_reads = 0

                    def ownership():
                        nonlocal failed_reads
                        if fault == "read" and failed_reads < 2 and http.state.get("edge_write") != previous:
                            failed_reads += 1
                            raise cloud.ApiFailure(503)
                        return read()

                    def persist(snapshot, generation):
                        saved = write(snapshot, generation)
                        if fault != "read" and snapshot.get("edge_write") != previous:
                            if fault == "cancel":
                                raise KeyboardInterrupt
                            raise cloud.ApiFailure(503)
                        return saved

                    with patch.object(deployment.store, "read", ownership), patch.object(
                            deployment.store, "write", persist), self.assertRaises(
                                KeyboardInterrupt if fault == "cancel" else lc.Failure):
                        attempt()
                    deployment.release()
                    self.assertIsNone(http.state["lock"])
                    self.assertEqual(previous, http.state.get("edge_write"))
                    self.assertEqual(patches, http.resource_writes())
                    if fault == "read":
                        self.assertEqual(1, failed_reads, "Rollback must not require a second GCS read")
                    http.defer_edge = False
                    self.prepare_deploy(http).deploy_maintenance()
                    self.assertTrue(http.maintenance)

    def test_lost_intent_ack_cannot_overwrite_a_conflicting_snapshot(self):
        for conflict in ("owner", "intent", "request_id", "operation", "generation"):
            with self.subTest(conflict=conflict):
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                write = deployment.store.write

                def lost(snapshot, generation):
                    if not snapshot.get("edge_write"):
                        if conflict == "generation":
                            http.generation += 1
                        return write(snapshot, generation)
                    write(snapshot, generation)
                    if conflict == "owner":
                        http.state["lock"]["attempt"] = "2"
                    elif conflict == "intent":
                        http.state["edge_write"]["intent"] = "reopen"
                    elif conflict == "request_id":
                        http.state["edge_write"]["request_id"] = "77777777-1111-4444-8111-0123456789ab"
                    elif conflict == "operation":
                        http.state["edge_write"]["operation"] = "edge-change-1"
                    raise cloud.ApiFailure(503)

                with patch.object(deployment.store, "write", lost), self.assertRaises(lc.Failure):
                    deployment.deploy_maintenance()
                deployment.cleanup_lock(operation_failed=True)
                self.assertIsNotNone(http.state.get("edge_write"))
                self.assertIsNotNone(http.state["lock"])
                self.assertFalse(http.resource_writes())

    def test_edge_write_keeps_last_acknowledged_generation_on_interruption(self):
        for failure in ("intent", "ack", "stale", "new-owner"):
            with self.subTest(failure=failure):
                concurrent = failure in ("stale", "new-owner")
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                original = deployment.store.write

                def interrupt(snapshot, generation):
                    write = snapshot.get("edge_write")
                    if write and ((failure == "intent" and not write["operation"]) or
                                  (failure == "ack" and write["operation"])):
                        raise KeyboardInterrupt
                    saved = original(snapshot, generation)
                    if write and concurrent:
                        http.generation += 1
                        if failure == "new-owner":
                            http.state["lock"]["attempt"] = "2"
                    return saved

                with patch.object(deployment.store, "write", side_effect=interrupt), self.assertRaises(
                        lc.Failure if concurrent else KeyboardInterrupt):
                    deployment.deploy_maintenance()
                deployment.cleanup_lock(operation_failed=True)
                self.assertEqual(int(failure == "ack"), len(http.resource_writes()))
                if failure == "new-owner":
                    self.assertEqual("2", http.state["lock"]["attempt"])
                if failure == "intent":
                    self.assertIsNone(http.state.get("edge_write"))
                else:
                    self.assertIsNone(http.state["edge_write"]["operation"])
                    self.assertEqual("close", http.state["edge_write"]["intent"])

    def test_malformed_pending_edge_identity_is_rejected(self):
        write = dict(intent="close", operation="edge-1", request_id="77777777-1111-4444-8111-0123456789ab")
        for invalid in ({"operation": "../other"}, {"request_id": "00000000-0000-0000-0000-000000000000"},
                        {"operation": 123}, {"intent": "manual"}, {"request_id": None}, {"extra": SENTINEL}):
            with self.subTest(field=next(iter(invalid))), self.assertRaises(lc.Failure):
                validate_state(dict(state(), edge_write=dict(write, **invalid)))

    def test_terminal_failure_or_operator_takeover_never_replays_reopen(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                http, deployment = self.pending_reopen("503")
                deployment.release()
                http.finish_edge("edge-change-2", failed=True)
                if manual:
                    http.maintenance = True
                before = copy.deepcopy(http.edge)
                retry = self.prepare_deploy(http)
                retry.deploy_maintenance()
                self.assertEqual(before, http.edge)
                self.assertEqual(2, len(http.resource_writes()))
                self.assertIsNone(http.state.get("edge_write"))
                self.assertNotIn(SENTINEL, self.output.getvalue())

    def test_outstanding_reopen_does_not_mask_a_stale_mail_release(self):
        http, deployment = self.pending_reopen("lost")
        deployment.release()
        http.mail_job["generation"] = "2"
        with self.assertRaisesRegex(lc.Failure, "verified release"):
            self.controller(http).execute("expire")
        self.assertEqual("PAUSED", http.schedule["state"])
        self.assertEqual("reopen", http.state["edge_write"]["intent"])

    def test_terminal_reopen_cannot_use_an_old_closed_snapshot_or_partial_routes(self):
        http, deployment = self.pending_reopen("cancel")
        deployment.release()
        closed = copy.deepcopy(http.edge)
        http.finish_edge("edge-change-2")
        for stale in (True, False):
            with self.subTest(stale=stale):
                if not stale:
                    closed["pathMatchers"][0]["routeRules"].pop()
                with patch.object(http, "edge", closed):
                    self.assertEqual(1, self.run_controller("deploy-acquire", self.controller(http))[0])
                self.assertEqual("edge-change-2", http.state["edge_write"]["operation"])
                self.assertEqual(2, len(http.resource_writes()))

    def test_deploy_refuses_partial_or_ambiguous_gates_and_changed_probes(self):
        for fault in ("partial", "owners", "unknown", "abort", "post", "path", "candidate", "backend", "fingerprint"):
            with self.subTest(fault=fault):
                http = FakeHttp(True)
                matcher = http.edge["pathMatchers"][0]
                probe, stable, gate = matcher["routeRules"]
                if fault == "partial":
                    matcher["routeRules"].pop()
                elif fault == "owners":
                    gate["priority"] = DEPLOYMENT_GATE
                elif fault == "unknown":
                    gate["priority"] = 1002
                elif fault == "abort":
                    gate["routeAction"]["faultInjectionPolicy"]["abort"]["percentage"] = 99
                elif fault == "post":
                    stable["matchRules"][0]["headerMatches"][0]["exactMatch"] = "POST"
                elif fault == "path":
                    stable["matchRules"][0]["fullPathMatch"] = "/register"
                elif fault == "candidate":
                    probe["matchRules"][0]["headerMatches"].pop()
                elif fault == "backend":
                    matcher["defaultService"] = "unrelated"
                else:
                    http.edge.pop("fingerprint")
                deployment = self.prepare_deploy(http)
                with self.assertRaises(lc.Failure):
                    deployment.deploy_maintenance()
                self.assertFalse(http.resource_writes())

    def test_deploy_maintenance_budget_and_routing_timeout_depend_on_existing_owner(self):
        for owner, seconds in ((None, 300), ("manual", 180), ("deployment", 180)):
            with self.subTest(owner=owner):
                self.clock = Clock()
                http = FakeHttp(True)
                http.maintenance = owner is not None
                if owner == "deployment":
                    for matcher in http.edge["pathMatchers"]:
                        matcher["routeRules"][-1]["priority"] = DEPLOYMENT_GATE
                deployment = self.prepare_deploy(http)
                deployment.deadline = seconds
                with self.assertRaisesRegex(lc.Failure, "Workflow time budget"):
                    deployment.deploy_maintenance()
                self.assertFalse(http.resource_writes())
                self.assertNotIn("edge_write", http.state)

                deployment.deadline += 1
                http.failure = ("GET", "/register", 502)
                with self.assertRaisesRegex(lc.Failure, "Timed out during browser routing propagation"):
                    deployment.deploy_maintenance()
                self.assertEqual(seconds, self.clock.seconds)
                self.assertEqual(int(owner is None), len(http.resource_writes()))

    def test_recovery_closing_after_late_reopen_keeps_normal_routing_timeout(self):
        http, deployment = self.pending_reopen("503")
        http.finish_edge("edge-change-2")
        http.defer_edge = False
        http.failure = ("GET", "/register", 502)
        start = self.clock.seconds
        with self.assertRaisesRegex(lc.Failure, "Timed out during browser routing propagation"):
            deployment.recover_edge()
        self.assertEqual(180, self.clock.seconds - start)
        self.assertEqual("edge-change-3", http.state["edge_write"]["operation"])

    def test_deploy_requires_operation_success_and_effective_routing_on_both_hosts(self):
        for fault in ("propagating", "stuck", "probe", "head", "error", "conflict"):
            with self.subTest(fault=fault):
                self.clock = Clock()
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                original = http.request

                def request(method, url, **kwargs):
                    if fault == "conflict" and method == "PATCH":
                        http.edge["fingerprint"] = "2"
                    if url.endswith("/auth/csrf") and kwargs["headers"]:
                        if fault == "stuck" or (fault == "propagating" and self.clock.seconds < 210):
                            return 200
                    if url.endswith("/login") and fault == "probe":
                        raise cloud.ApiFailure(503)
                    result = original(method, url, **kwargs)
                    if "/operations/edge-change-" in url:
                        if fault == "error":
                            result["error"] = {"message": SENTINEL}
                        elif fault == "head":
                            result["targetLink"] += "-other"
                    return result

                with patch.object(http, "request", side_effect=request):
                    if fault == "propagating":
                        deployment.deploy_maintenance()
                        self.assertEqual(210, self.clock.seconds)
                        self.assertNotIn("edge_write", http.state)
                    else:
                        with self.assertRaises(lc.Failure) as failure:
                            deployment.deploy_maintenance()
                        self.assertNotIn(SENTINEL, str(failure.exception))
                        self.assertEqual("deploy", http.state["phase"])
                if fault in ("stuck", "probe"):
                    self.assertEqual(300, self.clock.seconds)
                    deployment.cleanup_lock(operation_failed=True)
                    operation = http.edge_operations["edge-change-1"]
                    self.assertEqual({"intent": "close", "operation": operation["name"],
                                      "request_id": operation["clientOperationId"]}, http.state["edge_write"])
                elif fault != "propagating":
                    self.assertEqual(0, self.clock.seconds)
                self.assertEqual(1, len(http.resource_writes()))

    def test_reopening_rechecks_ownership_lease_budget_and_restores_failed_routes(self):
        for fault in ("expired", "budget", "generation", "ownership", "schedule", "propagation", "cancel"):
            with self.subTest(fault=fault):
                self.clock = Clock()
                http = FakeHttp(True)
                http.maintenance = False
                deployment = self.prepare_deploy(http)
                deployment.deploy_maintenance()
                deployment.deploy_check()
                original = http.request

                def request(method, url, **kwargs):
                    response = original(method, url, **kwargs)
                    if method == "GET" and url.endswith("/auth/csrf") and not http.maintenance:
                        if fault == "propagation":
                            return 500
                        if fault == "cancel":
                            raise KeyboardInterrupt
                    if url.endswith(":resume"):
                        if fault == "expired":
                            self.clock.pause(8 * 3600)
                        elif fault == "budget":
                            deployment.deadline = self.clock.seconds + 60
                        elif fault == "generation":
                            http.generation += 1
                        elif fault == "ownership":
                            http.edge["pathMatchers"][0]["routeRules"][-1]["priority"] = 1000
                        elif fault == "schedule":
                            http.schedule["state"] = "PAUSED"
                    return response

                start = self.clock.seconds
                with patch.object(http, "request", side_effect=request), self.assertRaises(
                        KeyboardInterrupt if fault == "cancel" else lc.Failure):
                    deployment.deploy_complete(http.release_expected())
                if fault == "propagation":
                    self.assertEqual(180, self.clock.seconds - start)
                self.assertTrue(http.maintenance)
                self.assertEqual(3 if fault in ("propagation", "cancel") else 1, len(http.resource_writes()))
