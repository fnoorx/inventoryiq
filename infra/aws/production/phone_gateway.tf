// Disabled by default. HTTP API + Cloud Map reaches the existing single ECS task
// without a continuously billed ALB or a second bot process.
resource "aws_service_discovery_private_dns_namespace" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  name = "phone.${var.project}.internal"
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  name = "app"
  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.phone[0].id
    routing_policy = "MULTIVALUE"
    dns_records {
      ttl  = 10
      type = "SRV"
    }
  }
}

resource "aws_security_group" "phone_vpc_link" {
  count = var.phone_gateway_enabled ? 1 : 0

  name        = "${var.project}-phone-vpc-link"
  description = "Private API Gateway link to the existing bot task."
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_egress_rule" "phone_to_ecs" {
  count = var.phone_gateway_enabled ? 1 : 0

  security_group_id            = aws_security_group.phone_vpc_link[0].id
  referenced_security_group_id = aws_security_group.ecs.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

resource "aws_vpc_security_group_ingress_rule" "phone_from_gateway" {
  count = var.phone_app_enabled ? 1 : 0

  security_group_id            = aws_security_group.ecs.id
  referenced_security_group_id = aws_security_group.phone_vpc_link[0].id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

resource "aws_apigatewayv2_vpc_link" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  name               = "${var.project}-phone"
  security_group_ids = [aws_security_group.phone_vpc_link[0].id]
  subnet_ids         = aws_subnet.public[*].id
}

resource "aws_apigatewayv2_api" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  name          = "${var.project}-phone"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  api_id                 = aws_apigatewayv2_api.phone[0].id
  integration_type       = "HTTP_PROXY"
  integration_method     = "ANY"
  integration_uri        = aws_service_discovery_service.phone[0].arn
  connection_type        = "VPC_LINK"
  connection_id          = aws_apigatewayv2_vpc_link.phone[0].id
  payload_format_version = "1.0"
  timeout_milliseconds   = 29000
}

resource "aws_apigatewayv2_route" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  api_id    = aws_apigatewayv2_api.phone[0].id
  route_key = "$default"
  target    = "integrations/${aws_apigatewayv2_integration.phone[0].id}"
}

resource "aws_apigatewayv2_stage" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  api_id      = aws_apigatewayv2_api.phone[0].id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    # A cold browser load fetches shared CSS, JavaScript modules and data in parallel.
    throttling_burst_limit = 100
    throttling_rate_limit  = 20
  }
}

resource "aws_cognito_user_pool" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  name                     = "${var.project}-phone"
  user_pool_tier           = "LITE"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  deletion_protection      = "ACTIVE"
  mfa_configuration        = "OPTIONAL"
  software_token_mfa_configuration {
    enabled = true
  }

  admin_create_user_config {
    allow_admin_create_user_only = true
  }
}

resource "aws_cognito_user_pool_client" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  name                                 = "${var.project}-phone"
  user_pool_id                         = aws_cognito_user_pool.phone[0].id
  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email"]
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = ["${aws_apigatewayv2_api.phone[0].api_endpoint}/auth/callback"]
  logout_urls                          = ["${aws_apigatewayv2_api.phone[0].api_endpoint}/signed-out"]
  prevent_user_existence_errors        = "ENABLED"
  enable_token_revocation              = true
}

resource "aws_cognito_user_pool_domain" "phone" {
  count = var.phone_gateway_enabled ? 1 : 0

  domain       = "${var.project}-${var.aws_account_id}"
  user_pool_id = aws_cognito_user_pool.phone[0].id
}

resource "aws_secretsmanager_secret" "phone_session" {
  count = var.phone_gateway_enabled ? 1 : 0

  name                    = "${var.project}/production/phone-session"
  description             = "Phone sign-in key populated separately; never stored in Terraform state."
  recovery_window_in_days = 30
}

resource "aws_iam_role_policy" "phone_session" {
  count = var.phone_app_enabled ? 1 : 0

  name = "phone-session-read"
  role = aws_iam_role.ecs_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [aws_secretsmanager_secret.phone_session[0].arn]
    }]
  })
}

resource "aws_secretsmanager_secret" "inventoryiq_push" {
  count = var.inventoryiq_push_enabled ? 1 : 0

  name                    = "${var.project}/production/inventoryiq-push"
  description             = "JSON {\"vapid_private_key\": PEM} populated separately; never stored in Terraform state."
  recovery_window_in_days = 30
}

resource "aws_iam_role_policy" "inventoryiq_push" {
  count = var.inventoryiq_push_enabled ? 1 : 0

  name = "inventoryiq-push-read"
  role = aws_iam_role.ecs_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [aws_secretsmanager_secret.inventoryiq_push[0].arn]
    }]
  })
}

output "phone_api_endpoint" {
  description = "AWS HTTPS origin for InventoryIQ; empty until the gateway is enabled."
  value       = var.phone_gateway_enabled ? aws_apigatewayv2_api.phone[0].api_endpoint : null
}

output "phone_cognito_domain" {
  description = "Cognito hosted sign-in domain prefix; empty until enabled."
  value       = var.phone_gateway_enabled ? aws_cognito_user_pool_domain.phone[0].domain : null
}
