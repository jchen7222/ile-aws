# The whole thing: one bucket, one Lambda, one event notification.
#
# THE ARCHITECTURE, AND WHAT IS ABSENT FROM IT. A CSV lands in s3://…/inbox/,
# S3 notifies Lambda, the Lambda prices it and writes the result back. That is
# the entire data path.
#
# What is NOT here, because putting the file and the compute in one account
# removed the need for it: an API to authenticate, a dispatch call, a
# short-lived token, a callback endpoint, a second set of credentials, and a
# CI workflow acting as a job runner. Every one of those existed in the first
# version only to bridge two clouds. The Lambda's execution role is the only
# permission in the design.
#
#   terraform init
#   terraform apply -var="image_tag=<tag from build-and-push.sh>"

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      project   = "ile-orders"
      managedby = "terraform"
    }
  }
}

data "aws_caller_identity" "me" {}

locals {
  bucket = "${var.name}-${data.aws_caller_identity.me.account_id}"
  image  = "${data.aws_caller_identity.me.account_id}.dkr.ecr.${var.region}.amazonaws.com/${var.ecr_repo}:${var.image_tag}"

  # Every prefix the Lambda may touch, in one place, so the IAM policy below
  # and the notification filter cannot drift apart from each other.
  write_prefixes = ["results/*", "runs/*", "state/*", "quarantine/*"]
  read_prefixes  = ["inbox/*", "state/*"]
}

# ── the bucket ───────────────────────────────────────────────────────────────

resource "aws_s3_bucket" "orders" {
  bucket = local.bucket
}

# Customer names, addresses and waybills live in here. Everything below is the
# minimum that makes that not a mistake.

resource "aws_s3_bucket_public_access_block" "orders" {
  bucket                  = aws_s3_bucket.orders.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "orders" {
  bucket = aws_s3_bucket.orders.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Versioning is not decoration here. The event log is read-modify-write, so a
# bad write is the one failure that could lose history — and the Lambda has no
# delete permission, so a version can only ever be added. Between the two, any
# past state of the ledger is recoverable.
resource "aws_s3_bucket_versioning" "orders" {
  bucket = aws_s3_bucket.orders.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "orders" {
  bucket     = aws_s3_bucket.orders.id
  depends_on = [aws_s3_bucket_versioning.orders]

  # Old versions of the ledger: kept long enough to recover from a mistake
  # nobody noticed for a month, then cleaned up so storage does not grow
  # without limit.
  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = var.version_retention_days
    }
  }

  # A multipart upload that failed halfway is billed for and invisible.
  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "orders" {
  bucket = aws_s3_bucket.orders.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# ── the Lambda's role ────────────────────────────────────────────────────────

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    # Even a service principal is scoped: only this account's Lambdas, and only
    # this function, may assume the role. Without these the role is assumable
    # by any Lambda in any account that someone talks AWS into believing.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.me.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:lambda:${var.region}:${data.aws_caller_identity.me.account_id}:function:${var.name}"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${var.name}-lambda"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

data "aws_iam_policy_document" "lambda" {
  # Read the spreadsheet, and the ledger.
  statement {
    sid       = "ReadInputs"
    actions   = ["s3:GetObject"]
    resources = [for p in local.read_prefixes : "${aws_s3_bucket.orders.arn}/${p}"]
  }

  # Write the results, the run records, the ledger and the quarantine.
  statement {
    sid       = "WriteOutputs"
    actions   = ["s3:PutObject"]
    resources = [for p in local.write_prefixes : "${aws_s3_bucket.orders.arn}/${p}"]
  }

  # HeadObject, which the shrink guard uses to read the STORED ledger size
  # independently of what the run received.
  statement {
    sid       = "HeadLedger"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.orders.arn}/state/event_log.jsonl"]
  }

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.lambda.arn}:*"]
  }

  # NOTE WHAT IS MISSING: no s3:DeleteObject, no s3:ListBucket, no wildcard on
  # the bucket, no PutObject on inbox/. The function cannot delete a
  # customer's order, cannot enumerate the bucket, and cannot write into its
  # own trigger prefix — which is the permission that would let a bug turn
  # into a billing loop.
}

resource "aws_iam_role_policy" "lambda" {
  name   = "${var.name}-lambda"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda.json
}

# Created explicitly, with a retention period. Lambda creates one implicitly on
# first invocation that never expires, and logs that never expire are the line
# on an AWS bill nobody can explain a year later.
resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = var.log_retention_days
}

# ── the function ─────────────────────────────────────────────────────────────

