variable "unchanged_service_revisions" {
  description = "Set only by the staging guard for services whose sole difference is the deployed revision name."
  type        = map(string)
  default     = {}
}

locals {
  cloud_run_names = {
    ai       = "offertrack-stg-ai"
    core_api = "offertrack-stg-core"
    migrate  = "offertrack-stg-migrate"
    web      = "offertrack-stg-web"
  }

  ai_service_host   = "${local.cloud_run_names.ai}-${var.project_number}.${var.region}.run.app"
  ai_candidate_host = "candidate---${local.ai_service_host}"
  core_service_host = "api.staging.${var.staging_base_domain}"
  web_service_host  = "staging.${var.staging_base_domain}"
  ai_service_url    = "https://${local.ai_service_host}"
  core_service_url  = "https://${local.core_service_host}"
  web_service_url   = "https://${local.web_service_host}"

  runtime_images = var.initial_images == null ? {
    ai       = "invalid.local/ai-service@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    core_api = "invalid.local/core-api@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    web      = "invalid.local/web@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  } : var.initial_images

  runtime_secret_versions = var.secret_versions == null ? {
    ai_internal_key       = null
    db_app_password       = null
    db_migrator_password  = null
    dependency_health_key = null
    google_client_secret  = null
    jwt_secret            = null
    oauth_cookie_secret   = null
    openai_api_key        = null
    rate_limit_key        = null
    smtp_password         = null
  } : var.secret_versions

  database_url = "jdbc:postgresql://${google_sql_database_instance.postgres.private_ip_address}:5432/${google_sql_database.offertrack.name}?sslmode=require"

  ai_environment = {
    AI_SERVICE_ALLOWED_HOSTS         = "localhost,${local.ai_service_host},${local.ai_candidate_host}"
    AI_SERVICE_DOCS_ENABLED          = "false"
    AI_SERVICE_FETCH_TIMEOUT_SECONDS = "10"
    AI_SERVICE_MAX_JOB_TEXT_CHARS    = "18000"
    AI_SERVICE_MAX_REDIRECTS         = "5"
    AI_SERVICE_MAX_RESPONSE_BYTES    = "10000000"
    APP_ENV                          = "staging"
    OPENAI_MODEL                     = "gpt-5.4-mini"
    OPENAI_TIMEOUT_SECONDS           = "30"
  }

  ai_secret_environment = {
    AI_SERVICE_INTERNAL_API_KEY = {
      secret  = "ai_internal_key"
      version = local.runtime_secret_versions.ai_internal_key
    }
    OPENAI_API_KEY = {
      secret  = "openai_api_key"
      version = local.runtime_secret_versions.openai_api_key
    }
  }

  core_environment = {
    AI_SERVICE_AUDIENCE                                = local.ai_service_url
    AI_SERVICE_AUTH_MODE                               = "google-id-token"
    AI_SERVICE_BASE_URL                                = local.ai_service_url
    APP_CORE_URL                                       = local.core_service_url
    GOOGLE_REDIRECT_URI                                = "${local.core_service_url}/login/oauth2/code/google"
    AUTH_SESSION_INACTIVITY_TTL                        = "7d"
    AUTH_SESSION_ABSOLUTE_TTL                          = "30d"
    AUTH_SESSION_MAX_ACTIVE                            = "10"
    APP_WEB_URL                                        = local.web_service_url
    AUTH_COOKIE_DOMAIN                                 = ""
    AUTH_COOKIE_NAME                                   = "access_token"
    AUTH_COOKIE_PATH                                   = "/"
    AUTH_COOKIE_SAME_SITE                              = "Lax"
    AUTH_COOKIE_SECURE                                 = "true"
    CORS_ALLOWED_ORIGINS                               = local.web_service_url
    CORE_MAX_REQUEST_BODY_BYTES                        = "262144"
    DATABASE_URL                                       = local.database_url
    DB_USER                                            = "offertrack_app"
    GOOGLE_CLIENT_ID                                   = var.google_oauth_client_id == null ? "" : trimspace(var.google_oauth_client_id)
    JWT_ACCESS_TOKEN_TTL                               = "15m"
    MAIL_FROM                                          = var.mail_from == null ? "" : trimspace(var.mail_from)
    OFFERTRACK_RUN_MODE                                = "server"
    RATE_LIMIT_FAIL_OPEN                               = "false"
    SERVER_FORWARD_HEADERS_STRATEGY                    = "framework"
    SMTP_HOST                                          = var.smtp_host == null ? "" : trimspace(var.smtp_host)
    SMTP_PORT                                          = var.smtp_port == null ? "" : tostring(var.smtp_port)
    SMTP_USERNAME                                      = var.smtp_username == null ? "" : trimspace(var.smtp_username)
    SPRING_MAIL_PROPERTIES_MAIL_SMTP_STARTTLS_ENABLE   = "true"
    SPRING_MAIL_PROPERTIES_MAIL_SMTP_STARTTLS_REQUIRED = "true"
    SPRING_MAIL_PROPERTIES_MAIL_SMTP_CONNECTIONTIMEOUT = "5000"
    SPRING_MAIL_PROPERTIES_MAIL_SMTP_TIMEOUT           = "10000"
    SPRING_MAIL_PROPERTIES_MAIL_SMTP_WRITETIMEOUT      = "10000"
    SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT        = "5000"
    SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE         = "5"
    SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE              = "0"
    SPRING_FLYWAY_ENABLED                              = "false"
    SPRING_LIFECYCLE_TIMEOUT_PER_SHUTDOWN_PHASE        = "10s"
    SPRING_PROFILES_ACTIVE                             = "staging"
  }

  core_secret_environment = {
    AI_SERVICE_INTERNAL_API_KEY = {
      secret  = "ai_internal_key"
      version = local.runtime_secret_versions.ai_internal_key
    }
    DB_PASSWORD = {
      secret  = "db_app_password"
      version = local.runtime_secret_versions.db_app_password
    }
    DEPENDENCY_HEALTH_KEY = {
      secret  = "dependency_health_key"
      version = local.runtime_secret_versions.dependency_health_key
    }
    GOOGLE_CLIENT_SECRET = {
      secret  = "google_client_secret"
      version = local.runtime_secret_versions.google_client_secret
    }
    JWT_SECRET = {
      secret  = "jwt_secret"
      version = local.runtime_secret_versions.jwt_secret
    }
    OAUTH_COOKIE_SECRET = {
      secret  = "oauth_cookie_secret"
      version = local.runtime_secret_versions.oauth_cookie_secret
    }
    RATE_LIMIT_KEY_SECRET = {
      secret  = "rate_limit_key"
      version = local.runtime_secret_versions.rate_limit_key
    }
    SMTP_PASSWORD = {
      secret  = "smtp_password"
      version = local.runtime_secret_versions.smtp_password
    }
  }

  migration_environment = {
    DATABASE_URL           = local.database_url
    DB_USER                = "offertrack_migrator"
    OFFERTRACK_RUN_MODE    = "migrate"
    SPRING_PROFILES_ACTIVE = "staging"
  }

  auth_mail_environment = merge({
    for key in [
      "APP_WEB_URL", "DATABASE_URL", "DB_USER", "MAIL_FROM", "SMTP_HOST",
      "SMTP_PORT", "SMTP_USERNAME", "SPRING_FLYWAY_ENABLED", "SPRING_PROFILES_ACTIVE",
      "RATE_LIMIT_FAIL_OPEN", "SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT",
      "SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE",
    ] : key => local.core_environment[key]
    }, {
    OFFERTRACK_RUN_MODE                        = "auth-mail"
    SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE = "2"
    MAIL_SMTP_STARTTLS_ENABLE                  = "true"
    MAIL_SMTP_STARTTLS_REQUIRED                = "true"
    MAIL_SMTP_CHECK_SERVER_IDENTITY            = "true"
  })

  auth_mail_secret_environment = {
    for key in ["DB_PASSWORD", "SMTP_PASSWORD", "RATE_LIMIT_KEY_SECRET"] :
    key => local.core_secret_environment[key]
  }

  web_environment = {
    APP_ENV = "staging"
  }
}

resource "google_cloud_run_v2_service" "ai" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project             = var.project_id
  name                = local.cloud_run_names.ai
  location            = var.region
  deletion_protection = true
  ingress             = "INGRESS_TRAFFIC_ALL"

  # Create disabled. Lifecycle automation owns these two service-level fields;
  # revision limits, all other scaling parameters, and the template stay here.
  scaling {
    scaling_mode          = "MANUAL"
    manual_instance_count = 0
  }

  template {
    revision                         = lookup(var.unchanged_service_revisions, "ai", null)
    service_account                  = google_service_account.staging["ai"].email
    timeout                          = "60s"
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN2"
    max_instance_request_concurrency = 4

    vpc_access {
      egress = "ALL_TRAFFIC"
      network_interfaces {
        network    = google_compute_network.staging.id
        subnetwork = google_compute_subnetwork.staging.id
        tags       = [local.ai_egress_tag]
      }
    }

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      name  = "ai-service"
      image = local.runtime_images.ai

      ports {
        name           = "http1"
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      dynamic "env" {
        for_each = local.ai_environment
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = local.ai_secret_environment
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

      startup_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 2
        period_seconds        = 5
        failure_threshold     = 24
        http_get {
          path = "/health"
          port = 8080
          http_headers {
            name  = "Host"
            value = local.ai_service_host
          }
        }
      }

      liveness_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 2
        period_seconds        = 30
        failure_threshold     = 3
        http_get {
          path = "/health"
          port = 8080
          http_headers {
            name  = "Host"
            value = local.ai_service_host
          }
        }
      }

    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  lifecycle {
    ignore_changes = [client, client_version, scaling[0].scaling_mode, scaling[0].manual_instance_count, template[0].containers[0].image, traffic]
  }

  depends_on = [
    google_project_service.required["run.googleapis.com"],
    google_secret_manager_secret_iam_member.runtime_access,
    google_compute_router_nat.ai_egress,
    google_compute_firewall.ai_deny_non_public,
    google_compute_firewall.ai_allow_web,
    google_compute_firewall.ai_deny_other,
  ]
}

resource "google_cloud_run_v2_service" "core" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project              = var.project_id
  name                 = local.cloud_run_names.core_api
  location             = var.region
  deletion_protection  = true
  ingress              = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
  default_uri_disabled = true
  invoker_iam_disabled = true

  scaling {
    scaling_mode          = "MANUAL"
    manual_instance_count = 0
  }

  template {
    revision                         = lookup(var.unchanged_service_revisions, "core", null)
    service_account                  = google_service_account.staging["core"].email
    timeout                          = "60s"
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN2"
    max_instance_request_concurrency = 20

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"
      network_interfaces {
        network    = google_compute_network.staging.id
        subnetwork = google_compute_subnetwork.staging.id
      }
    }

    containers {
      name  = "core-api"
      image = local.runtime_images.core_api

      ports {
        name           = "http1"
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      dynamic "env" {
        for_each = local.core_environment
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = local.core_secret_environment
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

      startup_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 2
        period_seconds        = 5
        failure_threshold     = 24
        http_get {
          path = "/actuator/health/liveness"
          port = 8080
        }
      }

      liveness_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 2
        period_seconds        = 30
        failure_threshold     = 3
        http_get {
          path = "/actuator/health/liveness"
          port = 8080
        }
      }

      readiness_probe {
        timeout_seconds   = 3
        period_seconds    = 10
        failure_threshold = 3
        http_get {
          path = "/actuator/health/readiness"
          port = 8080
        }
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  lifecycle {
    ignore_changes = [client, client_version, scaling[0].scaling_mode, scaling[0].manual_instance_count, template[0].containers[0].image, traffic]
  }

  depends_on = [
    google_project_service.required["run.googleapis.com"],
    google_secret_manager_secret_iam_member.runtime_access,
  ]
}

resource "google_cloud_run_v2_job" "migrate" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project             = var.project_id
  name                = local.cloud_run_names.migrate
  location            = var.region
  deletion_protection = true

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account       = google_service_account.staging["migrator"].email
      timeout               = "600s"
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
        name  = "migrate"
        image = local.runtime_images.core_api

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = local.migration_environment
          content {
            name  = env.key
            value = env.value
          }
        }

        env {
          name = "DB_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.staging["db_migrator_password"].secret_id
              version = local.runtime_secret_versions.db_migrator_password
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
  ]
}

