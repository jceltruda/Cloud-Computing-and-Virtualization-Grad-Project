# AutoApply on AWS

AutoApply fills in job applications for you. You upload a resume and paste a Greenhouse or Ashby
link; an agent fills the form in a headless Chromium browser, asks you about anything it can't
answer, and waits for your review before it submits.

For CSCI 6962 (Cloud Computing & Virtualization) I moved its backend off a single VM and onto AWS
as a distributed system: a small API, a fleet of browser workers in Docker containers on EC2 VMs,
and a queue between them. All of the infrastructure is in Terraform.

**Live:** app at https://autoapply-grad.vercel.app, API at
https://d1v108ikapcpt7.cloudfront.net/api/health

## Architecture

```
Browser ── Vercel (React app)
   │
   └── HTTPS ──> CloudFront ──> ALB ──> API container (1 VM)
                                          │      │  controller: sizes the worker fleet
                     Postgres (RDS) <─────┤      v
                     S3 (files)     <─────┤   ECS worker service
                     SQS job queue  <─────┘      │
                          │                      v
                          └──────────> Worker containers: agent + Chromium
                                       one job each, 3 per VM, 0-4 VMs
```

Every application runs its own Chromium, about 150 MiB each. On the original single 2 GiB VM,
twelve at once ran the machine out of memory. Splitting the backend fixes that:

- **API.** One container on a small EC2 VM. It has no browser, so it stays light. CloudFront in
  front gives HTTPS without a custom domain.
- **Workers.** Each container takes one job from SQS and keeps the filled form open until the user
  submits it. Every 15 s the API looks at the queue and sets how many workers should run, and an
  ECS capacity provider adds or removes VMs to fit them.
- **State.** User data and job state are in Postgres, and resumes and screenshots are in S3, so
  any container can die without losing anything. Jobs that fail five times go to a dead-letter
  queue.
- **Security.** No SSH. Security groups only allow CloudFront → ALB → API → workers. Secrets live
  in SSM Parameter Store, and each role gets only the permissions it uses.
- **Cost.** No NAT gateway, workers scale to zero, and budget alerts are set at $50 and $100 a
  month.

The main trade-off is cold starts: a job that needs a new VM waits 3-5 minutes. The live setup
keeps one warm worker so a single job starts right away.

| Path | What it holds |
| --- | --- |
| `backend/Dockerfile` | One multi-stage file: the `api` and `worker` images, plus the original all-in-one `all` |
| `backend/compose.yaml` | The whole distributed system on one machine |
| `backend/server/cloud/` | Queue, workers, scaling controller, Postgres and S3 code |
| `infra/terraform/` | Every AWS resource |
| `frontend/` | The React web app |

## Run it locally

You need Docker and a [Clerk](https://clerk.com) application with Google sign-in.

```bash
cd backend
export CLERK_PUBLISHABLE_KEY=pk_test_... CLERK_SECRET_KEY=sk_test_...
docker compose up --build --scale worker=2
```

This starts Postgres, moto (a fake S3 and SQS), the API on http://localhost:8080/api and two
workers. For the web app, create `frontend/.env.local`:

```
VITE_API_BASE_URL=http://localhost:8080/api
VITE_CLERK_PUBLISHABLE_KEY=pk_test_...
```

Then run `npm install && npm run dev` in `frontend/` and open http://localhost:5173. Sign in and
apply to one of the sample postings under **Jobs**. Locally, Submit never sends a real
application.

## Deploy to AWS

You need Terraform, AWS credentials, a Docker Hub account and the Clerk keys.

1. **Build and push the images**, from `backend/`:

   ```bash
   docker build --target api    -t <you>/autoapply-api:<tag> .
   docker build --target worker -t <you>/autoapply-worker:<tag> .
   docker push <you>/autoapply-api:<tag>
   docker push <you>/autoapply-worker:<tag>
   ```

2. **Configure.** In `infra/terraform/`, copy `terraform.tfvars.example` to `terraform.tfvars`
   and set the image names, the frontend URL and an alert email. Put the Clerk keys in
   `clerk.auto.tfvars`. Both files are git-ignored, and Terraform stores the keys in SSM.
3. **Apply.** Run `terraform init && terraform apply`. The first run takes 15-20 minutes;
   RDS and CloudFront are the slow parts. `terraform output api_url` prints the API address.
4. **Frontend.** Build it with `VITE_API_BASE_URL` set to that URL and deploy `dist/` to Vercel.

To ship a new version, push a new image tag, change `api_image` and `worker_image`, and apply
again. The full runbook, with every output and setting, is in [infra/README.md](infra/README.md).

## Test it

- `curl <api_url>/health` should return `{"ok": true, ...}`.
- Unit tests: `python -m pytest` from `backend/`. The distributed tests in
  `server/tests/test_cloud.py` need a Postgres (see [infra/README.md](infra/README.md)) and skip
  without one.
- Load test result: on AWS, 12 of 12 concurrent applications finished, where the single VM ran
  out of memory.

## Tear down

Run `terraform destroy` in `infra/terraform/`. It removes every AWS resource, data included.
Then delete the Vercel project, the Clerk application and the Docker Hub repositories.
