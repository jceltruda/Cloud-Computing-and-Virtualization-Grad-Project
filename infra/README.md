# AutoApply on AWS (grad project)

Terraform for the AutoApply backend: a FastAPI API service and a Playwright/Chromium worker
service on ECS (EC2 launch type), with RDS Postgres, S3, SQS, an ALB behind CloudFront,
CloudWatch monitoring and cost budgets. Everything is one flat root module in `terraform/`,
with local state.

Architecture and design: see the [root README](../README.md).

## Prerequisites

- Terraform >= 1.6 and AWS credentials for the target account. The live deployment uses
  `us-east-1`.
- Docker and a Docker Hub account (public repositories, so ECS needs no registry login).
- A Clerk application (step 2). An Anthropic API key is optional.
- Node 20+ and the Vercel CLI (`npm i -g vercel`) for the frontend.

## 1. Build and push the images

All images come from the multi-stage `backend/Dockerfile`. From `backend/`, with your Docker
Hub user and a new tag for every release:

```bash
docker login
docker build --target api    -t <hub-user>/autoapply-api:0.1.2 .
docker build --target worker -t <hub-user>/autoapply-worker:0.1.2 .
docker build --target all    -t <hub-user>/autoapply:0.1.1 .    # only for the baseline VM
docker push <hub-user>/autoapply-api:0.1.2
docker push <hub-user>/autoapply-worker:0.1.2
docker push <hub-user>/autoapply:0.1.1
```

The live deployment runs `jcelt/autoapply-api:0.1.2`, `jcelt/autoapply-worker:0.1.2` and, for
the baseline, `jcelt/autoapply:0.1.1`. There is no CI job for the images.

## 2. Create the Clerk application

Sign-in uses its own Clerk application, separate from the Fly.io deployment on `main`:

1. In the Clerk dashboard, create an application with Google as the only sign-in method (a
   development instance is enough).
2. Put its keys in `infra/terraform/clerk.auto.tfvars`:

   ```hcl
   clerk_publishable_key = "pk_test_..."
   clerk_secret_key      = "sk_test_..."
   ```

   Optionally put `anthropic_api_key = "sk-ant-..."` in `anthropic.auto.tfvars`. Terraform loads
   `*.auto.tfvars` automatically and stores the keys in SSM Parameter Store, where the containers
   read them. Every `*.tfvars` except the example is git-ignored.

## 3. Deploy the infrastructure

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # images, allowed_origins, alert_email
terraform init
terraform apply
```

Set `allowed_origins` to the frontend's URL (e.g. `https://autoapply-grad.vercel.app`).
`submit_real_form` defaults to `true`; set it to `false` to record applications without
sending them. A first apply takes 15-20 minutes (RDS and CloudFront are the slow parts). If
`alert_email` is set, confirm the SNS subscription email AWS sends.

Database migrations run automatically: every container runs them at start
(`backend/server/cloud/database.py`), under a Postgres advisory lock.

To ship a new image, push a new tag, change `api_image` / `worker_image` and apply again. ECS
rolls the services with a short API gap (`deployment_minimum_healthy_percent = 0`).

### Warm worker

`worker_min_tasks` is the fewest worker containers the API's scaling controller keeps. The live
deployment uses `1`, so a single job starts in under a second instead of waiting minutes for a
VM to boot. That costs one t3a.large all the time (about $55/month); `0` lets workers and their
VMs scale to zero. `worker_min_instances` (default `0`) separately keeps idle VMs.

## 4. Deploy the frontend (Vercel)

From `frontend/`:

1. Create `frontend/.env.local` (git-ignored). Vite bakes these values into the bundle, so the
   Vercel project needs no settings:

   ```
   VITE_API_BASE_URL=<terraform output api_url>   # e.g. https://d1v108ikapcpt7.cloudfront.net/api
   VITE_CLERK_PUBLISHABLE_KEY=pk_test_...          # the grad Clerk app's publishable key
   ```

2. `npm install && npm run build` (output in `dist/`, with a `vercel.json` that rewrites every
   path to `index.html`).
