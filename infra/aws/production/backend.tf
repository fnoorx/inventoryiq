terraform {
  backend "s3" {
    key          = "production/terraform.tfstate"
    region       = "ca-central-1"
    encrypt      = true
    use_lockfile = true
  }
}
