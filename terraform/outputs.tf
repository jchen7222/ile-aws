output "bucket" {
  description = "Drop a CSV in inbox/, read the result from results/."
  value       = aws_s3_bucket.orders.id
}

output "drop_command" {
  description = "The whole user interface, for now."
  value       = "aws s3 cp orders.csv s3://${aws_s3_bucket.orders.id}/inbox/"
}

output "fetch_latest_command" {
  description = "Download the newest priced sheet."
  value = join(" ", [
    "aws s3 ls s3://${aws_s3_bucket.orders.id}/results/ | sort | tail -1",
    "&& aws s3 cp \"s3://${aws_s3_bucket.orders.id}/results/$(aws s3 ls",
    "s3://${aws_s3_bucket.orders.id}/results/ | sort | tail -1 | awk '{print $4}')\" .",
  ])
}

output "logs_command" {
  description = "Follow a run as it happens."
  value       = "aws logs tail ${aws_cloudwatch_log_group.lambda.name} --follow"
}

output "function_name" {
  value = aws_lambda_function.price.function_name
}

output "dlq_url" {
  description = "Where a drop goes when every retry failed."
  value       = aws_sqs_queue.dlq.url
}

output "ledger_key" {
  description = "The append-only event log. Versioned, and the Lambda cannot delete it."
  value       = "s3://${aws_s3_bucket.orders.id}/state/event_log.jsonl"
}
