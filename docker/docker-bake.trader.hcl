variable "ATI_SHARED_SDK_DIR" {
  default = "../ati-shared-sdk"
}

variable "ATI_TRADER_SOURCE_TAG" {
  default = "local"
}

group "default" {
  targets = ["backend", "broker-runner-service", "account-service", "orders-service",
    "market-data-service", "risk-service", "strategy-spec-service", "audit-service",
    "screeners-service", "frontend"]
}

target "base" {
  context = "."
  dockerfile = "docker/Dockerfile.base"
}

target "_service" {
  context = "."
  args = {
    BASE_IMAGE = "ati-trader-base"
  }
  contexts = {
    ati-trader-base = "target:base"
    ati_shared_sdk = ATI_SHARED_SDK_DIR
  }
}

target "backend" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile"
  args = {
    APP_VERSION = ATI_TRADER_SOURCE_TAG
  }
  tags = ["ghcr.io/winglight/algo-trader/backend:${ATI_TRADER_SOURCE_TAG}"]
}

target "broker-runner-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.broker_runner"
  tags = ["ghcr.io/winglight/algo-trader/broker-runner-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "account-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.account"
  tags = ["ghcr.io/winglight/algo-trader/account-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "orders-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.orders"
  tags = ["ghcr.io/winglight/algo-trader/orders-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "market-data-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.market_data"
  tags = ["ghcr.io/winglight/algo-trader/market-data-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "risk-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.risk"
  tags = ["ghcr.io/winglight/algo-trader/risk-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "strategy-spec-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.strategy-spec-service"
  tags = ["ghcr.io/winglight/algo-trader/strategy-spec-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "audit-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.audit-service"
  tags = ["ghcr.io/winglight/algo-trader/audit-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "screeners-service" {
  inherits = ["_service"]
  dockerfile = "docker/Dockerfile.screeners"
  tags = ["ghcr.io/winglight/algo-trader/screeners-service:${ATI_TRADER_SOURCE_TAG}"]
}

target "frontend" {
  context = "."
  dockerfile = "docker/Dockerfile.frontend"
  args = {
    APP_VERSION = ATI_TRADER_SOURCE_TAG
    VITE_ALLOW_ANONYMOUS_ACCESS = "false"
    VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED = "false"
    VITE_OPTIONS_UI_ENABLED = "false"
    VITE_PLATFORM_URL = "https://ati.broyustudio.com"
    VITE_RESEARCH_URL = "https://ati-studio.broyustudio.com"
  }
  tags = ["ghcr.io/winglight/algo-trader/frontend:${ATI_TRADER_SOURCE_TAG}"]
}
