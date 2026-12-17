output "function_url" {
  description = "Base da API (SELFHEAL_API_URL)."
  value       = module.ingest_lambda.function_url
}

output "queue_url" {
  value = module.queue.queue_url
}

output "queue_arn" {
  value = module.queue.queue_arn
}

output "dlq_url" {
  value = module.queue.dlq_url
}

output "dlq_arn" {
  value = module.queue.dlq_arn
}

output "jobs_table" {
  value = module.storage.jobs_table_name
}

output "selectors_table" {
  value = module.storage.selectors_table_name
}

output "api_key_ssm_parameter" {
  value = aws_ssm_parameter.api_key.name
}

output "api_key" {
  description = "terraform output -raw api_key  (SELFHEAL_API_KEY)"
  value       = random_password.api_key.result
  sensitive   = true
}
