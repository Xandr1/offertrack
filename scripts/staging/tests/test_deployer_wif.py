import ast
import re
import unittest

from test_staging_contracts import read, resource_block


class DeployerWifTest(unittest.TestCase):
    def setUp(self):
        self.terraform = read("infra/terraform/staging/workload-identity.tf")
        provider = resource_block(self.terraform, "google_iam_workload_identity_pool_provider", "github")
        condition = re.search(r"attribute_condition = <<-EOT\n(.*?)\n  EOT", provider, re.DOTALL).group(1)
        self.expression = ast.parse(" ".join(condition.replace("&&", " and ").split()), mode="eval").body
        self.claims = {
            "repository_id": "1252789489", "repository_owner_id": "15733165",
            "repository": "Xandr1/offertrack", "repository_owner": "Xandr1",
            "ref": "refs/heads/main", "ref_type": "branch",
            "workflow_ref": "Xandr1/offertrack/.github/workflows/deploy-staging.yml@refs/heads/main",
            "event_name": "workflow_dispatch", "sub": "repo:Xandr1/offertrack:ref:refs/heads/main",
        }

    def allows(self, claims):
        def evaluate(node):
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
                return all(evaluate(value) for value in node.values)
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                return evaluate(node.left) == evaluate(node.comparators[0])
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "assertion":
                return claims.get(node.attr)
            if isinstance(node, ast.Constant):
                return node.value
            raise AssertionError("Deployer trust must use only explicit AND/equality conditions")

        return evaluate(self.expression)

    def test_exact_deployment_worker_is_trusted(self):
        self.assertTrue(self.allows(self.claims))

    def test_each_identity_branch_workflow_event_and_subject_restriction_fails_closed(self):
        for key, value in self.claims.items():
            for replacement in (None, "", "untrusted", value.upper()):
                if replacement == value:
                    continue
                with self.subTest(key=key, replacement=replacement):
                    self.assertFalse(self.allows(self.claims | {key: replacement}))
            missing = dict(self.claims)
            missing.pop(key)
            self.assertFalse(self.allows(missing), f"Missing {key} must fail closed")

    def test_unrelated_workflows_branches_events_and_environment_subjects_are_denied(self):
        for replacement in (
            {"workflow_ref": "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main"},
            {"workflow_ref": "Xandr1/offertrack/.github/workflows/ci.yml@refs/heads/main"},
            {"workflow_ref": "Xandr1/offertrack/.github/workflows/deploy-staging.yml@refs/heads/feature"},
            {"ref": "refs/heads/feature", "sub": "repo:Xandr1/offertrack:ref:refs/heads/feature"},
            {"ref": "refs/tags/main", "ref_type": "tag"},
            {"event_name": "schedule"}, {"event_name": "push"}, {"event_name": "pull_request"},
            {"event_name": "workflow_run"}, {"event_name": "pull_request_target"},
            {"sub": "repo:Xandr1/offertrack:environment:staging"},
            {"sub": "repo:Xandr1/offertrack:environment:production"},
        ):
            with self.subTest(replacement=replacement):
                self.assertFalse(self.allows(self.claims | replacement))

    def test_provider_identity_mapping_and_impersonation_permissions_are_preserved(self):
        binding = resource_block(self.terraform, "google_service_account_iam_member", "github_deployer_impersonation")
        self.assertIn('google_service_account.staging["deployer"].name', binding)
        self.assertIn('role               = "roles/iam.workloadIdentityUser"', binding)
        self.assertIn("/attribute.repository_id/1252789489", binding)
        self.assertIn("depends_on = [google_iam_workload_identity_pool_provider.github]", binding)
        lifecycle = resource_block(read("infra/terraform/staging/lifecycle.tf"), "google_iam_workload_identity_pool_provider", "github_lifecycle")
        mapping = lifecycle.split("attribute_mapping =", 1)[1].split("attribute_condition", 1)[0]
        self.assertNotIn('"attribute.repository_id"', mapping, "Lifecycle tokens must not match the deployer principalSet")
        self.assertNotIn('staging["infra"]', binding)

    def test_trusted_worker_still_requires_staging_approval_and_uses_expected_provider(self):
        workflow = read(".github/workflows/deploy-staging.yml")
        authorize, deploy = workflow.split("  authorize:", 1)[1].split("\n  deploy:", 1)
        self.assertIn("environment: staging", authorize)
        self.assertIn("permissions: {}", authorize)
        self.assertIn("needs: authorize", deploy)
        self.assertNotRegex(deploy, r"(?m)^    environment:")
        self.assertIn("workloadIdentityPools/offertrack-github/providers/github-actions", deploy)
        self.assertIn("offertrack-stg-deployer@offertrack-staging.iam.gserviceaccount.com", deploy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
