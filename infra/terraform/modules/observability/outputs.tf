output "dlq_alarm_arn" {
  value = var.enable_dlq_alarm ? aws_cloudwatch_metric_alarm.dlq_not_empty[0].arn : null
}

output "alerts_topic_arn" {
  value = local.notify ? aws_sns_topic.alerts[0].arn : null
}
