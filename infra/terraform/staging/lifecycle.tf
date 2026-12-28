# Temporary runtime activation is owned by lifecycle automation, not Terraform.
# This bucket is deliberately separate from the externally bootstrapped tfstate.
resource "google_storage_bucket" "lifecycle" {
  project                     = var.project_id
  name                        = "offertrack-staging-lifecycle-${var.project_number}"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  soft_delete_policy {
    retention_duration_seconds = 604800
  }

  lifecycle {
    prevent_destroy = true
  }

  # These grants must exist before creation AND the provider's immediate GET.
  # Bootstrap them as the privileged operator before the infra account's first
  # plan/refresh; depends_on alone cannot solve IAM propagation or refresh order.
  depends_on = [
    google_project_service.required["storage.googleapis.com"],
    google_project_iam_member.infra_lifecycle_bucket_create,
    google_project_iam_member.infra_lifecycle_bucket_manage,
  ]
}

resource "google_project_iam_custom_role" "lifecycle_bucket_create" {
  project     = var.project_id
  role_id     = "offertrackStgLifecycleBucketCreate"
  title       = "OfferTrack lifecycle bucket creation"
  permissions = ["storage.buckets.create"]
}

resource "google_project_iam_member" "infra_lifecycle_bucket_create" {
  project = var.project_id
  role    = google_project_iam_custom_role.lifecycle_bucket_create.name
  member  = "serviceAccount:${google_service_account.staging["infra"].email}"
}

resource "google_project_iam_custom_role" "lifecycle_bucket_manage" {
  project = var.project_id
  role_id = "offertrackStgLifecycleBucketManage"
  title   = "OfferTrack lifecycle bucket configuration and IAM"
  permissions = [
    "storage.buckets.get",
    "storage.buckets.update",
    "storage.buckets.getIamPolicy",
    "storage.buckets.setIamPolicy",
  ]
}

# Bind at the project before the bucket exists, but authorize only this exact
# bucket's metadata/IAM. No object, list, delete, or Terraform-state permissions.
# Keep the name independent of google_storage_bucket.lifecycle to avoid a cycle.
resource "google_project_iam_member" "infra_lifecycle_bucket_manage" {
  project = var.project_id
  role    = google_project_iam_custom_role.lifecycle_bucket_manage.name
  member  = "serviceAccount:${google_service_account.staging["infra"].email}"
  condition {
    title      = "OnlyLifecycleBucketConfiguration"
    expression = "resource.name == 'projects/_/buckets/offertrack-staging-lifecycle-${var.project_number}' && resource.type == 'storage.googleapis.com/Bucket'"
  }
}

# Replacing an existing GCS object requires delete as well as create. There is
# no object-list, bucket-admin, Terraform state, or application-data permission.
resource "google_project_iam_custom_role" "lifecycle_state" {
  project     = var.project_id
  role_id     = "offertrackStgLifecycleState"
  title       = "OfferTrack staging lifecycle metadata"
  permissions = ["storage.objects.get", "storage.objects.create", "storage.objects.delete"]
}

resource "google_storage_bucket_iam_member" "lifecycle_state" {
  for_each = toset(["lifecycle", "deployer", "infra"])

  bucket = google_storage_bucket.lifecycle.name
  role   = google_project_iam_custom_role.lifecycle_state.name
  member = "serviceAccount:${google_service_account.staging[each.value].email}"
  condition {
    title      = "OnlyLifecycleObject"
    expression = "resource.name == 'projects/_/buckets/${google_storage_bucket.lifecycle.name}/objects/lifecycle.json'"
  }
}

resource "google_project_iam_custom_role" "lifecycle_sql" {
  project     = var.project_id
  role_id     = "offertrackStgLifecycleSql"
  title       = "OfferTrack staging SQL activation"
  permissions = ["cloudsql.instances.get", "cloudsql.instances.update"]
}

resource "google_project_iam_custom_role" "deployment_sql_status" {
  project     = var.project_id
  role_id     = "offertrackStgSqlStatus"
  title       = "OfferTrack staging SQL status"
  permissions = ["cloudsql.instances.get"]
}

resource "google_project_iam_member" "lifecycle_sql" {
  for_each = {
    lifecycle = google_project_iam_custom_role.lifecycle_sql.name
    deployer  = google_project_iam_custom_role.deployment_sql_status.name
  }

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.staging[each.key].email}"
  condition {
    title      = "OnlyStagingPostgres"
    expression = "resource.name == 'projects/${var.project_id}/instances/offertrack-stg-postgres' && resource.service == 'sqladmin.googleapis.com'"
  }
}

resource "google_project_iam_custom_role" "lifecycle_run" {
  project     = var.project_id
  role_id     = "offertrackStgLifecycleRun"
  title       = "OfferTrack staging service activation"
  permissions = ["run.services.get", "run.services.update", "run.revisions.get"]
}

