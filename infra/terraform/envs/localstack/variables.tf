variable "region" {
  type    = string
  default = "us-east-1"
}

variable "project" {
  type    = string
  default = "selfheal"
}

variable "localstack_endpoint" {
  description = "Endpoint do LocalStack visto pelo Terraform (da sua máquina)."
  type        = string
  default     = "http://localhost:4566"
}

variable "lambda_aws_endpoint_url" {
  description = "Endpoint do LocalStack visto de DENTRO do container da Lambda (rede do compose)."
  type        = string
  default     = "http://localstack:4566"
}

variable "lambda_package_dir" {
  description = "Saída de `make build-lambda`."
  type        = string
  default     = "../../../../services/ingest_lambda/build/package"
}

variable "api_key" {
  description = "API key de desenvolvimento (NÃO use em AWS real)."
  type        = string
  sensitive   = true
  default     = "selfheal-local-dev-key"
}
