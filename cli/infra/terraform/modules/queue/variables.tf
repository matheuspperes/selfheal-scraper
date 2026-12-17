variable "name" {
  description = "Nome da fila principal; a DLQ recebe o sufixo -dlq."
  type        = string
}

variable "max_receive_count" {
  description = "Recebimentos antes de a mensagem ir para a DLQ."
  type        = number
  default     = 3

  validation {
    condition     = var.max_receive_count >= 1 && var.max_receive_count <= 1000
    error_message = "max_receive_count deve estar entre 1 e 1000."
  }
}

variable "visibility_timeout_seconds" {
  description = "Tempo que uma mensagem fica invisível após ser recebida."
  type        = number
  default     = 120
}

variable "receive_wait_time_seconds" {
  description = "Long polling padrão da fila (0-20)."
  type        = number
  default     = 20

  validation {
    condition     = var.receive_wait_time_seconds >= 0 && var.receive_wait_time_seconds <= 20
    error_message = "receive_wait_time_seconds deve estar entre 0 e 20."
  }
}

variable "message_retention_seconds" {
  description = "Retenção na fila principal (padrão 4 dias)."
  type        = number
  default     = 345600
}

variable "dlq_retention_seconds" {
  description = "Retenção na DLQ (padrão 14 dias, o máximo do SQS)."
  type        = number
  default     = 1209600
}

variable "tags" {
  description = "Tags adicionais."
  type        = map(string)
  default     = {}
}
