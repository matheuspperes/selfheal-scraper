locals {
  tags = {
    Project     = var.project
    Environment = var.environment
    ManagedBy   = "terraform"
  }
}

module "queue" {
  source = "../../modules/queue"
  name   = "${var.project}-jobs"
}

module "storage" {
  source       = "../../modules/storage"
  name_prefix  = var.project
  billing_mode = var.dynamodb_billing_mode
}

resource "random_password" "api_key" {
  length  = 40
  special = false
}

# SecureString padrão (chave aws/ssm gerenciada pela AWS: sem custo de KMS).
resource "aws_ssm_parameter" "api_key" {
  name  = "/${var.project}/${var.environment}/api-key"
  type  = "SecureString"
  value = random_password.api_key.result
}

module "ingest_lambda" {
  source = "../../modules/ingest_lambda"

  function_name                  = "${var.project}-ingest"
  source_dir                     = var.lambda_package_dir
  jobs_table_name                = module.storage.jobs_table_name
  jobs_table_arn                 = module.storage.jobs_table_arn
  queue_url                      = module.queue.queue_url
  queue_arn                      = module.queue.queue_arn
  api_key_ssm_parameter_name     = aws_ssm_parameter.api_key.name
  api_key_ssm_parameter_arn      = aws_ssm_parameter.api_key.arn
  reserved_concurrent_executions = var.lambda_reserved_concurrency
}

# Desde out/2025, Function URLs novas exigem também lambda:InvokeFunction (restrita a chamadas via URL).
# Fica aqui, e não no módulo, porque o atributo invoked_via_function_url só existe no provider 6.x.
resource "aws_lambda_permission" "invoke_function" {
  statement_id             = "AllowInvokeViaFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = module.ingest_lambda.function_name
  principal                = "*"
  invoked_via_function_url = true
}

module "observability" {
  source      = "../../modules/observability"
  name_prefix = var.project
  dlq_name    = module.queue.dlq_name
  alarm_email = var.alert_email
}

resource "aws_budgets_budget" "monthly" {
  name         = "${var.project}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}
