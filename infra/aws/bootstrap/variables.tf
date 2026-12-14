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
  description = "AWS account ID used in the state bucket name."
  type        = string
}

variable "state_bucket_prefix" {
  description = "Stable prefix preserving the existing Terraform state bucket name."
  type        = string
  default     = "inventoryiq-terraform-state"
}
