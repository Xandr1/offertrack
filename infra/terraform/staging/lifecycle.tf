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

  depends_on = [google_project_service.required["storage.googleapis.com"]]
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

resource "google_storage_bucket_iam_member" "infra_lifecycle_bucket" {
  bucket = google_storage_bucket.lifecycle.name
  role   = "roles/storage.admin"
  member = "serviceAccount:${google_service_account.staging["infra"].email}"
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
  for_each = toset(["lifecycle", "deployer"])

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
    assertion.sub == "repo:Xandr1/offertrack:environment:staging" &&
    assertion.workflow_ref == "Xandr1/offertrack/.github/workflows/staging-lifecycle.yml@refs/heads/main"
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
