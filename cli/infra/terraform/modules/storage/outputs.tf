output "jobs_table_name" {
  value = aws_dynamodb_table.jobs.name
}

output "jobs_table_arn" {
  value = aws_dynamodb_table.jobs.arn
}

output "selectors_table_name" {
  value = aws_dynamodb_table.selectors.name
}

output "selectors_table_arn" {
  value = aws_dynamodb_table.selectors.arn
}
