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
from lifecycle_state import BUCKET
import terraform_apply as guard

CORE = "google_cloud_run_v2_service.core[0]"
MAIL = "google_cloud_run_v2_job.auth_mail[0]"
IAM = "google_project_iam_custom_role.lifecycle_operation"
OPERATOR = "google_project_iam_member.lifecycle_operation"
STATE = 'google_storage_bucket_iam_member.lifecycle_state["infra"]'
ROLE = f"projects/{lc.PROJECT}/roles/offertrackStgLifecycleOperation"
EDGE_ROLES = {
    "google_project_iam_custom_role.deployment_edge": ("offertrackStgDeploymentEdge",
        ["compute.backendServices.use", "compute.urlMaps.update", "compute.urlMaps.get"]),
    "google_project_iam_custom_role.deployment_edge_operation": ("offertrackStgEdgeOperation",
        ["compute.globalOperations.get"]),
}
CONDITION = {"title": "OnlyLifecycleObject", "description": None,
             "expression": f"resource.name == 'projects/_/buckets/{BUCKET}/objects/lifecycle.json'"}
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
        if address in EDGE_ROLES:
            role_id, permissions = EDGE_ROLES[address]
            entry = change(address, {}, project=lc.PROJECT, role_id=role_id, permissions=permissions.copy(), stage="GA")
            entry["change"].update(actions=["create"], before=None, after_unknown={"id": True, "name": True, "deleted": True})
        elif address in (IAM, OPERATOR, STATE):
            after = {
                IAM: {"project": lc.PROJECT, "role_id": "offertrackStgLifecycleOperation",
                      "title": "OfferTrack staging Cloud Run operation status", "permissions": ["run.operations.get"]},
                OPERATOR: {"project": lc.PROJECT, "role": ROLE, "condition": [],
                           "member": f"serviceAccount:offertrack-stg-lifecycle@{lc.PROJECT}.iam.gserviceaccount.com"},
                STATE: {"bucket": BUCKET, "role": f"projects/{lc.PROJECT}/roles/offertrackStgLifecycleState",
                        "member": "serviceAccount:" + lc.INFRA, "condition": [CONDITION.copy()]},
            }[address]
            entry = change(address, {}, **after)
            entry["change"].update(actions=["create"], before=None, after_unknown={
                "id": True, **({"name": True, "deleted": True} if address == IAM else {"etag": True})})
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
                      "client": "gcloud", "client_version": "595.0.0",
                      "uid": "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"}
            if address.startswith("google_cloud_run_v2_service."):
                name = before["name"]
                component = {"ai": "ai-service", "core": "core-api", "web": "web"}[name.removeprefix("offertrack-stg-")]
                template[0]["containers"][0]["image"] = IMAGE.replace("core-api", component)
                template[0]["revision"] = None
                before.update(traffic=[dict(PIN, revision=name + "-ready-1")],
                              latest_created_revision=name + "-ready-1",
                              scaling=[{"scaling_mode": "AUTOMATIC"}], template=template)
            else:
                before.update(template=[{"template": template}])
            entry = change(address, before)
            template[0]["containers"][0]["env"][0]["value"] = "previous"
            if "traffic" in before:
                template[0]["revision"] = before["traffic"][0]["revision"]
            entry["change"]["after_unknown"] = {"generation": True, "conditions": True, "template": [{}]}
        resources.append(entry)
    return {"format_version": "1.2", "applyable": True, "errored": False, "complete": True,
            "variables": {k: {"value": v} for k, v in variables.items()}, "resource_changes": resources}


