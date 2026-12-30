from __future__ import annotations

import copy
import os
import subprocess
import sys
from unittest.mock import patch

from staging_fixtures import DOMAIN, FakeHttp, SENTINEL
import lifecycle as lc
from contract_helpers import read, resource_block
from lifecycle_state import BUCKET
import terraform_apply as guard
import terraform_plan as policy
from terraform_plan import PlanMode
from terraform_fixtures import (CONDITION, CORE, EDGE_ROLES, IAM, IMAGE, LOCAL, OPERATOR, PIN,
                                ROLE, STATE, TerraformCase, change, maintenance_plan, plan)


class TerraformPlanTest(TerraformCase):
    def test_bootstrap_modes_do_not_mix_with_recovery_or_each_other(self):
        for flag in ("--bootstrap-iam", "--bootstrap-edge-roles", "--recover-edge"):
            for other in (["--recover", LOCAL["id"], "1"], ["--reserve-recovery", "offertrack-stg-core-prior"],
                          ["--bootstrap-edge-roles" if flag == "--bootstrap-iam" else "--bootstrap-iam"]):
                with self.subTest(flag=flag, other=other), patch.object(sys, "argv", ["guard", flag, *other]), \
                        self.assertRaises(SystemExit) as error:
                    guard.main()
                self.assertEqual(2, error.exception.code)
        self.assertFalse(self.commands)
        self.assertFalse(self.http.calls)

    def test_lifecycle_bootstrap_uses_foundation_without_contacting_lifecycle(self):
        self.plan = plan(IAM, OPERATOR, STATE)
        self.plan["complete"] = False
        with patch.object(sys, "argv", ["guard", "--bootstrap-iam"]), \
                patch.dict(os.environ, STAGING_BASE_DOMAIN=DOMAIN, GOOGLE_IMPERSONATE_SERVICE_ACCOUNT=lc.INFRA,
                           GOOGLE_BACKEND_IMPERSONATE_SERVICE_ACCOUNT=lc.INFRA):
            self.assertEqual(0, guard.main())
        self.assertEqual({IAM, OPERATOR, STATE}, self.targets)
        self.assertEqual(["plan", "show", "apply"], self.commands)
        self.assertFalse(self.http.calls)

    def test_iam_only_and_restricted_bootstrap_work_while_off(self):
        self.http = FakeHttp()
        self.plan = plan(IAM)
        self.run_guard()
        self.assertEqual(["plan", "show", "apply"], self.commands)
        self.assertTrue(all("storage.googleapis.com" in url for _, url, _ in self.http.calls))
        self.plan = plan(IAM, OPERATOR, STATE)
        self.plan["complete"] = False
        guard.run_plan(None, DOMAIN, "runtime.local.tfvars", mode=PlanMode.LIFECYCLE_BOOTSTRAP)
        self.assertEqual(2, self.commands.count("apply"))
        for expected in ("run.operations.get", "offertrack-stg-lifecycle@", "offertrack-stg-infra@", "lifecycle.json"):
            self.assertIn(expected, self.output.getvalue())
        self.plan = plan(CORE)
        with self.assertRaises(lc.Failure):
            guard.run_plan(None, DOMAIN, "runtime.local.tfvars", mode=PlanMode.LIFECYCLE_BOOTSTRAP)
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
            guard.guarded(self.controller(), "runtime.local.tfvars", mode=PlanMode.EDGE_ROLE_BOOTSTRAP)

        def intervene(_):
            self.http.generation += 1
            return "apply"

        with patch("builtins.input", side_effect=intervene), self.assertRaisesRegex(lc.Failure, "during review"):
            guard.guarded(self.controller(), "runtime.local.tfvars", mode=PlanMode.EDGE_ROLE_BOOTSTRAP)
        self.assertNotIn("apply", self.commands)
        guard.guarded(self.controller(), "runtime.local.tfvars", mode=PlanMode.EDGE_ROLE_BOOTSTRAP)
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
                    guard.guarded(self.controller(), "runtime.local.tfvars", mode=PlanMode.EDGE_ROLE_BOOTSTRAP)
        self.assertNotIn("apply", self.commands)
        self.assertFalse(self.http.lock_writes())

    def test_edge_roles_cannot_use_unlocked_bootstrap_or_normal_infra_creation(self):
        self.plan = plan(*EDGE_ROLES)
        with self.assertRaises(lc.Failure):
            guard.run_plan(None, DOMAIN, "runtime.local.tfvars", mode=PlanMode.LIFECYCLE_BOOTSTRAP)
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
        self.assertEqual((None, {}), policy.classify(self.plan, DOMAIN))
        self.assertEqual(original, self.plan)
        for side in ("before", "after"):
            for wrong in ("b/other", f"b/b/{BUCKET}", f"other/{BUCKET}"):
                with self.subTest(side=side, bucket=wrong), patch.dict(change[side], bucket=wrong):
                    with self.assertRaises(lc.Failure):
                        policy.classify(self.plan, DOMAIN)
        with patch.dict(refreshed["condition"][0], expression="true"), self.assertRaises(lc.Failure):
            policy.classify(self.plan, DOMAIN)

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
                        guard.run_plan(None, DOMAIN, "runtime.local.tfvars", mode=PlanMode.LIFECYCLE_BOOTSTRAP)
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
            self.assertEqual(condition["expression"], policy.iam_summary("google_project_iam_member", value)["condition"])
            for override in (dict(member="serviceAccount:" + lc.INFRA), dict(role="roles/editor"),
                           dict(condition=[dict(condition, expression=condition["expression"] + " || true")])):
                with self.assertRaises(lc.Failure):
                    policy.iam_summary("google_project_iam_member", dict(value, **override))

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
            self.plan = plan(policy.EDGE, close=close)
            edge = self.plan["resource_changes"][0]["change"]
            rules = [{} for _ in range(index)] + [{"route_action": [action]}]
            edge["after_unknown"]["path_matcher"] = [{"route_rules": rules}]
            with self.subTest(close=close, index=index, action=action), patch("builtins.input") as approve:
                with self.assertRaisesRegex(lc.Failure, "Unknown"):
                    self.run_guard()
                approve.assert_not_called()
        self.assertFalse(self.http.lock_writes())
        self.assertNotIn("apply", self.commands)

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
                    self.plan = plan(policy.EDGE)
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

    def test_iam_scopes(self):
        tf = read("infra/terraform/staging/lifecycle.tf")
        operation = resource_block(tf, "google_project_iam_custom_role", "lifecycle_operation")
        self.assertIn('permissions = ["run.operations.get"]', operation)
        member = resource_block(tf, "google_project_iam_member", "lifecycle_operation")
        self.assertIn('staging["lifecycle"]', member)
        self.assertIn('projects/${var.project_id}/roles/${google_project_iam_custom_role.lifecycle_operation.role_id}', member)