resource "google_cloud_run_v2_service" "web" {
  count = var.enable_cloud_run_runtime ? 1 : 0

  project              = var.project_id
  name                 = local.cloud_run_names.web
  location             = var.region
  deletion_protection  = true
  ingress              = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
  default_uri_disabled = true
  invoker_iam_disabled = true

  scaling {
    scaling_mode          = "MANUAL"
    manual_instance_count = 0
  }

  template {
    revision                         = lookup(var.unchanged_service_revisions, "web", null)
    service_account                  = google_service_account.staging["web"].email
    timeout                          = "30s"
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN2"
    max_instance_request_concurrency = 40

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      name  = "web"
      image = local.runtime_images.web

      ports {
        name           = "http1"
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      dynamic "env" {
        for_each = local.web_environment
        content {
          name  = env.key
          value = env.value
        }
      }

      startup_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 2
        period_seconds        = 5
        failure_threshold     = 24
        http_get {
          path = "/login"
          port = 8080
        }
      }

      liveness_probe {
        initial_delay_seconds = 0
        timeout_seconds       = 2
        period_seconds        = 30
        failure_threshold     = 3
        http_get {
          path = "/login"
          port = 8080
        }
      }

      readiness_probe {
        timeout_seconds   = 2
        period_seconds    = 10
        failure_threshold = 3
        http_get {
          path = "/login"
          port = 8080
        }
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  lifecycle {
    ignore_changes = [client, client_version, scaling[0].scaling_mode, scaling[0].manual_instance_count, template[0].containers[0].image, traffic]
  }

  depends_on = [google_project_service.required["run.googleapis.com"]]
}
