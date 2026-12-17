variable "function_name" {
  type = string
}

variable "source_dir" {
  description = "Diretório já montado do pacote (make build-lambda): app/, selfheal_contracts/ e dependências."
  type        = string
}

variable "jobs_table_name" {
  type = string
}

variable "jobs_table_arn" {
  type = string
}

variable "queue_url" {
  type = string
}

variable "queue_arn" {
  type = string
}

variable "api_key_ssm_parameter_name" {
  description = "Nome do parâmetro SSM (SecureString) com a API key."
  type        = string
}

variable "api_key_ssm_parameter_arn" {
  type = string
}

variable "event_ttl_days" {
  description = "Dias até expirar eventos gravados pela Lambda."
  type        = number
  default     = 14
}

variable "runtime" {
  type    = string
  default = "python3.12"
}

variable "architecture" {
  description = "x86_64 ou arm64; precisa casar com o pacote gerado por make build-lambda."
  type        = string
  default     = "x86_64"
}

variable "memory_size" {
  type    = number
  default = 256
}

variable "timeout_seconds" {
  type    = number
  default = 15
}

variable "log_retention_days" {
  type    = number
  default = 7
}

variable "reserved_concurrent_executions" {
  description = "Teto de concorrência (protege a cota gratuita contra abuso da URL pública). null = sem reserva; contas novas têm só 10 de concorrência total, então use com cuidado."
  type        = number
  default     = null
}

variable "extra_environment" {
  description = "Variáveis de ambiente adicionais (ex.: AWS_ENDPOINT_URL no LocalStack)."
  type        = map(string)
  default     = {}
}

variable "tags" {
  type    = map(string)
  default = {}
}
