variable "image_tag" {
  description = "Immutable image tag published to ECR."
  type        = string
  default     = "deployment-pending"
}

variable "bot_enabled" {
  description = "Enable only after the database transfer and verification."
  type        = bool
  default     = false
}

variable "repricer_live_enabled" {
  description = "Allow scheduled StockX repricer price decreases."
  type        = bool
  default     = false
}

resource "aws_ecr_repository" "bot" {
  name                 = var.project
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_cloudwatch_log_group" "bot" {
  name              = "/ecs/${var.project}-production"
  retention_in_days = 30
}

resource "aws_ecs_cluster" "main" {
  name = "${var.project}-production"
}

resource "aws_ecs_task_definition" "bot" {
  family                   = "${var.project}-production"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn
  skip_destroy             = true

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([merge({
    name      = "bot"
    image     = "${aws_ecr_repository.bot.repository_url}:${var.image_tag}"
    essential = true
    # The standalone app may be mid-write in a job; give it the Fargate maximum.
    stopTimeout = 120
    environment = concat([
      { name = "CREDENTIALS_BACKEND", value = "aws" },
      { name = "REPRICER_LIVE_ENABLED", value = var.repricer_live_enabled ? "1" : "0" },
      { name = "AWS_REGION", value = var.aws_region },
      { name = "APPLICATION_SECRET_ARN", value = aws_secretsmanager_secret.application.arn },
      { name = "STOCKX_TOKEN_SECRET_ARN", value = aws_secretsmanager_secret.stockx_tokens.arn },
      { name = "DATABASE_SECRET_ARN", value = aws_db_instance.main.master_user_secret[0].secret_arn },
      { name = "DATABASE_HOST", value = aws_db_instance.main.address },
      { name = "DATABASE_NAME", value = aws_db_instance.main.db_name },
      { name = "DEPLOYMENT_BUCKET", value = aws_s3_bucket.deployment.id },
      ], var.phone_app_enabled ? [
      { name = "PHONE_APP_ENABLED", value = "1" },
      { name = "PHONE_PUBLIC_ORIGIN", value = aws_apigatewayv2_api.phone[0].api_endpoint },
      { name = "PHONE_COGNITO_ISSUER", value = "https://cognito-idp.${var.aws_region}.amazonaws.com/${aws_cognito_user_pool.phone[0].id}" },
      { name = "PHONE_COGNITO_CLIENT_ID", value = aws_cognito_user_pool_client.phone[0].id },
      { name = "PHONE_ALLOWED_EMAILS", value = jsonencode(var.phone_allowed_emails) },
      { name = "PHONE_SESSION_SECRET_ARN", value = aws_secretsmanager_secret.phone_session[0].arn },
      { name = "PHONE_FEED_ENABLED", value = var.phone_feed_enabled ? "1" : "0" },
      ] : [], var.phone_app_enabled && var.phone_market_bridge_enabled ? [
      { name = "PHONE_MARKET_REQUEST_QUEUE_URL", value = aws_sqs_queue.phone_market_request[0].url },
      { name = "PHONE_MARKET_RESULT_QUEUE_URL", value = aws_sqs_queue.phone_market_result[0].url },
      ] : [], var.phone_app_enabled && var.phone_catalogue_bridge_enabled ? [
      { name = "PHONE_CATALOGUE_REQUEST_QUEUE_URL", value = aws_sqs_queue.phone_catalogue_request[0].url },
      { name = "PHONE_CATALOGUE_RESULT_QUEUE_URL", value = aws_sqs_queue.phone_catalogue_result[0].url },
      ] : [], var.phone_app_enabled && var.phone_feed_trigger_enabled ? [
      { name = "PHONE_FEED_REQUEST_QUEUE_URL", value = aws_sqs_queue.phone_feed_request[0].url },
      { name = "PHONE_FEED_RESULT_QUEUE_URL", value = aws_sqs_queue.phone_feed_result[0].url },
      ] : [], var.inventoryiq_standalone ? [
      { name = "INVENTORYIQ_RUNTIME", value = "standalone" },
      { name = "INVENTORYIQ_JOBS_ENABLED", value = "1" },
      { name = "INVENTORYIQ_JOBS_SCOPE", value = "production_prepared" },
      { name = "INVENTORYIQ_HANDOFF_JSON", value = var.inventoryiq_handoff_json },
      ] : [], var.inventoryiq_standalone && var.inventoryiq_push_enabled ? [
      { name = "INVENTORYIQ_PUSH_ENABLED", value = "1" },
      { name = "INVENTORYIQ_PUSH_SCOPE", value = "production_prepared" },
      { name = "INVENTORYIQ_PUSH_PUBLIC_KEY", value = var.inventoryiq_push_public_key },
      { name = "INVENTORYIQ_PUSH_CONTACT", value = var.inventoryiq_push_contact },
      { name = "INVENTORYIQ_PUSH_SECRET_ARN", value = aws_secretsmanager_secret.inventoryiq_push[0].arn },
    ] : [])
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.bot.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "ecs"
      }
    }
    }, var.phone_app_enabled ? {
    portMappings = [{ containerPort = 8080, hostPort = 8080, protocol = "tcp" }]
  } : {})])

  lifecycle {
    create_before_destroy = true

    precondition {
      condition     = !var.bot_enabled || var.inventoryiq_standalone
      error_message = "The service can run only with the explicitly enabled standalone app."
    }
    precondition {
      condition     = !var.phone_app_enabled || (var.phone_gateway_enabled && length(var.phone_allowed_emails) > 0)
      error_message = "Enable the phone app only with its private gateway and approved email allowlist."
    }
    precondition {
      condition     = !var.inventoryiq_standalone || (var.phone_app_enabled && length(trimspace(var.inventoryiq_handoff_json)) > 0)
      error_message = "The standalone app needs the phone app and the reviewed handoff JSON."
    }
    precondition {
      condition     = !var.inventoryiq_push_enabled || (var.inventoryiq_standalone && length(var.inventoryiq_push_public_key) > 0 && startswith(var.inventoryiq_push_contact, "mailto:"))
      error_message = "Alerts need the standalone app, the VAPID public key and a mailto: contact."
    }
  }
}

resource "aws_ecs_service" "bot" {
  name                               = var.project
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.bot.arn
  desired_count                      = var.bot_enabled ? 1 : 0
  launch_type                        = "FARGATE"
  platform_version                   = "1.4.0"
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  deployment_circuit_breaker {
    enable = true
    # A failed rollout must not restart the previous writer against a newer schema.
    rollback = false
  }
  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.ecs.id]
    assign_public_ip = true
  }
  dynamic "service_registries" {
    for_each = var.phone_app_enabled ? [1] : []
    content {
      registry_arn   = aws_service_discovery_service.phone[0].arn
      container_name = "bot"
      container_port = 8080
    }
  }
  depends_on = [aws_iam_role_policy_attachment.ecs_execution, aws_iam_role_policy.task_secrets,
    aws_iam_role_policy.phone_session, aws_iam_role_policy.phone_market, aws_iam_role_policy.phone_catalogue,
  aws_iam_role_policy.phone_feed_trigger, aws_iam_role_policy.inventoryiq_push]
}

output "ecr_repository_url" { value = aws_ecr_repository.bot.repository_url }
output "ecs_cluster_name" { value = aws_ecs_cluster.main.name }
output "ecs_service_name" { value = aws_ecs_service.bot.name }
output "ecs_task_definition_arn" { value = aws_ecs_task_definition.bot.arn }
output "deployment_bucket" { value = aws_s3_bucket.deployment.id }
