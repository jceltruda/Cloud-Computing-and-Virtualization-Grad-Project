# Inputs; secrets and images come from git-ignored *.tfvars files.

variable "name" {
  type    = string
  default = "autoapply-grad"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

# Images (public on Docker Hub)

variable "api_image" {
  type    = string
  default = ""
  validation {
    condition     = length(var.api_image) > 0
    error_message = "Set api_image in your tfvars, e.g. \"jcelt/autoapply-api:0.1.2\"."
  }
}

variable "worker_image" {
  type    = string
  default = ""
  validation {
    condition     = length(var.worker_image) > 0
    error_message = "Set worker_image in your tfvars."
  }
}

# Secrets

variable "clerk_publishable_key" {
  type      = string
  sensitive = true
}

variable "clerk_secret_key" {
  type      = string
  sensitive = true
}

variable "anthropic_api_key" {
  type      = string
  sensitive = true
  default   = ""
}

# Instances

variable "api_instance_type" {
  type    = string
  default = "t3a.small"
}

variable "api_max_instances" {
  type    = number
  default = 1
}

variable "worker_instance_type" {
  type    = string
  default = "t3a.large"
}

variable "worker_min_instances" {
  type    = number
  default = 0
}

variable "worker_max_instances" {
  type    = number
  default = 4
}

variable "worker_target_capacity" {
  type    = number
  default = 100
}

variable "worker_warm_pool" {
  description = "Keep stopped worker VMs with the image pulled, to cut scale-out time."
  type        = bool
  default     = true
}

# Tasks

variable "api_tasks" {
  type    = number
  default = 1
}

variable "api_cpu" {
  type    = number
  default = 1024
}

variable "api_memory" {
  type    = number
  default = 1536
}

variable "worker_cpu" {
  type    = number
  default = 640
}

variable "worker_memory" {
  type    = number
  default = 2400
}

# Worker scaling controller (runs inside the API)

variable "worker_min_tasks" {
  type    = number
  default = 0
}

variable "worker_max_tasks" {
  type    = number
  default = 12
}

variable "worker_spare_tasks" {
  type    = number
  default = 0
}

variable "scale_in_cooldown_s" {
  type    = number
  default = 180
}

# Queue

variable "sqs_visibility_timeout_s" {
  type    = number
  default = 180
}

variable "sqs_max_receive_count" {
  type    = number
  default = 5
}

# App behaviour

variable "allowed_origins" {
  type        = string
  description = "Comma-separated CORS origins."
}

variable "submit_real_form" {
  type    = bool
  default = true
}

variable "confirm_timeout_s" {
  type    = number
  default = 40
}

variable "enable_test_postings" {
  type    = bool
  default = true
}

variable "hold_timeout_s" {
  type    = number
  default = 1800
}

variable "max_run_attempts" {
  type    = number
  default = 3
}

# Alerts and cost

variable "alert_email" {
  type    = string
  default = ""
}

variable "budget_amounts" {
  type    = list(number)
  default = [50, 100]
}

# Benchmark baseline (baseline.tf)

variable "baseline_enabled" {
  description = "Run the single-VM baseline (original architecture) for benchmarks."
  type        = bool
  default     = false
}

variable "baseline_instance_type" {
  description = "Baseline VM size; t3a.small matches the Fly machine (2 vCPU, 2 GB)."
  type        = string
  default     = "t3a.small"
}

variable "baseline_image" {
  description = "The all-in-one image (Dockerfile target `all`) the baseline VM runs."
  type        = string
  default     = ""
}

variable "operator_cidr" {
  description = "Your IP as a /32: the only address that may reach the baseline VM."
  type        = string
  default     = "127.0.0.1/32"
}
