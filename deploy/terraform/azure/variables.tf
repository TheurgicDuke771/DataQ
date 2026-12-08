# Non-secret configuration. Defaults are wired for the single-tenant v1 deploy.
# Override in terraform.tfvars (gitignored) — see terraform.tfvars.example.

variable "project_tag" {
  description = "Tag applied to all resources."
  type        = string
  default     = "dataq"
}

# ── Shared (reused) ──────────────────────────────────────────────────────────

variable "azure_resource_group" {
  description = "Existing resource group (create it first). Referenced, never created or destroyed."
  type        = string
  default     = "dataq-rg"
}

variable "azure_location" {
  description = "Region for the app resources (Container Apps, KV, logs)."
  type        = string
  default     = "West US 2"
}

# The region the shared PostgreSQL server is EXPECTED to be in (G4/#434).
variable "shared_pg_expected_location" {
  description = "Region the shared PostgreSQL server is expected in. Null = same as azure_location; set it only where an accepted exception applies (see #1465)."
  type        = string
  default     = null
}


# ── Postgres (the app's DB lives on a pre-existing Flexible Server) ───────────

variable "create_shared_resources" {
  description = "Create the resource group, the Container Apps environment and the Postgres Flexible Server (true, for an empty subscription). False attaches to existing ones instead, for a subscription that already has them (a free/trial one is capped at one environment and one server, ADR 0024)."
  type        = bool
  default     = true
}

variable "container_app_environment_name" {
  description = "Name of the Container Apps environment, created or existing."
  type        = string
  default     = "dataq-cae"
}

variable "shared_pg_server_name" {
  description = "Name of the Postgres Flexible Server. Required with create_shared_resources = false: the existing server hosting the app's database (provisioned out-of-band, README). When the stack creates the server, null names it dataq-pg-<suffix> (server names are global DNS names)."
  type        = string
  default     = null
}

variable "pg_sku_name" {
  description = "SKU of a server the stack creates."
  type        = string
  default     = "B_Standard_B1ms"
}

variable "pg_storage_mb" {
  description = "Storage of a server the stack creates, in MB."
  type        = number
  default     = 32768
}

variable "app_db_name" {
  description = "The app's database on the Postgres server (distinct from any other database on it)."
  type        = string
  default     = "dataq"
}

variable "app_db_user" {
  description = "Least-privilege role the app connects as (owns only app_db_name)."
  type        = string
  default     = "dataq_app"
}

variable "app_db_password" {
  description = "Password for app_db_user (provisioned out-of-band via psql; pass at apply: TF_VAR_app_db_password=...). Injected as the DATABASE_URL Container App secret; never committed."
  type        = string
  sensitive   = true
}

# ── Backend image (GHCR — ADR 0023) ──────────────────────────────────────────

variable "image_owner" {
  description = "GHCR owner the images are pulled from (public packages, anonymous ACA pull). A fork or a mirror sets its own lowercase owner here once."
  type        = string
  default     = "theurgicduke771"

  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,38})$", var.image_owner))
    error_message = "image_owner is a lowercase GHCR owner (GHCR paths are lowercase)."
  }
}

variable "backend_image_repo" {
  description = "Full backend image repository, overriding ghcr.io/<image_owner>/dataq-backend (for a registry other than GHCR)."
  type        = string
  default     = null
}

variable "frontend_image_repo" {
  description = "Full frontend (nginx SPA, ADR 0028) image repository, overriding ghcr.io/<image_owner>/dataq-frontend (for a registry other than GHCR)."
  type        = string
  default     = null
}

variable "frontend_image_tag" {
  description = "Frontend image tag the frontend Container App is CREATED with (immutable tag). Later rollouts are out-of-band via deploy.yml (ignore_changes on the container image). No default, for the same reason as image_tag — pass the tag the live frontend runs (README.md, Apply)."
  type        = string
}

