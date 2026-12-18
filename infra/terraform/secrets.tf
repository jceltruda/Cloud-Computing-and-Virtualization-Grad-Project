# App secrets in SSM Parameter Store, read by the containers at start.

resource "random_password" "worker_token" {
  length  = 40
  special = false
}

locals {
  # SSM can't store an empty string; the app treats "none" as unset.
  secrets = {
    DATABASE_URL          = "postgresql://autoapply:${random_password.db.result}@${aws_db_instance.this.address}:5432/autoapply?sslmode=require"
    WORKER_TOKEN          = random_password.worker_token.result
    CLERK_PUBLISHABLE_KEY = var.clerk_publishable_key
    CLERK_SECRET_KEY      = var.clerk_secret_key
    ANTHROPIC_API_KEY     = var.anthropic_api_key == "" ? "none" : var.anthropic_api_key
  }
}

resource "aws_ssm_parameter" "secret" {
  for_each = toset(["DATABASE_URL", "WORKER_TOKEN", "CLERK_PUBLISHABLE_KEY", "CLERK_SECRET_KEY", "ANTHROPIC_API_KEY"])
  name     = "${local.ssm_prefix}/${each.key}"
  type     = "SecureString"
  value    = local.secrets[each.key]
}
