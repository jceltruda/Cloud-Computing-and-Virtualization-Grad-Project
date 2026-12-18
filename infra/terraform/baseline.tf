# Benchmarks only: the original single-VM architecture, off unless baseline_enabled = true.
# One VM runs the all-in-one image (API, agent and Chromium in one process, MAX_CONCURRENT_RUNS=2).

data "aws_ssm_parameter" "al2023_ami" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

resource "aws_security_group" "baseline" {
  count       = var.baseline_enabled ? 1 : 0
  name        = "${var.name}-baseline"
  description = "Baseline single VM: API port from the operator only"
  vpc_id      = aws_vpc.this.id

  ingress {
    from_port   = 8080
    to_port     = 8080
    protocol    = "tcp"
    cidr_blocks = [var.operator_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_iam_role" "baseline" {
  count              = var.baseline_enabled ? 1 : 0
  name               = "${var.name}-baseline"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "baseline_ssm" {
  count      = var.baseline_enabled ? 1 : 0
  role       = aws_iam_role.baseline[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "baseline_secrets" {
  count  = var.baseline_enabled ? 1 : 0
  role   = aws_iam_role.baseline[0].id
  policy = data.aws_iam_policy_document.execution.json
}

resource "aws_iam_instance_profile" "baseline" {
  count = var.baseline_enabled ? 1 : 0
  name  = "${var.name}-baseline"
  role  = aws_iam_role.baseline[0].name
}

resource "aws_instance" "baseline" {
  count                  = var.baseline_enabled ? 1 : 0
  ami                    = data.aws_ssm_parameter.al2023_ami.value
  instance_type          = var.baseline_instance_type
  subnet_id              = aws_subnet.public[0].id
  vpc_security_group_ids = [aws_security_group.baseline[0].id]
  iam_instance_profile   = aws_iam_instance_profile.baseline[0].name

  metadata_options {
    http_tokens = "required"
  }
  root_block_device {
    volume_size = 30
    volume_type = "gp3"
    encrypted   = true
  }
  user_data = <<-EOT
    #!/bin/bash
    set -e
    dnf install -y docker
    systemctl enable --now docker
    secret() { aws ssm get-parameters --region ${var.region} --with-decryption --names "${local.ssm_prefix}/$1" --query "Parameters[0].Value" --output text; }
    docker run -d --name autoapply --restart unless-stopped -p 8080:8080 -v autoapply_data:/data \
      -e CLERK_PUBLISHABLE_KEY="$(secret CLERK_PUBLISHABLE_KEY)" -e CLERK_SECRET_KEY="$(secret CLERK_SECRET_KEY)" \
      -e ALLOWED_ORIGINS="${var.allowed_origins}" -e MAX_CONCURRENT_RUNS=2 -e ENABLE_TEST_POSTINGS=true \
      -e SUBMIT_REAL_FORM=false -e USE_CLAUDE=false ${var.baseline_image}
  EOT

  tags = { Name = "${var.name}-baseline" }
}
