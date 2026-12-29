from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from staging_fixtures import Clock, FakeHttp, LifecycleCase, NOW, OWNER, SENTINEL, state
import cloud
import lifecycle as lc


class LifecycleStateTest(LifecycleCase):
    def test_resume_requires_exact_owner_operation_and_terraform_generation(self):
        http = FakeHttp(True)
        infra = {"identity": lc.INFRA, "id": "c" * 32}
        for owner, operation in ((OWNER, "deploy"), (infra, "terraform")):
            with self.subTest(operation=operation):
                original = self.controller(http, owner)
                original.acquire(operation)
                generation = original.generation
                wrong = dict(OWNER, attempt="2") if operation == "deploy" else dict(infra, id="a" * 32)
                for identity, action in ((wrong, operation), (OWNER, "deploy" if owner == infra else "terraform")):
                    contender = self.controller(http, identity)
                    with self.assertRaises(lc.Failure):
                        contender.resume(action, expected_generation=generation)
                    contender.release()
                if operation == "terraform":
                    with self.assertRaises(lc.Failure):
                        self.controller(http, owner).resume(operation, expected_generation="0")
                resumed = self.controller(http, owner)
                resumed.resume(operation, expected_generation=generation)
                with self.assertRaises(lc.Failure):
                    resumed.acquire(operation)
                resumed.release()
                with self.assertRaises(lc.Failure):
                    original.release()
                self.assertIsNone(http.state["lock"])

    def test_active_lock_and_conflicting_generation_prevent_cloud_writes(self):
        for conflict in (False, True):
            http = FakeHttp(True)
            if conflict:
                http.conflict = True
            else:
                http.state["lock"] = {"run_id": "99", "attempt": "2", "operation": "deploy"}
                http.active_owner = True
            with self.assertRaises(lc.Failure):
                self.controller(http).execute("off")
            self.assertEqual([], http.resource_writes())

    def test_interrupted_attempt_recovers_only_after_terminal_owner_confirmation(self):
        http = FakeHttp(True)
        http.state.update(state="stopping", phase="disable-core", lock={"run_id": "99", "attempt": "2", "operation": "off"})
        http.services["web"]["scaling"]["scalingMode"] = "MANUAL"
        self.controller(http).execute("expire")
        self.assertEqual("off", http.state["state"])
        self.assertIsNone(http.state["lock"])
        self.assertTrue(any("/runs/99/attempts/2" in url for _, url, _ in http.calls))

    def test_failed_renewal_write_cannot_be_replayed_by_unlock(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                self.clock = Clock()
                self.clock.pause(60)
                http = FakeHttp(True)
                original_expiry = http.state["expires_at"]
                attempted_expiry = lc.stamp(self.clock.now() + timedelta(hours=15))
                controller = self.controller(http)
                request = http.request
                attempted_generation = None

                def failed_renewal(method, url, *, body=None, **kwargs):
                    nonlocal attempted_generation
                    if (method == "POST" and urlsplit(url).netloc == "storage.googleapis.com"
                            and body["state"] == "activating" and attempted_generation is None):
                        attempted_generation = http.generation
                        self.clock.pause(1)
                        if committed:
                            request(method, url, body=body, **kwargs)
                        raise cloud.ApiFailure(503)
                    return request(method, url, body=body, **kwargs)

                with patch.object(http, "request", side_effect=failed_renewal), \
                        patch.object(controller, "release", wraps=controller.release) as release:
                    code, summary, stderr = self.run_controller("on", controller, arguments=("--hours", "15", "--renew"))
                release.assert_called_once_with()
                self.assertEqual(1, code)
                self.assertIn("Failure phase: lease", summary)
                self.assertIn("failed phase=lease", stderr)
                self.assertIn("HTTP 503", stderr)
                self.assertNotIn(SENTINEL, stderr)
                self.assertNotIn("ON verified", summary)
                self.assertEqual([], http.resource_writes())
                self.assertEqual(1, http.lock_writes().count(None))
                self.assertIsNotNone(attempted_generation)
                method, url, payload = http.calls[-1]
                self.assertEqual("POST", method)
                self.assertEqual([str(attempted_generation)], parse_qs(urlsplit(url).query)["ifGenerationMatch"])
                self.assertEqual(("on", "lease", None, original_expiry, lc.stamp(self.clock.now())),
                                 (payload["state"], payload["phase"], payload["lock"], payload["expires_at"], payload["updated_at"]))
                self.assertEqual("on", controller.state["state"])
                self.assertEqual(original_expiry, controller.verified_expiry)
                self.assertEqual(original_expiry, controller.state["expires_at"])
                self.assertIn(f"Last confirmed lease expiry (UTC): {original_expiry}", summary)
                self.assertNotIn(attempted_expiry, summary + stderr)
                self.assertEqual(attempted_generation + 1, http.generation)
                if committed:
                    self.assertEqual(str(attempted_generation), controller.generation)
                    self.assertEqual("activating", http.state["state"])
                    self.assertEqual(attempted_expiry, http.state["expires_at"])
                    self.assertEqual(dict(OWNER, operation="on"), http.state["lock"])
                    self.assertIn(lc.LOCK_RELEASE_WARNING, summary)
                    self.assertIn("warning: " + lc.LOCK_RELEASE_WARNING, stderr)
                else:
                    self.assertEqual(str(http.generation), controller.generation)
                    self.assertEqual("on", http.state["state"])
                    self.assertEqual(original_expiry, http.state["expires_at"])
                    self.assertEqual(lc.stamp(NOW), http.state["activated_at"])
                    self.assertIsNone(http.state["lock"])
                    self.assertNotIn(lc.LOCK_RELEASE_WARNING, summary + stderr)

    def test_lock_release_preserves_primary_failure_and_interruption(self):
        for scenario, operation_error, release_error, expected_code, phase in (
            ("success", None, None, 0, None),
            ("health only", cloud.ApiFailure(503), None, 1, "health"),
            ("release only", None, RuntimeError(SENTINEL), 1, "release-lock"),
            ("both", cloud.ApiFailure(503), RuntimeError(SENTINEL), 1, "health"),
            ("interrupted and release failed", KeyboardInterrupt(SENTINEL), RuntimeError(SENTINEL), 130, "health"),
        ):
            with self.subTest(scenario=scenario):
                http = FakeHttp()
                controller = self.controller(http)
                self.output.seek(0)
                self.output.truncate()
                with patch.object(controller, "health", wraps=controller.health, side_effect=operation_error), \
                        patch.object(controller, "release", wraps=controller.release, side_effect=release_error) as release:
                    code, summary, stderr = self.run_controller("on", controller)
                self.assertEqual(expected_code, code)
                release.assert_called_once_with()
                self.assertEqual(release_error is None, http.state["lock"] is None)
                if phase:
                    self.assertIn(f"Failure phase: {phase}", summary)
                    self.assertIn(f"phase={phase}", stderr)
                    self.assertNotIn("ON verified", summary)
                    self.assertNotIn("state=on", self.output.getvalue())
                else:
                    self.assertIn("ON verified", summary)
                both_failed = operation_error is not None and release_error is not None
                self.assertEqual(both_failed, "- Warning: " + lc.LOCK_RELEASE_WARNING in summary)
                self.assertEqual(both_failed, "warning: " + lc.LOCK_RELEASE_WARNING in stderr)
                if isinstance(operation_error, cloud.ApiFailure):
                    self.assertIn("HTTP 503", stderr)
                elif isinstance(operation_error, KeyboardInterrupt):
                    self.assertIn("interrupted phase=health", stderr)
                self.assertNotIn(SENTINEL, stderr)
                self.assertNotIn("Traceback", stderr)

    def test_missing_malformed_inconsistent_and_overlong_leases_fail_closed(self):
        for invalid in (None, {}, dict(state(True), expires_at="nonsense"),
                        dict(state(True), expires_at=None), dict(state(True), expires_at=lc.stamp(NOW + timedelta(hours=21))),
                        dict(state(False), expires_at=lc.stamp(NOW))):
            with self.subTest(invalid=invalid):
                http = FakeHttp()
                http.state = invalid
                with self.assertRaises(lc.Failure):
                    self.controller(http).execute("expire")
                self.assertEqual([], http.resource_writes())

    def test_future_activation_or_update_metadata_is_inconsistent(self):
        for key in ("activated_at", "updated_at"):
            http = FakeHttp(True)
            http.state[key] = lc.stamp(NOW + timedelta(hours=1))
            with self.assertRaisesRegex(lc.Failure, "future"):
                self.controller(http).execute("expire")
            self.assertEqual([], http.resource_writes())
