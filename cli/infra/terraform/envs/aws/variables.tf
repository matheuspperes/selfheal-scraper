variable "region" {
  type    = string
  default = "us-east-1"
}

variable "project" {
  type    = string
  default = "selfheal"
}

variable "environment" {
  type    = string
  default = "demo"
}

variable "alert_email" {
  description = "E-mail que recebe os alertas do AWS Budget e do alarme da DLQ."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email deve ser um e-mail válido."
  }
}

variable "budget_limit_usd" {
  description = "Teto mensal do AWS Budget (alerta em 80% real e 100% previsto)."
  type        = number
  default     = 1
}

variable "dynamodb_billing_mode" {
  description = "PAY_PER_REQUEST (padrão) não é coberto pelo Always Free de capacidade; use PROVISIONED para ficar estritamente dentro dos 25 RCU/WCU gratuitos."
  type        = string
  default     = "PAY_PER_REQUEST"
}

variable "lambda_package_dir" {
  description = "Saída de `make build-lambda`."
  type        = string
  default     = "../../../../services/ingest_lambda/build/package"
}

variable "lambda_reserved_concurrency" {
  description = "Teto de concorrência da Lambda pública (null = sem reserva)."
  type        = number
  default     = null
}
