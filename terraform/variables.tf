variable "region" {
  description = "AWS region. Keep it near you — Lambda, S3 and the bucket all live here."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name for the function, role and log group."
  type        = string
  default     = "ile-orders"
}

variable "ecr_repo" {
  description = "ECR repository the image was pushed to by image/build-and-push.sh."
  type        = string
  default     = "ile-orders"
}

variable "image_tag" {
  description = <<-EOT
    The image tag to deploy. Printed by build-and-push.sh.

    Required, with no default, deliberately: a default of "latest" would mean
    `terraform apply` silently rolls out whatever was last pushed, and a
    deploy nobody chose is the kind that happens at the wrong moment.
  EOT
  type        = string
}

variable "architecture" {
  description = <<-EOT
    arm64 or amd64. MUST match what the image was built for — Lambda fails
    every invocation with "exec format error" otherwise, after a deploy that
    looked fine. arm64 is cheaper and builds natively on Apple Silicon.
  EOT
  type        = string
  default     = "arm64"

  validation {
    condition     = contains(["arm64", "amd64"], var.architecture)
    error_message = "architecture must be arm64 or amd64."
  }
}

variable "memory_mb" {
  description = <<-EOT
    Lambda gives CPU in proportion to memory, so for a CPU-bound job more
    memory is often CHEAPER: it finishes proportionally faster and GB-seconds
    stay roughly flat. 1769 MB is one vCPU; 2048 is a little over.
  EOT
  type        = number
  default     = 2048

  validation {
    condition     = var.memory_mb >= 512 && var.memory_mb <= 10240
    error_message = "memory_mb must be between 512 and 10240."
  }
}

variable "timeout_seconds" {
  description = "Measured at 60-90s for a dozen orders including dbt. Lambda's ceiling is 900."
  type        = number
  default     = 300

  validation {
    condition     = var.timeout_seconds > 0 && var.timeout_seconds <= 900
    error_message = "timeout_seconds must be between 1 and 900 (Lambda's hard limit)."
  }
}

variable "tmp_mb" {
  description = "/tmp, the only writable filesystem. duckdb and dbt both want real files."
  type        = number
  default     = 2048

  validation {
    condition     = var.tmp_mb >= 512 && var.tmp_mb <= 10240
    error_message = "tmp_mb must be between 512 and 10240."
  }
}

variable "run_dbt" {
  description = "Build the marts after pricing. Off makes a run faster and skips the tests."
  type        = bool
  default     = true
}

variable "max_input_bytes" {
  description = "A spreadsheet of orders is kilobytes. This is a ceiling on a mistake."
  type        = number
  default     = 8000000
}

variable "log_retention_days" {
  description = <<-EOT
    The run log names order references and refusal reasons, never customers —
    but it is still worth an expiry rather than the forever Lambda defaults to.
  EOT
  type        = number
  default     = 30
}

variable "version_retention_days" {
  description = <<-EOT
    How long old versions of the event log are kept. Long enough to recover
    from a mistake nobody noticed for a month.
  EOT
  type        = number
  default     = 90
}

variable "alarm_topic_arn" {
  description = <<-EOT
    An SNS topic to notify when a drop fails. Empty means the alarms exist and
    show red in the console but tell nobody — fine to start with, worth setting
    once you rely on this.

    To create one:
      aws sns create-topic --name ile-orders-alarms
      aws sns subscribe --topic-arn <arn> --protocol email \
        --notification-endpoint you@example.com
  EOT
  type        = string
  default     = ""
}
