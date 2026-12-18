# EC2 capacity for ECS: launch templates, Auto Scaling groups and capacity providers.

data "aws_ssm_parameter" "ecs_ami" {
  name = "/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id"
}

locals {
  worker_asg         = "${var.name}-worker"
  worker_launch_hook = "${var.name}-worker-launch"
  pools = {
    api    = { instance_type = var.api_instance_type, sg = aws_security_group.api_instances.id }
    worker = { instance_type = var.worker_instance_type, sg = aws_security_group.worker_instances.id }
  }
}

resource "aws_launch_template" "this" {
  for_each               = local.pools
  name                   = "${var.name}-${each.key}"
  image_id               = data.aws_ssm_parameter.ecs_ami.insecure_value
  instance_type          = each.value.instance_type
  vpc_security_group_ids = [each.value.sg]

  iam_instance_profile {
    arn = aws_iam_instance_profile.instance.arn
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size = 30
      volume_type = "gp3"
      encrypted   = true
    }
  }

  # Hop limit 2 lets bridge-mode containers reach IMDS for instance metadata.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  user_data = base64encode(<<-EOT
    #!/bin/bash
    cat >> /etc/ecs/ecs.config <<'CFG'
    ECS_CLUSTER=${aws_ecs_cluster.this.name}
    ECS_ENABLE_CONTAINER_METADATA=true
    ECS_ENABLE_TASK_IAM_ROLE=true
    ECS_CONTAINER_STOP_TIMEOUT=120s
    ECS_IMAGE_PULL_BEHAVIOR=prefer-cached
    ECS_INSTANCE_ATTRIBUTES={"role":"${each.key}"}
    ECS_WARM_POOLS_CHECK=${each.key == "worker"}
    CFG
    %{if each.key == "worker"}
    # Every boot: a VM headed for the warm pool pulls the worker image first, so it starts
    # tasks without the download when it joins; then it lets the launch carry on.
    cat > /var/lib/cloud/scripts/per-boot/warm-pool.sh <<'SH'
    #!/bin/bash
    TOKEN=$(curl -s -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 300")
    meta() { curl -s -H "X-aws-ec2-metadata-token: $TOKEN" "http://169.254.169.254/latest/meta-data/$1"; }
    for _ in $(seq 60); do STATE=$(meta autoscaling/target-lifecycle-state); [ -n "$STATE" ] && break; sleep 2; done
    if [[ "$STATE" == Warmed:* ]]; then
      systemctl start docker && docker pull ${var.worker_image}
    fi
    aws autoscaling complete-lifecycle-action --region ${var.region} \
      --auto-scaling-group-name ${local.worker_asg} --lifecycle-hook-name ${local.worker_launch_hook} \
      --lifecycle-action-result CONTINUE --instance-id "$(meta instance-id)"
    SH
    chmod +x /var/lib/cloud/scripts/per-boot/warm-pool.sh
    /var/lib/cloud/scripts/per-boot/warm-pool.sh
    %{endif}
  EOT
  )

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.name}-${each.key}", Project = "autoapply-grad" }
  }

  tag_specifications {
    resource_type = "volume"
    tags          = { Name = "${var.name}-${each.key}", Project = "autoapply-grad" }
  }
}

resource "aws_autoscaling_group" "api" {
  name                = "${var.name}-api"
  vpc_zone_identifier = aws_subnet.public[*].id
  min_size            = 1
  max_size            = var.api_max_instances
  desired_capacity    = 1
  force_delete        = true
  enabled_metrics     = ["GroupInServiceInstances", "GroupDesiredCapacity"]

  launch_template {
    id      = aws_launch_template.this["api"].id
    version = aws_launch_template.this["api"].latest_version
  }

  tag {
    key                 = "AmazonECSManaged"
    value               = "true"
    propagate_at_launch = true
  }

  lifecycle {
    ignore_changes = [desired_capacity]
  }
}

resource "aws_autoscaling_group" "worker" {
  name                  = local.worker_asg
  vpc_zone_identifier   = aws_subnet.public[*].id
  min_size              = var.worker_min_instances
  max_size              = var.worker_max_instances
  desired_capacity      = var.worker_min_instances
  protect_from_scale_in = true
  # Scale-in protected instances would otherwise block ASG deletion on destroy.
  force_delete    = true
  enabled_metrics = ["GroupInServiceInstances", "GroupDesiredCapacity"]

  launch_template {
    id      = aws_launch_template.this["worker"].id
    version = aws_launch_template.this["worker"].latest_version
  }

  # Stopped VMs with the worker image already pulled: joining from here skips the boot
  # and the image download. A stopped VM costs only its disk.
  dynamic "warm_pool" {
    for_each = var.worker_warm_pool ? [1] : []
    content {
      pool_state = "Stopped"
      min_size   = 1
    }
  }

  tag {
    key                 = "AmazonECSManaged"
    value               = "true"
    propagate_at_launch = true
  }

  lifecycle {
    ignore_changes = [desired_capacity]
  }
}

resource "aws_ecs_capacity_provider" "api" {
  name = "${var.name}-api"

  auto_scaling_group_provider {
    auto_scaling_group_arn         = aws_autoscaling_group.api.arn
    managed_termination_protection = "DISABLED"

    managed_scaling {
      status          = "ENABLED"
      target_capacity = 100
    }
  }
}

resource "aws_ecs_capacity_provider" "worker" {
  name = "${var.name}-worker"

  auto_scaling_group_provider {
    auto_scaling_group_arn         = aws_autoscaling_group.worker.arn
    managed_termination_protection = "ENABLED"
    managed_draining               = "ENABLED"

    managed_scaling {
      status                    = "ENABLED"
      target_capacity           = var.worker_target_capacity
      minimum_scaling_step_size = 1
      maximum_scaling_step_size = 2
      instance_warmup_period    = 90
    }
  }
}

resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = [aws_ecs_capacity_provider.api.name, aws_ecs_capacity_provider.worker.name]

  default_capacity_provider_strategy {
    capacity_provider = aws_ecs_capacity_provider.api.name
    weight            = 1
  }
}

# Holds each new worker VM until its warm-pool script has pulled the image (or at once when
# it goes straight into service); the script completes the hook.
resource "aws_autoscaling_lifecycle_hook" "worker_launch" {
  name                   = local.worker_launch_hook
  autoscaling_group_name = aws_autoscaling_group.worker.name
  lifecycle_transition   = "autoscaling:EC2_INSTANCE_LAUNCHING"
  heartbeat_timeout      = 600
  default_result         = "CONTINUE"
}
