variable "name_prefix" {
  description = "Prefixo das tabelas (ex.: selfheal -> selfheal-jobs, selfheal-selectors)."
  type        = string
}

variable "billing_mode" {
  description = "PAY_PER_REQUEST (sem planejamento de capacidade) ou PROVISIONED (cabe no Always Free: 25 RCU/WCU no total da conta)."
  type        = string
  default     = "PAY_PER_REQUEST"

  validation {
    condition     = contains(["PAY_PER_REQUEST", "PROVISIONED"], var.billing_mode)
    error_message = "billing_mode deve ser PAY_PER_REQUEST ou PROVISIONED."
  }
}

variable "read_capacity" {
  description = "RCU por tabela quando billing_mode = PROVISIONED."
  type        = number
  default     = 5
}

variable "write_capacity" {
  description = "WCU por tabela quando billing_mode = PROVISIONED."
  type        = number
  default     = 5
}

variable "enable_ttl" {
  description = "Habilita o TTL (atributo `ttl`, epoch em segundos) na tabela jobs: expira eventos e chaves de idempotência."
  type        = bool
  default     = true
}

variable "tags" {
  description = "Tags adicionais."
  type        = map(string)
  default     = {}
}
