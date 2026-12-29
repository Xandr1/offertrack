from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import textwrap
import unittest

from staging_fixtures import DOMAIN, SENTINEL
import lifecycle as lc
from contract_helpers import read, resource_block


class LifecycleContractTest(unittest.TestCase):
    def job(self, workflow, name):
        match = re.search(rf"(?ms)^  {name}:\n.*?(?=^  [a-zA-Z_][a-zA-Z0-9_-]*:|\Z)", workflow.split("\njobs:\n", 1)[1])
        self.assertIsNotNone(match, f"Missing workflow job: {name}")
        return match.group()

    def test_terraform_ignores_only_lifecycle_fields_and_deployment_metadata(self):
        sql = read("infra/terraform/staging/cloud-sql.tf")
        self.assertIn('activation_policy           = "NEVER"', sql)
        self.assertIn("ignore_changes = [settings[0].disk_size, settings[0].activation_policy]", sql)
        run = read("infra/terraform/staging/cloud-run.tf")
        for name in lc.SERVICES:
            block = resource_block(run, "google_cloud_run_v2_service", name)
            self.assertIn('scaling_mode          = "MANUAL"', block)
            self.assertIn("manual_instance_count = 0", block)
            # Only revision limits are configured. Explicit service limits
            # would need a separate policy for switching scaling modes.
            service_scaling = re.search(r"(?ms)^  scaling \{(.*?)^  \}", block)
            self.assertIsNotNone(service_scaling)
            self.assertNotRegex(service_scaling.group(1), r"\b(?:min|max)_instance_count\s*=")
            self.assertIn("ignore_changes = [client, client_version, scaling[0].scaling_mode, "
                          "scaling[0].manual_instance_count, template[0].containers[0].image, traffic]", block)
            self.assertIn(f'lookup(var.unchanged_service_revisions, "{name}", null)', block)
            self.assertNotIn("ignore_changes = all", block)
            self.assertIn("deletion_protection", block)
        migrate = resource_block(run, "google_cloud_run_v2_job", "migrate")
        self.assertIn("ignore_changes = [client, client_version, template[0].template[0].containers[0].image]", migrate)

    def test_minimal_iam_and_dedicated_private_state_bucket(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        bucket = resource_block(terraform, "google_storage_bucket", "lifecycle")
        self.assertIn('"offertrack-staging-lifecycle-${var.project_number}"', bucket)
        self.assertIn('public_access_prevention    = "enforced"', bucket)
        self.assertIn("uniform_bucket_level_access = true", bucket)
        self.assertIn("prevent_destroy = true", bucket)
        self.assertIn("force_destroy               = false", bucket)
        for forbidden in ('"roles/run.admin"', '"roles/cloudsql.admin"', '"roles/editor"', '"roles/owner"', '"run.jobs.run"', '"run.services.delete"'):
            self.assertNotIn(forbidden, terraform)
        for required in ("cloudsql.instances.get", "cloudsql.instances.update", "run.services.get", "run.services.update",
                         "run.executions.list", "storage.objects.get", "ifGenerationMatch"):
            self.assertIn(required, terraform + read("scripts/staging/lifecycle_state.py"))
        self.assertIn("/objects/lifecycle.json'", terraform)
        self.assertIn('assertion.workflow_ref == "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main"', terraform)
        self.assertIn('assertion.sub == "repo:Xandr1/offertrack:ref:refs/heads/main"', terraform)

    def test_lifecycle_act_as_is_limited_to_enabled_cloud_run_service_identities(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        grant = resource_block(terraform, "google_service_account_iam_member", "lifecycle_runtime_user")
        targets = re.search(
            r"(?m)^  for_each\s*=\s*var\.enable_cloud_run_runtime \? toset\((\[.*\])\) : toset\(\[\]\)$",
            grant,
        )
        self.assertIsNotNone(targets)
        self.assertCountEqual(["ai", "core", "web"], ast.literal_eval(targets.group(1)))
        self.assertIn("service_account_id = google_service_account.staging[each.key].name", grant)
        self.assertIn('role               = "roles/iam.serviceAccountUser"', grant)
        self.assertIn('member             = "serviceAccount:${google_service_account.staging["lifecycle"].email}"', grant)
        self.assertEqual(1, terraform.count('"roles/iam.serviceAccountUser"'))
        self.assertNotIn('"roles/iam.serviceAccountTokenCreator"', terraform)

    def test_bucket_bootstrap_grants_are_available_before_creation_without_storage_admin(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        creation = resource_block(terraform, "google_project_iam_custom_role", "lifecycle_bucket_create")
        management = resource_block(terraform, "google_project_iam_custom_role", "lifecycle_bucket_manage")
        self.assertEqual({"storage.buckets.create"}, set(re.findall(r'"(storage\.[^"]+)"', creation)))
        self.assertEqual({"storage.buckets.get", "storage.buckets.update", "storage.buckets.getIamPolicy", "storage.buckets.setIamPolicy"},
                         set(re.findall(r'"(storage\.[^"]+)"', management)))
        binding = resource_block(terraform, "google_project_iam_member", "infra_lifecycle_bucket_manage")
        self.assertIn('google_service_account.staging["infra"].email', binding)
        self.assertIn("google_project_iam_custom_role.lifecycle_bucket_manage.name", binding)
        self.assertIn("resource.name == 'projects/_/buckets/offertrack-staging-lifecycle-${var.project_number}'", binding)
        self.assertIn("resource.type == 'storage.googleapis.com/Bucket'", binding)
        self.assertNotIn("google_storage_bucket.lifecycle", binding, "Pre-bucket binding must not depend on the bucket")
        self.assertNotIn("startsWith", binding)
        self.assertNotIn('staging["lifecycle"]', binding)
        self.assertNotIn('staging["deployer"]', binding)
        bucket = resource_block(terraform, "google_storage_bucket", "lifecycle")
        for dependency in ("google_project_iam_member.infra_lifecycle_bucket_create", "google_project_iam_member.infra_lifecycle_bucket_manage",
                           'google_project_service.required["storage.googleapis.com"]'):
            self.assertIn(dependency, bucket)
        self.assertIn("retention_duration_seconds = 604800", bucket)
        self.assertNotIn('"roles/storage.admin"', terraform)
        self.assertNotIn('resource "google_storage_bucket_iam_member" "infra_lifecycle_bucket"', terraform)
        state_role = resource_block(terraform, "google_project_iam_custom_role", "lifecycle_state")
        self.assertEqual({"storage.objects.get", "storage.objects.create", "storage.objects.delete"},
                         set(re.findall(r'"(storage\.[^"]+)"', state_role)))
        objects = resource_block(terraform, "google_storage_bucket_iam_member", "lifecycle_state")
        self.assertIn('for_each = toset(["lifecycle", "deployer", "infra"])', objects)
        self.assertIn("/objects/lifecycle.json'", objects)
        runbook = read("docs/gcp-staging-infrastructure.md")
        for prerequisite in ("-target=google_project_iam_member.infra_lifecycle_bucket_create",
                             "-target=google_project_iam_member.infra_lifecycle_bucket_manage",
                             "IAM propagation", "bootstrap operator"):
            self.assertIn(prerequisite, runbook)

    def test_scheduled_expiration_and_approval_waits_cannot_hold_the_operation_group(self):
        workflow = read(".github/workflows/staging-lifecycle.yml")
        deploy = read(".github/workflows/deploy-staging.yml")
        for source, worker in ((workflow, "lifecycle"), (deploy, "deploy")):
            self.assertNotRegex(source.split("\njobs:\n", 1)[0], r"(?m)^concurrency:")
            gate = self.job(source, "authorize")
            self.assertIn("environment: staging", gate)
            self.assertIn("permissions: {}", gate)
            self.assertNotIn("id-token: write", gate)
            self.assertNotIn("concurrency:", gate)
            self.assertNotIn("google-github-actions/auth", gate)
            work = self.job(source, worker)
            self.assertIn("needs: authorize", work)
            self.assertNotIn("always()", work.split("    steps:", 1)[0])
            self.assertNotRegex(work, r"(?m)^    environment:")
            self.assertIn("      group: staging-operations\n      cancel-in-progress: false", work)
            self.assertIn("github.ref == 'refs/heads/main'", work)
        expiration = self.job(workflow, "expire")
        self.assertNotRegex(expiration, r"(?m)^    (?:environment|needs):")
        self.assertIn("github.event_name == 'schedule'", expiration)
        self.assertIn("github.ref == 'refs/heads/main'", expiration)
        self.assertIn("STAGING_LIFECYCLE_ENABLED == 'true'", expiration)
        self.assertIn("      group: staging-operations\n      cancel-in-progress: false", expiration)
        self.assertIn("run: python scripts/staging/lifecycle.py expire", expiration)
        self.assertNotIn("inputs.", expiration)
        self.assertNotIn("--renew", expiration)
        self.assertIn("github.event_name == 'workflow_dispatch'", self.job(workflow, "authorize"))
        self.assertIn("github.event_name == 'workflow_dispatch'", self.job(workflow, "lifecycle"))
        self.assertIn("needs: validate", self.job(workflow, "authorize"))
        self.assertIn('cron: "13,43 * * * *"', workflow)
        self.assertNotIn("STAGING_DEPLOY_ENABLED", workflow)
        for worker in ("lifecycle", "expire"):
            job = self.job(workflow, worker)
            self.assertIn("id: reconcile", job)
            self.assertIn("if: always() && steps.reconcile.outcome == 'skipped'", job)
            self.assertIn("Outcome: skipped before reconciliation", job)

    def test_manual_validation_uses_inputs_as_data_without_credentials_or_shared_concurrency(self):
        validation = self.job(read(".github/workflows/staging-lifecycle.yml"), "validate")
        self.assertIn("if: github.event_name == 'workflow_dispatch'", validation)
        self.assertIn("permissions: {}", validation)
        for forbidden in ("environment:", "concurrency:", "needs:", "uses:", "secrets.", "id-token:", "github.token"):
            self.assertNotIn(forbidden, validation)
        script = textwrap.dedent(validation.split("run: |\n", 1)[1])
        self.assertNotIn("${{", script)
        bash = shutil.which("bash")
        self.assertIsNotNone(bash, "Bash is required to exercise the manual validation step")
        valid = {"GITHUB_REF": "refs/heads/main", "LIFECYCLE_ENABLED": "true", "STAGING_BASE_DOMAIN": DOMAIN,
                 "OPERATION": "on", "HOURS": "8", "RENEW": "false", "INITIALIZE": "false",
                 "STAGING_DEPLOY_ENABLED": "false"}
        cases = (
            ({}, ""),
            ({"HOURS": "1", "RENEW": "true"}, ""),
            ({"HOURS": "20"}, ""),
            ({"OPERATION": "off", "INITIALIZE": "true"}, ""),
            ({"GITHUB_REF": f"refs/heads/{SENTINEL}"}, "from main"),
            ({"LIFECYCLE_ENABLED": "false"}, "lifecycle is disabled"),
            ({"LIFECYCLE_ENABLED": ""}, "lifecycle is disabled"),
            ({"STAGING_BASE_DOMAIN": ""}, "repository STAGING_BASE_DOMAIN"),
            ({"STAGING_BASE_DOMAIN": "  "}, "repository STAGING_BASE_DOMAIN"),
            ({"OPERATION": "expire"}, "operation on or off"),
            ({"HOURS": "1.5"}, "integer from 1 to 20"),
            ({"HOURS": "0"}, "integer from 1 to 20"),
            ({"HOURS": "21"}, "integer from 1 to 20"),
            ({"HOURS": f"$(echo {SENTINEL})"}, "integer from 1 to 20"),
            ({"OPERATION": "off", "RENEW": "true"}, "used with ON"),
            ({"INITIALIZE": "true"}, "used with OFF"),
            ({"INITIALIZE": SENTINEL}, "used with OFF"),
        )
        for override, error in cases:
            with self.subTest(override=override):
                result = subprocess.run([bash, "--noprofile", "--norc", "-c", script],
                                        env=os.environ | valid | override,
                                        capture_output=True, text=True, check=False)
                self.assertEqual(bool(error), result.returncode, result.stderr)
                self.assertEqual("", result.stdout)
                self.assertIn(error, result.stderr)
                self.assertNotIn(SENTINEL, result.stderr)

    def test_wif_allows_only_expected_environment_free_worker_subject_and_events(self):
        terraform = read("infra/terraform/staging/lifecycle.tf")
        provider = resource_block(terraform, "google_iam_workload_identity_pool_provider", "github_lifecycle")
        condition = re.search(r"attribute_condition = <<-EOT\n(.*?)\n  EOT", provider, re.DOTALL).group(1)
        expression = ast.parse(" ".join(condition.replace("&&", " and ").replace("||", " or ").split()), mode="eval").body

        def evaluate(node, claims):
            if isinstance(node, ast.BoolOp):
                values = [evaluate(value, claims) for value in node.values]
                return all(values) if isinstance(node.op, ast.And) else any(values)
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                return evaluate(node.left, claims) == evaluate(node.comparators[0], claims)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "assertion":
                return claims.get(node.attr)
            if isinstance(node, ast.Constant):
                return node.value
            raise AssertionError("Unexpected WIF CEL expression")

        claims = {"repository_id": "1252789489", "repository_owner_id": "15733165", "repository": "Xandr1/offertrack",
                  "ref": "refs/heads/main", "ref_type": "branch", "sub": "repo:Xandr1/offertrack:ref:refs/heads/main",
                  "workflow_ref": "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main", "event_name": "schedule"}
        for event in ("schedule", "workflow_dispatch"):
            self.assertTrue(evaluate(expression, dict(claims, event_name=event)))
            for replacement in ({"repository_id": "other"}, {"repository_owner_id": "other"}, {"repository": "fork/offertrack"},
                                {"ref": "refs/heads/feature"}, {"ref_type": "tag"},
                                {"sub": "repo:Xandr1/offertrack:environment:staging"},
                                {"sub": "repo:Xandr1/offertrack:environment:unrelated"},
                                {"workflow_ref": "Xandr1/offertrack/.github/workflows/unrelated.yml@refs/heads/main"},
                                {"event_name": "push"}, {"event_name": "pull_request"}, {"event_name": "workflow_run"}, {"event_name": None}):
                with self.subTest(event=event, replacement=replacement):
                    self.assertFalse(evaluate(expression, dict(claims, event_name=event) | replacement))

    def test_workflow_coordination_preserves_release_gate_and_lifecycle_lock_order(self):
        deploy = read(".github/workflows/deploy-staging.yml")
        workflow = read(".github/workflows/staging-lifecycle.yml")
        for text in (workflow, deploy):
            self.assertIn("group: staging-operations\n      cancel-in-progress: false", text)
            self.assertIn("environment: staging", text)
            self.assertIn("id-token: write", text)
            self.assertNotIn("credentials_json:", text)
        self.assertLess(deploy.index("Verify successful CI push run for the selected commit"),
                        deploy.index("Authenticate to Google Cloud"))
        self.assertLess(deploy.index("lifecycle.py deploy-acquire"), deploy.index("Prepare immutable deployment images"))
        self.assertIn("always() && steps.lifecycle_lock.outcome == 'success'", deploy)
        self.assertIn("lifecycle.py deploy-release", deploy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
