variable "name_prefix" {
  type = string
}

variable "dlq_name" {
  description = "Nome (não URL) da DLQ monitorada."
  type        = string
}

variable "alarm_email" {
  description = "E-mail para notificação (SNS). Vazio = alarme sem notificação."
  type        = string
  default     = ""
}

variable "tags" {
  type    = map(string)
  default = {}
}

variable "enable_dlq_alarm" {
  description = "Cria o alarme CloudWatch da DLQ. Desligue no LocalStack (a emulação de alarmes trava o apply)."
  type        = bool
  default     = true
}
