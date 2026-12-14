// Optional home-PC catalogue check bridge. Separate from Seller View queues.
// Both queues and the worker identity are absent while the flag is off.
resource "aws_sqs_queue" "phone_catalogue_request" {
  count = var.phone_catalogue_bridge_enabled ? 1 : 0

  name                       = "${var.project}-phone-catalogue-request"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 3600
  visibility_timeout_seconds = 600
  receive_wait_time_seconds  = 20
  max_message_size           = 4096
}

resource "aws_sqs_queue" "phone_catalogue_result" {
  count = var.phone_catalogue_bridge_enabled ? 1 : 0

  name                       = "${var.project}-phone-catalogue-result"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 3600
  visibility_timeout_seconds = 60
  receive_wait_time_seconds  = 20
  max_message_size           = 4096
}

resource "aws_iam_role_policy" "phone_catalogue" {
  count = var.phone_app_enabled && var.phone_catalogue_bridge_enabled ? 1 : 0

  name = "phone-catalogue-queue"
  role = aws_iam_role.ecs_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [aws_sqs_queue.phone_catalogue_request[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
        Resource = [aws_sqs_queue.phone_catalogue_result[0].arn]
      },
    ]
  })
}

// No access key or password is created by Terraform. The worker cannot
// change StockX tokens, listings, S3, the Sheet, or the inventory database.
resource "aws_iam_user" "phone_catalogue_worker" {
  count = var.phone_catalogue_bridge_enabled ? 1 : 0

  name = "${var.project}-catalogue-worker"
}

resource "aws_iam_user_policy" "phone_catalogue_worker" {
  count = var.phone_catalogue_bridge_enabled ? 1 : 0

  name = "phone-catalogue-read-and-queues"
  user = aws_iam_user.phone_catalogue_worker[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
        Resource = [aws_sqs_queue.phone_catalogue_request[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = [aws_sqs_queue.phone_catalogue_result[0].arn]
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = [aws_secretsmanager_secret.stockx_tokens.arn]
      },
    ]
  })
}

output "phone_catalogue_request_queue_url" {
  value       = var.phone_catalogue_bridge_enabled ? aws_sqs_queue.phone_catalogue_request[0].url : null
  description = "Request queue URL for the optional home catalogue worker."
}

output "phone_catalogue_result_queue_url" {
  value       = var.phone_catalogue_bridge_enabled ? aws_sqs_queue.phone_catalogue_result[0].url : null
  description = "Result queue URL for the optional home catalogue worker."
}