3. `vercel deploy dist --prod`. The first run asks to create and link a project (the live one
   is `autoapply-grad`, at https://autoapply-grad.vercel.app).
4. Make sure that URL is in `allowed_origins`, or the API rejects the browser's requests (CORS).

## 5. Check and test it

```bash
curl <api_url>/health                     # {"ok": true, ...}
```

Open the frontend, sign in with Google, and apply to a sample posting (company
`autoapplytest`; `enable_test_postings` defaults to `true`).

Without AWS, the same distributed design runs on one machine with Postgres and moto (fake S3
and SQS): `cd backend && docker compose up --build --scale worker=2`. The unit tests for the
distributed parts (`pytest server/tests/test_cloud.py` from `backend/`) need a Postgres at
`TEST_DATABASE_URL` (default `postgresql://autoapply:test@localhost:55432/autoapply`) and skip
without one:

```bash
docker run -d --name autoapply-test-db -p 55432:5432 \
  -e POSTGRES_USER=autoapply -e POSTGRES_PASSWORD=test -e POSTGRES_DB=autoapply postgres:17-alpine
```

## Outputs

| Output | What it is |
| --- | --- |
| `api_url` | Public HTTPS base URL of the API (CloudFront), for the frontend |
| `cloudfront_domain`, `alb_dns` | CloudFront and ALB hostnames (the ALB returns 403 unless reached through CloudFront) |
| `cluster_name`, `api_service_name`, `worker_service_name` | ECS cluster and services |
| `sqs_queue_url`, `dlq_url` | Job queue and its dead-letter queue |
| `s3_bucket`, `rds_endpoint` | File bucket and Postgres host (private) |
| `api_asg_name`, `worker_asg_name` | Auto Scaling groups behind the capacity providers |
| `dashboard_url` | CloudWatch dashboard |
| `ssm_prefix`, `region` | Parameter Store path of the secrets, and the AWS region |
| `baseline_url` | Single-VM benchmark baseline, when `baseline_enabled = true` |

## Tear down

```bash
cd infra/terraform
terraform destroy
```

RDS skips its final snapshot and the S3 bucket is force-destroyed, so this removes every AWS
resource, data and budgets included. Check that the ECS cluster and both Auto Scaling groups
are gone (`aws ecs list-clusters`, `aws autoscaling describe-auto-scaling-groups`), then delete
the local `terraform.tfstate*` and `*.auto.tfvars` files. Outside AWS, by hand:

- Vercel: `vercel project rm autoapply-grad`.
- Clerk: delete the grad-project application.
- Docker Hub: delete the `autoapply-api`, `autoapply-worker` and `autoapply` repositories.

## Design and cost notes

- **No NAT gateway**, which would cost more than the rest of the stack at idle. Instances run
  in public subnets, but their security groups only accept the ALB (API) or the API instances
  (workers). No SSH; use SSM Session Manager. Only RDS is in the private subnets.
- **CloudFront for HTTPS.** With no custom domain there is no ACM certificate for the ALB, so
  CloudFront serves HTTPS on `*.cloudfront.net` and talks HTTP to the ALB. The ALB accepts only
  CloudFront's IP ranges and forwards only requests carrying CloudFront's secret
  `X-Origin-Verify` header.
- **60 s origin timeout.** CloudFront waits at most 60 s for the origin, so the confirm step,
  which waits on a worker, is capped at `CONFIRM_TIMEOUT_S=40`. Upgraded WebSockets are not
  subject to this limit.
- **Workers scale to zero.** The API sets the worker service's desired count from the queue,
  and the worker capacity provider adds or removes t3a.large instances, which are scale-in
  protected while they host tasks. A warm pool of stopped VMs with the image already pulled
  (`worker_warm_pool`) shortens scale-out.
- **Budgets** of $50 and $100 a month are account-wide and email at 80 % actual and 100 %
  forecast spend.
- `ANTHROPIC_API_KEY` is stored as `none` when empty, since Parameter Store cannot hold an
  empty value; the app treats `none` as unset.