def maintenance_plan(close, revision=PIN["revision"]):
    # After gcloud, client fields are ignored in HCL. The service templates
    # still show named revision -> null on the first, unpinned plan.
    result = plan(guard.EDGE, *guard.RUNTIME, close=close)
    for entry in result["resource_changes"][1:]:
        change = entry["change"]
        before = change["before"]
        if entry["address"] == CORE:
            before["template"][0]["revision"] = before["traffic"][0]["revision"] = revision
            before["latest_created_revision"] = revision
        change["after"] = copy.deepcopy(before)
        if "traffic" in before:
            change["after"]["template"][0]["revision"] = None
        else:
            change.update(actions=["no-op"], after_unknown={})
    return result


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.http, self.clock = FakeHttp(True), Clock()
        self.http.services["core"].update(traffic=[PIN.copy()], uid=self.http.mail_job["uid"])
        self.http.state["mail_release"] = self.http.release_marker()
        self.http.schedule["state"] = "ENABLED"
        self.plan = plan(CORE, MAIL)
        self.commands = []
        self.revisions = []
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
        command = args[2]
        if command == "plan":
            self.targets = {a.removeprefix("-target=") for a in args if a.startswith("-target=")}
            self.bootstrap = bool(self.targets)
        if not self.bootstrap:
            self.assertEqual(lc.INFRA, env["GOOGLE_IMPERSONATE_SERVICE_ACCOUNT"])
            self.assertEqual(dict(LOCAL, operation="terraform") if command == "apply" else None, self.http.state["lock"])
        else:
            self.assertNotIn("GOOGLE_IMPERSONATE_SERVICE_ACCOUNT", env)
            if self.targets == set(EDGE_ROLES) and command == "apply":
                self.assertEqual(dict(LOCAL, operation="terraform"), self.http.state["lock"])
        self.commands.append(command)
        if command == "plan":
            self.path = Path(next(a[5:] for a in args if a.startswith("-out=")))
            revisions = json.loads(next(a.split("=", 2)[2] for a in args if a.startswith("-var=unchanged_service_revisions=")))
            self.revisions.append(revisions)
            for entry in self.plan["resource_changes"]:
                change = entry["change"]
                name = guard.RUNTIME.get(entry["address"], "").removeprefix("offertrack-stg-")
                if name in revisions:
                    change["after"]["template"][0]["revision"] = revisions[name]
                    if change["before"] == change["after"]:
                        change.update(actions=["no-op"], after_unknown={})
            if revisions and all(e["change"]["actions"] == ["no-op"] for e in self.plan["resource_changes"]):
                self.plan["applyable"] = False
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
            if entry["change"]["actions"] == ["no-op"]:
                continue
            if address == guard.EDGE:
                self.http.maintenance = self.plan["variables"]["auth_maintenance_enabled"]["value"]
            if address in guard.RUNTIME:
                self.assertIsNone(self.http.state["mail_release"])
                self.assertEqual("PAUSED", self.http.schedule["state"])
                self.assertGreaterEqual(self.clock.seconds, 120)
                value = self.http.services["core"] if address == CORE else self.http.mail_job
                value.update(generation="2", observedGeneration="2")
                if address == CORE:
                    self.assertIsNone(entry["change"]["after"]["template"][0]["revision"])
                    value["latestCreatedRevision"] = value["name"] + "/revisions/offertrack-stg-core-unpromoted"

    def run_guard(self):
        guard.guarded(self.controller(), "runtime.local.tfvars")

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

    def test_iam_only_and_restricted_bootstrap_work_while_off(self):
        self.http = FakeHttp()
        self.plan = plan(IAM)
        self.run_guard()
        self.assertEqual(["plan", "show", "apply"], self.commands)
        self.assertTrue(all("storage.googleapis.com" in url for _, url, _ in self.http.calls))
        self.plan = plan(IAM, OPERATOR, STATE)
        self.plan["complete"] = False
        guard.run_plan(None, DOMAIN, "runtime.local.tfvars", bootstrap=True)
        self.assertEqual(2, self.commands.count("apply"))
        for expected in ("run.operations.get", "offertrack-stg-lifecycle@", "offertrack-stg-infra@", "lifecycle.json"):
            self.assertIn(expected, self.output.getvalue())
        self.plan = plan(CORE)
        with self.assertRaises(lc.Failure):
            guard.run_plan(None, DOMAIN, "runtime.local.tfvars", bootstrap=True)
        self.assertEqual(2, self.commands.count("apply"))

    def test_edge_role_creation_uses_foundation_only_for_two_roles_under_existing_lock(self):
        self.plan = plan(*EDGE_ROLES)
        self.plan["complete"] = False
        before = copy.deepcopy(self.http.state)
        def foundation(args, **kwargs):
            if args[0] == "gcloud":
                self.assertIn("--impersonate-service-account=" + lc.INFRA, args)
                return subprocess.CompletedProcess(args, 0, SENTINEL, "")
            return self.cli(args, **kwargs)

        with patch.object(guard, "Lifecycle", return_value=self.controller()), \
                patch.object(guard.shutil, "which", return_value="gcloud"), \
                patch("terraform_apply.subprocess.run", side_effect=foundation), \
                patch.object(sys, "argv", ["guard", "--bootstrap-edge-roles"]):
            self.assertEqual(0, guard.main())
        self.assertEqual(set(EDGE_ROLES), self.targets)
        self.assertEqual(["plan", "show", "apply"], self.commands)
        self.assertEqual(before, self.http.state)
        for role, permissions in EDGE_ROLES.values():
            for item in [role, *permissions]:
                self.assertIn(item, self.output.getvalue())

        binding = change("google_project_iam_member.deployment_edge_operation[0]", {},
                         project=lc.PROJECT, role=f"projects/{lc.PROJECT}/roles/offertrackStgEdgeOperation",
                         member=f"serviceAccount:offertrack-stg-deployer@{lc.PROJECT}.iam.gserviceaccount.com")
        binding["change"].update(actions=["create"], before=None)
        self.plan = plan()
        self.plan["resource_changes"].append(binding)
        self.run_guard()
        self.assertFalse(self.targets)
        self.assertEqual(2, self.commands.count("apply"))
        with patch.dict(binding["change"]["after"], member="serviceAccount:" + lc.INFRA), self.assertRaises(lc.Failure):
            self.run_guard()

    def test_partial_edge_bootstrap_rechecks_existing_role_and_review_generation(self):
        self.plan = plan(*EDGE_ROLES)
        first = self.plan["resource_changes"][0]["change"]
        first.update(actions=["no-op"], before=copy.deepcopy(first["after"]), after_unknown={})
        with patch.dict(first["after"], permissions=["compute.urlMaps.update"]), self.assertRaises(lc.Failure):
            guard.guarded(self.controller(), "runtime.local.tfvars", edge_roles=True)

        def intervene(_):
            self.http.generation += 1
            return "apply"

        with patch("builtins.input", side_effect=intervene), self.assertRaisesRegex(lc.Failure, "during review"):
            guard.guarded(self.controller(), "runtime.local.tfvars", edge_roles=True)
        self.assertNotIn("apply", self.commands)
        guard.guarded(self.controller(), "runtime.local.tfvars", edge_roles=True)
        self.assertIn("apply", self.commands)

    def test_edge_bootstrap_rejects_noncanonical_plans_before_approval(self):
        for fault in ("extra", "missing", "address", "project", "role_id", "permissions", "duplicate",
                      "unknown", "sensitive", "update", "deleted", "stage", "binding", "replacement", "move"):
            with self.subTest(fault=fault):
                self.plan = plan(*EDGE_ROLES)
                entries = self.plan["resource_changes"]
                entry = entries[0]
                change = entry["change"]
                after = change["after"]
                if fault == "extra":
                    entries.extend(plan(OPERATOR)["resource_changes"])
                elif fault == "missing":
                    entries.pop()
                elif fault == "address":
                    entry["address"] += "_other"
                elif fault in ("project", "role_id", "stage"):
                    after[fault] = "other"
                elif fault == "permissions":
                    after["permissions"].append("compute.globalOperations.list")
                elif fault == "duplicate":
                    after["permissions"].append(after["permissions"][0])
                elif fault == "unknown":
                    change["after_unknown"]["permissions"] = [True]
                elif fault == "sensitive":
                    change["after_sensitive"] = {"role_id": True}
                elif fault == "update":
                    change.update(actions=["update"], before=copy.deepcopy(after))
                elif fault == "deleted":
                    after["deleted"] = True
                elif fault == "binding":
                    entry["type"] = "google_project_iam_member"
                elif fault == "replacement":
                    change["actions"] = ["delete", "create"]
                else:
                    entry["previous_address"] = IAM
                with self.assertRaises(lc.Failure):
                    guard.guarded(self.controller(), "runtime.local.tfvars", edge_roles=True)
        self.assertNotIn("apply", self.commands)
        self.assertFalse(self.http.lock_writes())

    def test_edge_roles_cannot_use_unlocked_bootstrap_or_normal_infra_creation(self):
        self.plan = plan(*EDGE_ROLES)
        with self.assertRaises(lc.Failure):
            guard.run_plan(None, DOMAIN, "runtime.local.tfvars", bootstrap=True)
        with self.assertRaises(lc.Failure):
            self.run_guard()
        self.assertNotIn("apply", self.commands)

    def test_refreshed_bucket_id_keeps_exact_bootstrap_checks(self):
        self.plan = plan(STATE)
        self.plan["applyable"] = False
        change = self.plan["resource_changes"][0]["change"]
        refreshed = dict(change["after"], bucket=f"b/{BUCKET}")
        change.update(actions=["no-op"], before=copy.deepcopy(refreshed), after=refreshed, after_unknown={})
        original = copy.deepcopy(self.plan)
        self.assertEqual((None, {}), guard.classify(self.plan, DOMAIN))
        self.assertEqual(original, self.plan)
        for side in ("before", "after"):
            for wrong in ("b/other", f"b/b/{BUCKET}", f"other/{BUCKET}"):
                with self.subTest(side=side, bucket=wrong), patch.dict(change[side], bucket=wrong):
                    with self.assertRaises(lc.Failure):
                        guard.classify(self.plan, DOMAIN)
        with patch.dict(refreshed["condition"][0], expression="true"), self.assertRaises(lc.Failure):
            guard.classify(self.plan, DOMAIN)

    def test_both_modes_refuse_unexpected_or_unknown_privileges(self):
        for address, field, value in (
                (IAM, "project", "unrelated"), (IAM, "role_id", "other"), (IAM, "name", ROLE + "Other"),
                (IAM, "permissions", ["run.operations.get", "run.services.update"]),
                (OPERATOR, "role", "roles/owner"), (OPERATOR, "member", "allUsers"),
                (OPERATOR, "project", "unrelated"), (OPERATOR, "condition", [CONDITION]),
                (STATE, "bucket", "another"), (STATE, "member", "serviceAccount:" + SENTINEL),
                (STATE, "role", "roles/storage.admin"), (STATE, "condition", []),
                (STATE, "condition", [dict(CONDITION, expression="true")]),
                (STATE, "condition", [dict(CONDITION, title="Other")])):
            for unresolved in (False, True):
                if field == "name" and unresolved:  # Provider-computed output on create.
                    continue
                with self.subTest(address=address, field=field, unresolved=unresolved):
                    self.plan = plan(address)
                    change = self.plan["resource_changes"][0]["change"]
                    if unresolved:
                        change["after_unknown"][field] = [{"expression": True}] if field == "condition" else True
                    else:
                        change["after"][field] = value
                    with self.assertRaises(lc.Failure):
                        guard.run_plan(None, DOMAIN, "runtime.local.tfvars", bootstrap=True)
                    with self.assertRaises(lc.Failure):
                        self.run_guard()
                    self.assertNotIn("apply", self.commands)

    def test_iam_review_shows_grants_and_permissions_while_off(self):
        self.http = FakeHttp()
        member = "serviceAccount:" + lc.INFRA
        grant = change(f'google_project_iam_member.infra["{SENTINEL}"]',
                       dict(project=lc.PROJECT, member=member, role="roles/run.viewer"), role="roles/run.admin")
        role = change("google_project_iam_custom_role.status",
                      dict(project=lc.PROJECT, role_id="offertrackStgStatus", permissions=["run.jobs.get"]),
                      permissions=["run.services.get"], description=SENTINEL)
        grant["change"]["after_unknown"] = {"id": True, "etag": True}
        role["change"]["after_unknown"] = {"name": True, "deleted": True}
        self.plan = plan()
        self.plan["resource_changes"] = [grant, role]
        self.run_guard()
        self.assertIn("apply", self.commands)
        for expected in ("google_project_iam_member.infra", f'"project": "{lc.PROJECT}"', member,
                         "roles/run.viewer", "roles/run.admin", "offertrackStgStatus", "run.jobs.get", "run.services.get"):
            self.assertIn(expected, self.output.getvalue())

    def test_unknown_iam_privileges_block_approval(self):
        self.plan = plan()
        grant = change("google_cloud_run_v2_service_iam_member.core", {}, project=lc.PROJECT, location=lc.REGION,
                       name="offertrack-stg-core", role="roles/run.viewer", member="serviceAccount:" + lc.INFRA)
        role = change("google_project_iam_custom_role.status", {}, project=lc.PROJECT,
                      role_id="offertrackStgStatus", permissions=["run.services.get"])
        for entry, fields in ((grant, ("project", "location", "name", "member", "role", "condition")),
                              (role, ("role_id", "permissions"))):
            self.plan["resource_changes"] = [entry]
            for field in fields:
                entry["change"]["after_unknown"] = {field: [{"expression": True}] if field == "condition" else True}
                with self.subTest(field=field), self.assertRaisesRegex(lc.Failure, "Unknown"):
                    self.run_guard()
        self.plan["resource_changes"] = [grant]
        grant["change"].update(after_unknown={}, after_sensitive={"member": True})
        with self.assertRaisesRegex(lc.Failure, "sensitive"):
            self.run_guard()
        self.assertFalse(self.http.lock_writes())

    def test_deployment_permissions_only_on_browser_resources(self):
        source = read("infra/terraform/staging/browser-edge.tf")
        role = resource_block(source, "google_project_iam_custom_role", "deployment_edge")
        self.assertIn('permissions = ["compute.urlMaps.get", "compute.urlMaps.update", "compute.backendServices.use"]', role)
        operation = resource_block(source, "google_project_iam_custom_role", "deployment_edge_operation")
        self.assertIn('permissions = ["compute.globalOperations.get"]', operation)
        binding = resource_block(source, "google_project_iam_member", "deployment_edge")
        self.assertIn('google_service_account.staging["deployer"].email', binding)
        self.assertIn("resource.name == 'projects/${var.project_id}/global/${each.key}'", binding)
        self.assertNotIn("ignore_changes", resource_block(source, "google_compute_url_map", "browser"))
        for target in ("urlMaps/offertrack-stg-browser", "backendServices/offertrack-stg-web-candidate"):
            condition = dict(title="OnlyStagingBrowserResource",
                             expression=f"resource.name == 'projects/{lc.PROJECT}/global/{target}'")
            value = dict(project=lc.PROJECT, member=f"serviceAccount:offertrack-stg-deployer@{lc.PROJECT}.iam.gserviceaccount.com",
                         role=f"projects/{lc.PROJECT}/roles/offertrackStgDeploymentEdge", condition=[condition])
            self.assertEqual(condition["expression"], guard.iam_summary("google_project_iam_member", value)["condition"])
            for change in (dict(member="serviceAccount:" + lc.INFRA), dict(role="roles/editor"),
                           dict(condition=[dict(condition, expression=condition["expression"] + " || true")])):
                with self.assertRaises(lc.Failure):
                    guard.iam_summary("google_project_iam_member", dict(value, **change))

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
        for candidate in (plan(guard.EDGE, close=False), plan(CORE, MAIL)):
            self.plan = candidate
            with self.assertRaisesRegex(lc.Failure, "Unresolved URL map"):
                self.run_guard()
            self.assertNotIn("apply", self.commands)
            self.assertEqual(pending, self.http.state["edge_write"])
            self.assertEqual("ENABLED", self.http.schedule["state"])
            self.assertIsNone(self.http.state["lock"])

    def test_guard_can_take_over_failed_deployment_without_reopening_or_hiding_drift(self):
        self.plan = plan(guard.EDGE, close=False)
        edge = self.plan["resource_changes"][0]["change"]
        for matcher, live in zip(edge["before"]["path_matcher"], self.http.edge["pathMatchers"]):
            matcher["route_rules"][-1]["priority"] = guard.DEPLOYMENT_GATE
            live["routeRules"][-1]["priority"] = guard.DEPLOYMENT_GATE
        with self.assertRaises(lc.Failure):
            self.run_guard()
        self.plan["variables"]["auth_maintenance_enabled"]["value"] = True
        edge["after"] = plan(guard.EDGE)["resource_changes"][0]["change"]["after"]
        with patch.dict(edge["after"], header_action=[]), self.assertRaises(lc.Failure):
            self.run_guard()
        gate = edge["after"]["path_matcher"][0]["route_rules"][-1]
        with patch.dict(gate, service="unexpected"), self.assertRaises(lc.Failure):
            self.run_guard()
        self.assertFalse(self.http.lock_writes())
        self.run_guard()
        self.assertIn("apply", self.commands)
        self.assertTrue(self.http.maintenance)

    def test_deployment_only_replan_exits_without_approval_or_lock(self):
        self.plan = maintenance_plan(True)
        self.plan["resource_changes"].pop(0)  # no edge toggle
        with patch("builtins.input") as approve:
            self.run_guard()
        approve.assert_not_called()
        self.assertIn("No changes", self.output.getvalue())
        self.assertEqual(["plan", "show", "plan", "show"], self.commands)
        self.assertFalse(self.http.lock_writes())

    def test_only_complete_unambiguous_noop_plans_can_exit_successfully(self):
        for invalid in ({"complete": False}, {"errored": True}, {"deferred_changes": [{}]},
                        {"action_invocations": [{}]}, {"output_changes": {"x": {"actions": ["update"]}}},
                        {"applyable": True}, {"resource_changes": plan(IAM)["resource_changes"]}):
            with self.subTest(field=next(iter(invalid))), self.assertRaises(lc.Failure):
                self.plan = plan()
                self.plan["applyable"] = False
                self.plan.update(invalid)
                self.run_guard()
        self.assertFalse(self.http.lock_writes())
        self.assertNotIn("No changes", self.output.getvalue())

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

    def test_close_accepts_only_the_computed_duration_on_new_maintenance_rules(self):
        self.http.maintenance = False
        self.plan = maintenance_plan(True)
        edge = self.plan["resource_changes"][0]["change"]
        for side in ("before", "after"):
            for matcher in edge[side]["path_matcher"]:
                matcher["route_rules"].insert(0, {"priority": 10})
        edge["after_unknown"]["path_matcher"] = [
            {"route_rules": [{}, {}, {"route_action": [{"max_stream_duration": True}]}]}
            for _ in range(2)]
        original = copy.deepcopy(edge)
        self.run_guard()
        self.assertEqual(original, edge)
        self.assertIn("class=close resources=1", self.output.getvalue())
        self.assertEqual(["plan", "show", "plan", "show", "apply"], self.commands)
        self.assertTrue(self.http.maintenance)

    def test_other_unknown_route_inputs_stop_before_approval(self):
        duration = {"max_stream_duration": True}
        for close, index, action in (
            (False, 0, duration), (True, 0, duration), (True, 1, True),
            (True, 1, {"max_stream_duration": [{"seconds": True}]}),
            (True, 1, dict(duration, timeout=True)),
            (True, 1, dict(duration, fault_injection_policy=[{"abort": [{"http_status": True}]}])),
        ):
            self.plan = plan(guard.EDGE, close=close)
            edge = self.plan["resource_changes"][0]["change"]
            rules = [{} for _ in range(index)] + [{"route_action": [action]}]
            edge["after_unknown"]["path_matcher"] = [{"route_rules": rules}]
            with self.subTest(close=close, index=index, action=action), patch("builtins.input") as approve:
                with self.assertRaisesRegex(lc.Failure, "Unknown"):
                    self.run_guard()
                approve.assert_not_called()
        self.assertFalse(self.http.lock_writes())
        self.assertNotIn("apply", self.commands)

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

    def test_revision_replan_does_not_hide_unrelated_or_ambiguous_runtime_changes(self):
        for field in ("env", "secret", "ingress", "unknown", "client", "pinned"):
            with self.subTest(field=field):
                self.plan = maintenance_plan(True)
                change = next(e["change"] for e in self.plan["resource_changes"] if e["address"] == CORE)
                template = change["after"]["template"][0]
                if field in ("env", "secret"):
                    env = template["containers"][0]["env"][0]
                    env.update({"value": SENTINEL} if field == "env" else
                               {"value_source": [{"secret_key_ref": [{"secret": SENTINEL, "version": "8"}]}]})
                elif field == "ingress":
                    change["after"]["ingress"] = "INGRESS_TRAFFIC_ALL"
                elif field == "unknown":
                    change["after_unknown"]["template"] = [{"containers": [{"env": True}]}]
                elif field == "client":
                    change["after"].update(client=None, client_version=None)
                else:
                    self.plan = plan(CORE)
                    self.plan["resource_changes"][0]["change"]["after"]["template"][0]["revision"] = PIN["revision"]
                with self.assertRaises(lc.Failure):
                    self.run_guard()
                self.assertNotIn("apply", self.commands)
                self.assertIsNone(self.http.state["lock"])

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

    def test_iam_scopes(self):
        tf = read("infra/terraform/staging/lifecycle.tf")
        operation = resource_block(tf, "google_project_iam_custom_role", "lifecycle_operation")
        self.assertIn('permissions = ["run.operations.get"]', operation)
        member = resource_block(tf, "google_project_iam_member", "lifecycle_operation")
        self.assertIn('staging["lifecycle"]', member)
        self.assertIn('projects/${var.project_id}/roles/${google_project_iam_custom_role.lifecycle_operation.role_id}', member)
