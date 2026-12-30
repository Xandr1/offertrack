from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from staging_fixtures import Clock, DOMAIN, FakeHttp, SENTINEL
import lifecycle as lc
from lifecycle_state import BUCKET
import terraform_apply as guard
import terraform_plan as policy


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
PIN = {"type": policy.REVISION, "percent": 100, "revision": "offertrack-stg-core-ready-1"}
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
        elif address == policy.EDGE:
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
            before = {"project": lc.PROJECT, "location": lc.REGION, "name": policy.RUNTIME[address], "generation": "1",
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
    result = plan(policy.EDGE, *policy.RUNTIME, close=close)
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


class TerraformCase(unittest.TestCase):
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
                name = policy.RUNTIME.get(entry["address"], "").removeprefix("offertrack-stg-")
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
            if address == policy.EDGE:
                self.http.maintenance = self.plan["variables"]["auth_maintenance_enabled"]["value"]
            if address in policy.RUNTIME:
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
