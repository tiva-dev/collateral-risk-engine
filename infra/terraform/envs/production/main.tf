terraform {
  required_version = ">= 1.6"
  backend "gcs" {
    bucket = "tiva-cri-ops-cda9-tfstate-production"
    prefix = "cri/production"
  }
}

provider "google" {
  project               = "tiva-cri-prd-cda9"
  region                = var.region
  user_project_override = true
  billing_project       = "tiva-cri-prd-cda9"
}

provider "google-beta" {
  project               = "tiva-cri-prd-cda9"
  region                = var.region
  user_project_override = true
  billing_project       = "tiva-cri-prd-cda9"
}

variable "region" {
  type    = string
  default = "europe-west1"
}

module "cri" {
  source          = "../../modules/cri-environment"
  environment     = "production"
  project_id      = "tiva-cri-prd-cda9"
  ops_project_id  = "tiva-cri-ops-cda9"
  region          = var.region
  billing_account = "01BDBE-D3BDA3-260FCB"
  wif_pool_name   = var.wif_pool_name
  alert_emails    = ["gilchrist.e@tivafinance.com"]

  # Production sizing: dedicated vCPUs, regional high availability, 30 backups.
  # Founder approved the production spend (about USD 300/month) on 13 Dec 2026.
  monthly_budget_usd       = 600
  db_tier                  = "db-custom-2-7680"
  db_availability          = "REGIONAL"
  db_disk_gb               = 50
  db_backup_retention_days = 30
  db_deletion_protection   = true
  api_min_instances        = 1
  api_max_instances        = 10
  worker_max_instances     = 4
  schedules_enabled        = true
  # Advisory until legal and compliance approve (founder rule, 11 Dec 2026): no lending
  # decisions and no automatic sales in production.
  lending_permitted   = false
  execution_permitted = false
  # The live watcher is how Lombard works (founder, 11 Dec 2026).
  live_watcher_enabled = true
  # Lombard Markets main networks wait for the audit and legal view: no test-network keys here.
  markets_testnet_keys_enabled = false
  # No institutional data to an external AI provider without contractual and privacy arrangements.
  analyst_llm_enabled = false
  # Staff sign-in: the same OAuth web client as staging (Internal audience, ID-token flow, no secret);
  # its authorised origins must include the production addresses.
  console_google_client_id = "792931274300-uul8sb01lrp9fqoq7fd3gvge834n6ep2.apps.googleusercontent.com"
  console_allowed_emails   = ["gilchrist.e@tivafinance.com"]
  watchlist = [
    "NASDAQ:TSLA:USD:LISTED_EQUITY", "NASDAQ:NVDA:USD:LISTED_EQUITY", "NASDAQ:AAPL:USD:LISTED_EQUITY",
    "NYSE:SPY:USD:ETF", "NASDAQ:QQQ:USD:ETF",
    "NGX:MTNN:NGN:LISTED_EQUITY", "NGX:ZENITHBANK:NGN:LISTED_EQUITY", "NGX:GTCO:NGN:LISTED_EQUITY",
    "NGX:DANGCEM:NGN:LISTED_EQUITY", "NGX:AIRTELAFRI:NGN:LISTED_EQUITY",
  ]
}

variable "wif_pool_name" {
  type = string
}

output "api_url" { value = module.cri.api_url }
output "worker_url" { value = module.cri.worker_url }
output "deployer_service_account" { value = module.cri.deployer_service_account }
output "image_repository" { value = module.cri.image_repository }