resource "aws_lambda_function" "price" {
  function_name = var.name
  role          = aws_iam_role.lambda.arn
  package_type  = "Image"
  image_uri     = local.image
  architectures = [var.architecture == "arm64" ? "arm64" : "x86_64"]

  # dbt + duckdb + a dbt build. Measured at about 60-90 seconds for a dozen
  # orders; 300 is room for the price book growing, not an estimate of need.
  timeout = var.timeout_seconds

  # Lambda gives CPU in proportion to memory, so more memory is often CHEAPER
  # for a CPU-bound job: it finishes proportionally faster and GB-seconds stay
  # roughly flat while wall-clock drops. 2048 MB is a little over one vCPU.
  memory_size = var.memory_mb

  # duckdb and dbt want real files, and /tmp is the only writable filesystem.
  ephemeral_storage {
    size = var.tmp_mb
  }

  # THE IMPORTANT ONE. The event log is read-modify-write: two concurrent
  # invocations would each write a version missing the other's orders. One at
  # a time makes that impossible, and at this volume costs nothing. It also
  # caps the blast radius of a runaway trigger.
  reserved_concurrent_executions = 1

  environment {
    variables = {
      ORDERS_BUCKET   = aws_s3_bucket.orders.id
      RUN_DBT         = var.run_dbt ? "true" : "false"
      MAX_INPUT_BYTES = tostring(var.max_input_bytes)
    }
  }

  depends_on = [
    aws_iam_role_policy.lambda,
    aws_cloudwatch_log_group.lambda,
  ]
}

# A failure that survives its retries goes here rather than vanishing. Without
# it, a poison object produces three CloudWatch errors and then nothing at all.
resource "aws_sqs_queue" "dlq" {
  name                      = "${var.name}-dlq"
  message_retention_seconds = 1209600 # 14 days, the maximum
  sqs_managed_sse_enabled   = true
}

resource "aws_lambda_function_event_invoke_config" "price" {
  function_name          = aws_lambda_function.price.function_name
  maximum_retry_attempts = 2
  destination_config {
    on_failure {
      destination = aws_sqs_queue.dlq.arn
    }
  }
}

data "aws_iam_policy_document" "dlq_send" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.dlq.arn]
  }
}

resource "aws_iam_role_policy" "dlq" {
  name   = "${var.name}-dlq"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.dlq_send.json
}

# ── the trigger ──────────────────────────────────────────────────────────────

resource "aws_lambda_permission" "from_s3" {
  statement_id   = "AllowExecutionFromS3"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.price.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.orders.arn
  source_account = data.aws_caller_identity.me.account_id
}

resource "aws_s3_bucket_notification" "inbox" {
  bucket = aws_s3_bucket.orders.id

  # Scoped to inbox/, which is what stops the expensive loop: the Lambda writes
  # to results/ and state/ in this same bucket, and a notification on the whole
  # bucket would have it trigger itself. The handler checks the prefix in code
  # as well — one of the two is a line in a file somebody could edit.
  #
  # NO SUFFIX FILTER, on purpose. Filtering to .csv here looks tidier and is
  # worse: dropping an .xlsx would then produce absolutely nothing — no run, no
  # error, no note — and she would sit waiting for a download that was never
  # going to arrive. Letting the event through means the handler can quarantine
  # it with "export it as CSV", which is a sentence she can act on.
  lambda_function {
    lambda_function_arn = aws_lambda_function.price.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "inbox/"
  }

  depends_on = [aws_lambda_permission.from_s3]
}

# ── knowing when it breaks ───────────────────────────────────────────────────

resource "aws_cloudwatch_metric_alarm" "errors" {
  alarm_name          = "${var.name}-errors"
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  evaluation_periods  = 1
  period              = 300
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  statistic           = "Sum"
  treat_missing_data  = "notBreaching"
  dimensions          = { FunctionName = aws_lambda_function.price.function_name }
  alarm_description   = "A spreadsheet failed to price. Check the Lambda log."
  alarm_actions       = var.alarm_topic_arn == "" ? [] : [var.alarm_topic_arn]
}

# A drop that produces no result is silent otherwise: she uploads a file, waits
# for a download that never appears, and nothing anywhere says why.
resource "aws_cloudwatch_metric_alarm" "dlq" {
  alarm_name          = "${var.name}-dlq-not-empty"
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  evaluation_periods  = 1
  period              = 300
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  statistic           = "Maximum"
  treat_missing_data  = "notBreaching"
  dimensions          = { QueueName = aws_sqs_queue.dlq.name }
  alarm_description   = "A drop failed every retry and gave up."
  alarm_actions       = var.alarm_topic_arn == "" ? [] : [var.alarm_topic_arn]
}
