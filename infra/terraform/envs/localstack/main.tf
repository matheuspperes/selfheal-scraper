locals {
  tags = {
    Project     = var.project
    Environment = "localstack"
    ManagedBy   = "terraform"
  }
}

module "queue" {
  source = "../../modules/queue"
  name   = "${var.project}-jobs"
}

module "storage" {
  source      = "../../modules/storage"
  name_prefix = var.project
}

resource "aws_ssm_parameter" "api_key" {
  name  = "/${var.project}/localstack/api-key"
  type  = "SecureString"
  value = var.api_key
}

module "ingest_lambda" {
  source = "../../modules/ingest_lambda"

  function_name              = "${var.project}-ingest"
  source_dir                 = var.lambda_package_dir
  jobs_table_name            = module.storage.jobs_table_name
  jobs_table_arn             = module.storage.jobs_table_arn
  queue_url                  = module.queue.queue_url
  queue_arn                  = module.queue.queue_arn
  api_key_ssm_parameter_name = aws_ssm_parameter.api_key.name
  api_key_ssm_parameter_arn  = aws_ssm_parameter.api_key.arn

  # boto3 inside the Lambda must point to LocalStack via the compose network.
  extra_environment = {
    AWS_ENDPOINT_URL = var.lambda_aws_endpoint_url
  }
}

module "observability" {
  source      = "../../modules/observability"
  name_prefix = var.project
  dlq_name    = module.queue.dlq_name

  # LocalStack's CloudWatch Alarms emulation hangs the apply; the alarm only makes sense on real AWS.
  enable_dlq_alarm = false
}
