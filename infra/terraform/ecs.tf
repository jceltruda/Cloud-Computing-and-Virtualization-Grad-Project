# ECS cluster, task definitions and the api and worker services.

resource "aws_ecs_cluster" "this" {
  name = var.name

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "ecs" {
  for_each          = toset(["api", "worker"])
  name              = "/ecs/${var.name}/${each.key}"
  retention_in_days = 14
}

locals {
  common_env = {
    AWS_REGION           = var.region
    S3_BUCKET            = aws_s3_bucket.files.bucket
    SQS_QUEUE_URL        = aws_sqs_queue.jobs.url
    SUBMIT_REAL_FORM     = tostring(var.submit_real_form)
    CONFIRM_TIMEOUT_S    = tostring(var.confirm_timeout_s)
    ENABLE_TEST_POSTINGS = tostring(var.enable_test_postings)
  }

  api_env = merge(local.common_env, {
    AUTOAPPLY_ROLE      = "api"
    AUTOAPPLY_HOST      = "0.0.0.0"
    AUTOAPPLY_PORT      = "8080"
    SQS_DLQ_URL         = aws_sqs_queue.dlq.url
    ECS_CLUSTER         = aws_ecs_cluster.this.name
    WORKER_SERVICE      = "worker"
    WORKER_MIN_TASKS    = tostring(var.worker_min_tasks)
    WORKER_MAX_TASKS    = tostring(var.worker_max_tasks)
    WORKER_SPARE_TASKS  = tostring(var.worker_spare_tasks)
    SCALE_IN_COOLDOWN_S = tostring(var.scale_in_cooldown_s)
    METRICS_NAMESPACE   = "AutoApplyGrad"
    ALLOWED_ORIGINS     = var.allowed_origins
  })

  worker_env = merge(local.common_env, {
    AUTOAPPLY_ROLE           = "worker"
    WORKER_PORT              = "8081"
    HOLD_TIMEOUT_S           = tostring(var.hold_timeout_s)
    SQS_VISIBILITY_TIMEOUT_S = tostring(var.sqs_visibility_timeout_s)
    MAX_RUN_ATTEMPTS         = tostring(var.max_run_attempts)
  })

  api_secrets    = ["DATABASE_URL", "WORKER_TOKEN", "CLERK_PUBLISHABLE_KEY", "CLERK_SECRET_KEY", "ANTHROPIC_API_KEY"]
  worker_secrets = ["DATABASE_URL", "WORKER_TOKEN", "ANTHROPIC_API_KEY"]
}

resource "aws_ecs_task_definition" "api" {
  family                   = "${var.name}-api"
  network_mode             = "bridge"
  requires_compatibilities = ["EC2"]
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.api_task.arn

  container_definitions = jsonencode([{
    name                   = "api"
    image                  = var.api_image
    essential              = true
    cpu                    = var.api_cpu
    memory                 = var.api_memory
    readonlyRootFilesystem = false
    portMappings           = [{ containerPort = 8080, hostPort = 0, protocol = "tcp" }]
    linuxParameters        = { initProcessEnabled = true }
    environment            = [for k, v in local.api_env : { name = k, value = v }]
    secrets                = [for k in local.api_secrets : { name = k, valueFrom = aws_ssm_parameter.secret[k].arn }]

    healthCheck = {
      command     = ["CMD-SHELL", "python -c \"import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=4)\""]
      interval    = 15
      timeout     = 5
      retries     = 3
      startPeriod = 30
    }

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.ecs["api"].name
        awslogs-region        = var.region
        awslogs-stream-prefix = "api"
      }
    }
  }])
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${var.name}-worker"
  network_mode             = "bridge"
  requires_compatibilities = ["EC2"]
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.worker_task.arn

  container_definitions = jsonencode([{
    name         = "worker"
    image        = var.worker_image
    essential    = true
    cpu          = var.worker_cpu
    memory       = var.worker_memory
    stopTimeout  = 120
    portMappings = [{ containerPort = 8081, hostPort = 0, protocol = "tcp" }]
    # Chromium needs more than Docker's 64 MB /dev/shm.
    linuxParameters = { initProcessEnabled = true, sharedMemorySize = 512 }
    environment     = [for k, v in local.worker_env : { name = k, value = v }]
    secrets         = [for k in local.worker_secrets : { name = k, valueFrom = aws_ssm_parameter.secret[k].arn }]

    healthCheck = {
      command     = ["CMD-SHELL", "python -c \"import urllib.request;urllib.request.urlopen('http://127.0.0.1:8081/health',timeout=4)\""]
      interval    = 15
      timeout     = 5
      retries     = 3
      startPeriod = 60
    }

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.ecs["worker"].name
        awslogs-region        = var.region
        awslogs-stream-prefix = "worker"
      }
    }
  }])
}

resource "aws_ecs_service" "api" {
  name                               = "api"
  cluster                            = aws_ecs_cluster.this.id
  task_definition                    = aws_ecs_task_definition.api.arn
  desired_count                      = var.api_tasks
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  health_check_grace_period_seconds  = 60
  force_delete                       = true

  capacity_provider_strategy {
    capacity_provider = aws_ecs_capacity_provider.api.name
    weight            = 1
  }

  placement_constraints {
    type       = "memberOf"
    expression = "attribute:role == api"
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8080
  }

  depends_on = [aws_ecs_cluster_capacity_providers.this, aws_lb_listener_rule.from_cloudfront]
}

resource "aws_ecs_service" "worker" {
  name                               = "worker"
  cluster                            = aws_ecs_cluster.this.id
  task_definition                    = aws_ecs_task_definition.worker.arn
  desired_count                      = 0
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  force_delete                       = true

  capacity_provider_strategy {
    capacity_provider = aws_ecs_capacity_provider.worker.name
    weight            = 1
  }

  ordered_placement_strategy {
    type  = "binpack"
    field = "memory"
  }

  placement_constraints {
    type       = "memberOf"
    expression = "attribute:role == worker"
  }

  depends_on = [aws_ecs_cluster_capacity_providers.this]

  # The API's scaling controller owns desired_count.
  lifecycle {
    ignore_changes = [desired_count]
  }
}
