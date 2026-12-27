resource "google_cloud_run_v2_job" "auth_mail" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project             = var.project_id
  name                = "offertrack-stg-auth-mail"
  location            = var.region
  deletion_protection = true

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account       = google_service_account.staging["auth_mail"].email
      timeout               = "110s"
      max_retries           = 0
      execution_environment = "EXECUTION_ENVIRONMENT_GEN2"

      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = google_compute_network.staging.id
          subnetwork = google_compute_subnetwork.staging.id
        }
      }

      containers {
        name  = "auth-mail"
        image = local.runtime_images.core_api
        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }
        dynamic "env" {
          for_each = local.auth_mail_environment
          content {
            name  = env.key
            value = env.value
          }
        }
        dynamic "env" {
          for_each = local.auth_mail_secret_environment
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.staging[env.value.secret].secret_id
                version = env.value.version
              }
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [client, client_version, template[0].template[0].containers[0].image]
  }

  depends_on = [
    google_project_service.required["run.googleapis.com"],
    google_secret_manager_secret_iam_member.runtime_access,
    google_service_account_iam_member.runtime_service_account_user["infra_auth_mail"],
  ]
}

# Provider 7.45.0 creates an enabled schedule then issues a separate pause.
# The invoker is granted only after both operations succeed. Replacement
# requires explicitly removing invocation access and verifying quiescence.
resource "google_cloud_scheduler_job" "auth_mail" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project          = var.project_id
  region           = var.region
  name             = "offertrack-stg-auth-mail"
  schedule         = "* * * * *"
  time_zone        = "Etc/UTC"
  paused           = true
  attempt_deadline = "30s"

  retry_config {
    retry_count        = 0
    max_retry_duration = "0s"
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.auth_mail[0].name}:run"
    body        = base64encode("{}")
    headers     = { "Content-Type" = "application/json" }
    oauth_token {
      service_account_email = google_service_account.staging["mail_invoker"].email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  lifecycle {
    ignore_changes  = [paused]
    prevent_destroy = true
  }

  depends_on = [
    google_project_service.required["cloudscheduler.googleapis.com"],
    google_service_account_iam_member.runtime_service_account_user["infra_mail_invoker"],
    google_project_iam_member.infra_scheduler_provision,
  ]
}

# A failed create can leave an actual enabled schedule with a recorded ID.
# Capture the first observed state before granting invocation, and retain the
# capture across subsequent lifecycle-owned enable/pause changes.
resource "terraform_data" "mail_initial_pause" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  input = google_cloud_scheduler_job.auth_mail[0].state

  lifecycle {
    ignore_changes = [input]
    postcondition {
      condition     = self.output == "PAUSED"
      error_message = "Initial mail schedule pause must be verified before granting invocation."
    }
  }
}

resource "google_cloud_run_v2_job_iam_member" "mail_invoker" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.auth_mail[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.staging["mail_invoker"].email}"

  depends_on = [terraform_data.mail_initial_pause]
}

resource "google_project_iam_custom_role" "scheduler_provision" {
  project = var.project_id
  role_id = "offertrackStgSchedulerProvision"
  title   = "OfferTrack staging schedule provisioning"
  permissions = [
    "cloudscheduler.jobs.create", "cloudscheduler.jobs.get",
    "cloudscheduler.jobs.fullView", "cloudscheduler.jobs.update",
    "cloudscheduler.jobs.delete", "cloudscheduler.jobs.pause",
    "cloudscheduler.jobs.enable",
  ]
}

resource "google_project_iam_member" "infra_scheduler_provision" {
  project = var.project_id
  role    = google_project_iam_custom_role.scheduler_provision.name
  member  = "serviceAccount:${google_service_account.staging["infra"].email}"
}

# Cloud Scheduler supports project-level policies only, including for get,
# pause and enable. The residual project-wide scope requires operator review.
resource "google_project_iam_custom_role" "scheduler_control" {
  project = var.project_id
  role_id = "offertrackStgSchedulerControl"
  title   = "OfferTrack staging schedule state control"
  permissions = [
    "cloudscheduler.jobs.get", "cloudscheduler.jobs.fullView",
    "cloudscheduler.jobs.pause", "cloudscheduler.jobs.enable",
  ]
}

resource "google_project_iam_member" "scheduler_control" {
  for_each = toset(["lifecycle", "deployer"])

  project = var.project_id
  role    = google_project_iam_custom_role.scheduler_control.name
  member  = "serviceAccount:${google_service_account.staging[each.key].email}"
}

resource "google_cloud_run_v2_job_iam_member" "lifecycle_mail_status" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.auth_mail[0].name
  role     = google_project_iam_custom_role.lifecycle_migration_status.name
  member   = "serviceAccount:${google_service_account.staging["lifecycle"].email}"
}

resource "google_project_iam_custom_role" "mail_release" {
  project     = var.project_id
  role_id     = "offertrackStgMailRelease"
  title       = "OfferTrack staging mail release"
  permissions = ["run.jobs.get", "run.jobs.update", "run.executions.list"]
}

resource "google_cloud_run_v2_job_iam_member" "deployer_mail_release" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.auth_mail[0].name
  role     = google_project_iam_custom_role.mail_release.name
  member   = "serviceAccount:${google_service_account.staging["deployer"].email}"
}
