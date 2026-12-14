// Optional, request-based handoff to the existing home PC. No AWS browser task.
resource "aws_sqs_queue" "phone_market_request" {
  count = var.phone_market_bridge_enabled ? 1 : 0

  name                       = "${var.project}-phone-market-request"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 300
  visibility_timeout_seconds = 60
  receive_wait_time_seconds  = 20
  max_message_size           = 262144
}

resource "aws_sqs_queue" "phone_market_result" {
  count = var.phone_market_bridge_enabled ? 1 : 0

  name                       = "${var.project}-phone-market-result"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 300
  visibility_timeout_seconds = 60
  receive_wait_time_seconds  = 20
  max_message_size           = 262144
}

resource "aws_iam_role_policy" "phone_market" {
  count = var.phone_app_enabled && var.phone_market_bridge_enabled ? 1 : 0

  name = "phone-market-queue"
  role = aws_iam_role.ecs_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [aws_sqs_queue.phone_market_request[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
        Resource = [aws_sqs_queue.phone_market_result[0].arn]
      },
    ]
  })
}

// Keep marketplace requests separate from FEED object writes. Neither user
// receives an access key through Terraform/state.
resource "aws_iam_user" "phone_market_worker" {
  count = var.phone_market_bridge_enabled ? 1 : 0

  name = "${var.project}-market-worker"
}

resource "aws_iam_user_policy" "phone_market_worker" {
  count = var.phone_market_bridge_enabled ? 1 : 0

  name = "phone-market-queues"
  user = aws_iam_user.phone_market_worker[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
        Resource = [aws_sqs_queue.phone_market_request[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [aws_sqs_queue.phone_market_result[0].arn]
      },
    ]
  })
}

resource "aws_iam_user" "phone_feed_uploader" {
  count = var.phone_feed_enabled ? 1 : 0

  name = "${var.project}-feed-uploader"
}

resource "aws_iam_user_policy" "phone_feed_uploader" {
  count = var.phone_feed_enabled ? 1 : 0

  name = "phone-feed-upload"
  user = aws_iam_user.phone_feed_uploader[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:PutObject"]
      Resource = [
        "${aws_s3_bucket.deployment.arn}/feed/versions/*/catalogue_snapshot.json",
        "${aws_s3_bucket.deployment.arn}/feed/versions/*/new_products.json",
        "${aws_s3_bucket.deployment.arn}/feed/latest.json",
      ]
      Condition = { StringEquals = { "s3:x-amz-server-side-encryption" = "AES256" } }
    }]
  })
}

output "phone_market_request_queue_url" {
  value       = var.phone_market_bridge_enabled ? aws_sqs_queue.phone_market_request[0].url : null
  description = "Request queue URL for the restricted home market worker."
}

output "phone_market_result_queue_url" {
  value       = var.phone_market_bridge_enabled ? aws_sqs_queue.phone_market_result[0].url : null
  description = "Result queue URL for the restricted home market worker."
}