# Operation names are children of the location, outside service IAM policies.
resource "google_project_iam_custom_role" "lifecycle_operation" {
  project     = var.project_id
  role_id     = "offertrackStgLifecycleOperation"
  title       = "OfferTrack staging Cloud Run operation status"
  permissions = ["run.operations.get"]
}

resource "google_project_iam_member" "lifecycle_operation" {
  # Keep the exact grant known at plan time, including on first creation.
  project = var.project_id
  role    = "projects/${var.project_id}/roles/${google_project_iam_custom_role.lifecycle_operation.role_id}"
  member  = "serviceAccount:${google_service_account.staging["lifecycle"].email}"
}

resource "google_cloud_run_v2_service_iam_member" "lifecycle_run" {
  for_each = var.enable_cloud_run_runtime ? {
    ai   = google_cloud_run_v2_service.ai[0].name
    core = google_cloud_run_v2_service.core[0].name
    web  = google_cloud_run_v2_service.web[0].name
  } : {}

  project  = var.project_id
  location = var.region
  name     = each.value
  role     = google_project_iam_custom_role.lifecycle_run.name
  member   = "serviceAccount:${google_service_account.staging["lifecycle"].email}"
}

# Cloud Run checks actAs on the existing service identity even for a scaling
# update. Keep the migration job and all control-plane identities out of scope.
resource "google_service_account_iam_member" "lifecycle_runtime_user" {
  for_each = var.enable_cloud_run_runtime ? toset(["ai", "core", "web"]) : toset([])

  service_account_id = google_service_account.staging[each.key].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.staging["lifecycle"].email}"
}

resource "google_project_iam_custom_role" "lifecycle_migration_status" {
  project     = var.project_id
  role_id     = "offertrackStgMigrationStatus"
  title       = "OfferTrack staging migration status"
  permissions = ["run.jobs.get", "run.executions.list"]
}

resource "google_cloud_run_v2_job_iam_member" "lifecycle_migration_status" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.migrate[0].name
  role     = google_project_iam_custom_role.lifecycle_migration_status.name
  member   = "serviceAccount:${google_service_account.staging["lifecycle"].email}"
}

resource "google_project_iam_custom_role" "lifecycle_project_status" {
  project     = var.project_id
  role_id     = "offertrackStgProjectStatus"
  title       = "OfferTrack staging project identity"
  permissions = ["resourcemanager.projects.get"]
}

resource "google_project_iam_member" "lifecycle_project_status" {
  for_each = toset(["lifecycle", "deployer"])

  project = var.project_id
  role    = google_project_iam_custom_role.lifecycle_project_status.name
  member  = "serviceAccount:${google_service_account.staging[each.value].email}"
}

resource "google_project_iam_custom_role" "lifecycle_edge_status" {
  project     = var.project_id
  role_id     = "offertrackStgEdgeStatus"
  title       = "OfferTrack staging maintenance status"
  permissions = ["compute.urlMaps.get"]
}

resource "google_project_iam_member" "lifecycle_edge_status" {
  project = var.project_id
  role    = google_project_iam_custom_role.lifecycle_edge_status.name
  member  = "serviceAccount:${google_service_account.staging["lifecycle"].email}"
  condition {
    title      = "OnlyStagingBrowserEdge"
    expression = "resource.name == 'projects/${var.project_id}/global/urlMaps/offertrack-stg-browser'"
  }
}

# A separate provider prevents another main-branch workflow that can use the
# deployer provider from impersonating the lifecycle identity.
resource "google_iam_workload_identity_pool_provider" "github_lifecycle" {
  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-staging-lifecycle"
  display_name                       = "Staging lifecycle workflows"
  attribute_mapping = {
    "google.subject"            = "assertion.sub"
    "attribute.lifecycle_scope" = "assertion.repository_id + ':staging-lifecycle'"
  }
  attribute_condition = <<-EOT
    assertion.repository_id == "1252789489" &&
    assertion.repository_owner_id == "15733165" &&
    assertion.repository == "Xandr1/offertrack" &&
    assertion.ref == "refs/heads/main" &&
    assertion.ref_type == "branch" &&
    assertion.workflow_ref == "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main" &&
    assertion.sub == "repo:Xandr1/offertrack:ref:refs/heads/main" &&
    (assertion.event_name == "workflow_dispatch" || assertion.event_name == "schedule")
  EOT
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com/"
  }
  depends_on = [google_project_service.required["iamcredentials.googleapis.com"], google_project_service.required["sts.googleapis.com"]]
}

resource "google_service_account_iam_member" "github_lifecycle_impersonation" {
  service_account_id = google_service_account.staging["lifecycle"].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${var.project_number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github.workload_identity_pool_id}/attribute.lifecycle_scope/1252789489:staging-lifecycle"
  depends_on         = [google_iam_workload_identity_pool_provider.github_lifecycle]
}
