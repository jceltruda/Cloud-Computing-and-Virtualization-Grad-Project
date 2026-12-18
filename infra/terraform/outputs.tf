# Values printed after apply, used by the frontend build and the benchmarks.

output "api_url" {
  value = "https://${aws_cloudfront_distribution.this.domain_name}/api"
}

output "cloudfront_domain" {
  value = aws_cloudfront_distribution.this.domain_name
}

output "alb_dns" {
  value = aws_lb.this.dns_name
}

output "cluster_name" {
  value = aws_ecs_cluster.this.name
}

output "api_service_name" {
  value = aws_ecs_service.api.name
}

output "worker_service_name" {
  value = aws_ecs_service.worker.name
}

output "sqs_queue_url" {
  value = aws_sqs_queue.jobs.url
}

output "dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "s3_bucket" {
  value = aws_s3_bucket.files.bucket
}

output "rds_endpoint" {
  value = aws_db_instance.this.address
}

output "api_asg_name" {
  value = aws_autoscaling_group.api.name
}

output "worker_asg_name" {
  value = aws_autoscaling_group.worker.name
}

output "dashboard_url" {
  value = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards:name=${aws_cloudwatch_dashboard.this.dashboard_name}"
}

output "ssm_prefix" {
  value = local.ssm_prefix
}

output "region" {
  value = var.region
}

output "baseline_url" {
  value = var.baseline_enabled ? "http://${aws_instance.baseline[0].public_ip}:8080/api" : null
}