variable "image_tag" {
  description = <<-DESC
    Backend image tag the api / worker / beat apps and the migrate job are
    CREATED with (immutable tag; later rollouts are out-of-band via
    deploy.yml, ignore_changes on the container image). No default on purpose
    — the AWS stack's #1349 reasoning: a hardcoded default (the old "v10", a
    June image) is what a NEW app actually starts on, and #1811's beat split
    would have made that stale image the only schedule dispatcher until the
    next Deploy run. Pass the tag the live worker runs (README.md, Apply).
  DESC
  type        = string
}

variable "azure_allow_guest_users" {
  description = "Allow tenant guest (B2B / external) identities to authenticate (sets AZURE_ALLOW_GUEST_USERS on the API). SECURE DEFAULT off — matches the app code default and keeps the BYOL/customer baseline (ADR 0013) locked down. Opt in explicitly per deployment (this one sets it true via tfvars/TF_VAR because the owner signs in with a guest account)."
  type        = bool
  default     = false
}

# ── Sizing ───────────────────────────────────────────────────────────────────

variable "log_retention_days" {
  description = "Log Analytics retention for the Container Apps environment."
  type        = number
  default     = 30
}

# ── Security hardening toggles ───────────────────────────────────────────────

variable "key_vault_purge_protection" {
  description = "Key Vault purge protection. false during bring-up so a destroy/re-apply can reuse the vault name. PROD: set true to make secrets unrecoverable-deletable only after the soft-delete retention window (NOTE: irreversible once enabled)."
  type        = bool
  default     = false
}

# ── App config (non-secret) ──────────────────────────────────────────────────

variable "environment" {
  description = "ENVIRONMENT value the backend Settings read."
  type        = string
  default     = "prod"
}

variable "workspace_admin_emails" {
  description = "Comma-separated workspace-admin allowlist (WORKSPACE_ADMIN_EMAILS)."
  type        = string
  default     = ""
}

# Email alerting addresses (PII → set in the gitignored tfvars, not committed).
variable "email_username" {
  description = "SMTP login / sender for the email alert channel (e.g. a Gmail address). Empty = off."
  type        = string
  default     = ""
}

variable "email_from" {
  description = "From: address for email alerts (defaults to email_username when empty)."
  type        = string
  default     = ""
}

variable "email_to" {
  description = "Comma-separated recipients for email alerts. Empty = email channel off."
  type        = string
  default     = ""
}

# Azure AD SSO — real auth in prod (AUTH_DEV_BYPASS=false). These are non-secret
# identifiers (the OIDC SPA is a public client; there is no SPA secret).
variable "azure_tenant_id" {
  description = "Azure AD tenant id for SSO. Empty = inherit the deployer's tenant."
  type        = string
  default     = ""
}

# API + SPA client ids are no longer inputs — they're created in sso.tf and wired
# into the app env + outputs directly.

variable "azure_api_scope" {
  description = "API scope the SPA requests."
  type        = string
  default     = "user_impersonation"
}

# ── CI deploy (GitHub OIDC) ──────────────────────────────────────────────────

variable "github_repo" {
  description = "owner/repo the Deploy workflow runs from (federated-credential subject)."
  type        = string
  default     = "TheurgicDuke771/DataQ"
}

variable "github_environment" {
  description = "GitHub environment the federated credential is scoped to."
  type        = string
  default     = "production"
}

# ── State encryption (OpenTofu, #1087) ───────────────────────────────────────
variable "state_encryption_passphrase" {
  description = <<-DESC
    Passphrase for OpenTofu state encryption (versions.tf `encryption` block).

    Supplied from the gitignored terraform.tfvars — deliberately NOT .env, because
    scripts/setup.sh regenerates .env and regenerating this value would make the
    state permanently unreadable.

    This is a DATA-AT-REST KEY, not a credential: it cannot be revoked and it cannot
    be re-minted. Losing it means terraform.tfstate is unrecoverable, which is worse
    than the plaintext exposure encryption removes — so a second copy must live off
    this machine. See deploy/README.md.
  DESC
  type        = string
  sensitive   = true
}
