locals {
  notify = var.alarm_email != ""
}

resource "aws_sns_topic" "alerts" {
  count = local.notify ? 1 : 0
  name  = "${var.name_prefix}-alerts"
  tags  = var.tags
}

resource "aws_sns_topic_subscription" "email" {
  count     = local.notify ? 1 : 0
  topic_arn = aws_sns_topic.alerts[0].arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

# Any message visible in the DLQ = a job that exhausted its attempts.
resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  count               = var.enable_dlq_alarm ? 1 : 0
  alarm_name          = "${var.name_prefix}-dlq-not-empty"
  alarm_description   = "Há mensagens na DLQ ${var.dlq_name}: jobs esgotaram as tentativas."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.notify ? [aws_sns_topic.alerts[0].arn] : []

  dimensions = {
    QueueName = var.dlq_name
  }

  tags = var.tags
}
