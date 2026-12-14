// Optional "Run FEED scan" trigger bridge. Prepared only: nothing here has been
// planned or applied. Separate from the FEED snapshot uploader (phone_feed_enabled)
// and from the market and catalogue queues. Both queues and the PC identity are
// absent while phone_feed_trigger_enabled is false.
//
// A start request lives 30 seconds (the PC refuses anything older), so the
// request queue keeps messages for the SQS minimum of 60 seconds. Result and
// progress messages are only useful briefly; 15 minutes covers a restart.
resource "aws_sqs_queue" "phone_feed_request" {
  count = var.phone_feed_trigger_enabled ? 1 : 0

  name                       = "${var.project}-phone-feed-request"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 60
  visibility_timeout_seconds = 60
  receive_wait_time_seconds  = 20
  max_message_size           = 4096
}

resource "aws_sqs_queue" "phone_feed_result" {
  count = var.phone_feed_trigger_enabled ? 1 : 0

  name                       = "${var.project}-phone-feed-result"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 900
  visibility_timeout_seconds = 30
  receive_wait_time_seconds  = 20
  max_message_size           = 4096
}

// The app may send start requests and read/delete results. It cannot read
// requests or send results.
resource "aws_iam_role_policy" "phone_feed_trigger" {
  count = var.phone_app_enabled && var.phone_feed_trigger_enabled ? 1 : 0

  name = "phone-feed-trigger-queue"
  role = aws_iam_role.ecs_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [aws_sqs_queue.phone_feed_request[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
        Resource = [aws_sqs_queue.phone_feed_result[0].arn]
      },
    ]
  })
}

// No access key or password is created by Terraform. This identity can only
// move messages on the two FEED trigger queues: no S3, Secrets Manager, StockX,
// Sheet or database access. Publishing the scraped pair uses the separate
// feed-uploader identity.
resource "aws_iam_user" "phone_feed_trigger_worker" {
  count = var.phone_feed_trigger_enabled ? 1 : 0

  name = "${var.project}-feed-trigger-worker"
}

resource "aws_iam_user_policy" "phone_feed_trigger_worker" {
  count = var.phone_feed_trigger_enabled ? 1 : 0

  name = "phone-feed-trigger-queues"
  user = aws_iam_user.phone_feed_trigger_worker[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
        Resource = [aws_sqs_queue.phone_feed_request[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [aws_sqs_queue.phone_feed_result[0].arn]
      },
    ]
  })
}

output "phone_feed_request_queue_url" {
  value       = var.phone_feed_trigger_enabled ? aws_sqs_queue.phone_feed_request[0].url : null
  description = "Request queue URL for the optional home-PC FEED scan worker."
}

output "phone_feed_result_queue_url" {
  value       = var.phone_feed_trigger_enabled ? aws_sqs_queue.phone_feed_result[0].url : null
  description = "Result queue URL for the optional home-PC FEED scan worker."
}
