terraform {
  required_version = ">= 1.6"
  backend "gcs" {
    bucket = "tiva-cri-ops-cda9-tfstate-staging"
    prefix = "cri/staging"
  }
}

provider "google" {
  project               = "tiva-cri-stg-cda9"
  region                = var.region
  user_project_override = true
  billing_project       = "tiva-cri-stg-cda9"
}

provider "google-beta" {
  project               = "tiva-cri-stg-cda9"
  region                = var.region
  user_project_override = true
  billing_project       = "tiva-cri-stg-cda9"
}

variable "region" {
  type    = string
  default = "europe-west1"
}

module "cri" {
  source          = "../../modules/cri-environment"
  environment     = "staging"
  project_id      = "tiva-cri-stg-cda9"
  ops_project_id  = "tiva-cri-ops-cda9"
  region          = var.region
  billing_account = "01BDBE-D3BDA3-260FCB"
  wif_pool_name   = var.wif_pool_name
  alert_emails    = ["gilchrist.e@tivafinance.com"]

  monthly_budget_usd           = 180 # with the second always-on service (founder, 26 Dec 2026)
  live_watcher_enabled         = true # founder, 11 Dec 2026: the live watcher is how Lombard works
  markets_testnet_keys_enabled = true # founder, 11 Dec 2026: test-network deployer wallet approved
  markets_split_keys           = true # founder, 26 Dec 2026: prices, sales and signing apart (about USD 50 a month)
  markets_kms_signer           = true # founder, 26 Dec 2026: the approval key in Google's hardware (up to USD 2.50 a month)
  wallets_testnet_keys_enabled = true # founder, 26 Dec 2026: test-only keys for the Tiva wallets
  db_tier                      = "db-g1-small"
  db_backup_retention_days     = 7
  db_deletion_protection       = true
  api_max_instances            = 3
  worker_max_instances         = 2
  schedules_enabled            = true
  # Staging rotation 1: 27 Nov 2026, after hardening Stage 2 (old shared Terraform identity
  # could read these values from state).
  db_credential_rotation = "2026-11-27"
  # Zero-downtime rotation (F49): second application login; active login a or b.
  db_app_b_rotation   = "2026-12-01"
  active_app_user     = "b"
  analyst_llm_enabled = true
  # Control Centre Google sign-in (OAuth client "CRI Control Centre (staging)", Internal audience).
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
