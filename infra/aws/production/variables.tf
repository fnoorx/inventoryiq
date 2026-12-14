variable "aws_region" {
  description = "AWS region for the deployment."
  type        = string
  default     = "ca-central-1"
}

variable "project" {
  description = "Project name used in resource names and tags."
  type        = string
  default     = "inventory-iq"
}

variable "owner" {
  description = "Person responsible for the deployment."
  type        = string
  default     = "operator"
}

variable "aws_account_id" {
  description = "AWS account hosting the production deployment."
  type        = string
}

variable "vpc_cidr" {
  description = "Private IPv4 address range for the deployment VPC."
  type        = string
  default     = "10.42.0.0/16"
}

variable "availability_zones" {
  description = "Availability Zones used for public and database subnets."
  type        = list(string)
  default     = ["ca-central-1a", "ca-central-1b"]
}

variable "phone_gateway_enabled" {
  description = "Prepare the low-cost HTTP API and private ECS service discovery route. Does not enable the app listener."
  type        = bool
  default     = false
}

variable "phone_app_enabled" {
  description = "Enable the authenticated, read-only phone listener only after the schema and gateway review."
  type        = bool
  default     = false
}

variable "phone_market_bridge_enabled" {
  description = "Create the bounded SQS bridge for the optional local Chrome Seller View worker."
  type        = bool
  default     = false
}

variable "phone_catalogue_bridge_enabled" {
  description = "Prepare separate request/result queues and a restricted home-PC catalogue worker identity. No app or worker is started."
  type        = bool
  default     = false
}

variable "phone_feed_enabled" {
  description = "Prepare the separate FEED snapshot uploader, retention, and app read access."
  type        = bool
  default     = false
}

variable "phone_feed_trigger_enabled" {
  description = "Prepare separate request/result queues and a restricted home-PC identity for the app's Run FEED scan button. No app or worker is started."
  type        = bool
  default     = false
}

variable "phone_allowed_emails" {
  description = "Verified Cognito account emails allowed to use the phone app. Supply only in ignored operator configuration."
  type        = list(string)
  default     = []
}

variable "inventoryiq_standalone" {
  description = "Enable the explicitly reviewed standalone InventoryIQ runtime; see DEPLOYMENT.md cutover."
  type        = bool
  default     = false
}

variable "inventoryiq_handoff_json" {
  description = "Reviewed handoff JSON for the standalone app (old owner stopped, jobs, approvals). Required when inventoryiq_standalone is true. Not a secret."
  type        = string
  default     = ""
}

variable "inventoryiq_push_enabled" {
  description = "Device alerts from the standalone app. The VAPID private key goes into the inventoryiq-push secret separately."
  type        = bool
  default     = false
}

variable "inventoryiq_push_public_key" {
  description = "VAPID public key (base64url) matching the private key in the inventoryiq-push secret."
  type        = string
  default     = ""
}

variable "inventoryiq_push_contact" {
  description = "mailto: contact sent to the push service with each alert."
  type        = string
  default     = ""
}
