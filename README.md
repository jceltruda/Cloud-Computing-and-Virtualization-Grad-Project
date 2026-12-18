# AutoApply on AWS

AutoApply fills out job applications for you. After you upload your resume and paste a Greenhouse or Ashby
link, an agent fills in the form, asks you about anything it can't answer on its own, and waits for you to
review the application before it is submitted.

For CSCI 6962 (Cloud Computing & Virtualization), I moved the backend off a single VM and onto AWS as a
distributed system. It is now split into a small API, a fleet of browser workers running in Docker containers
on EC2 VMs, and a queue between them, with all of the infrastructure defined in Terraform.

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
                                       one job each, 3 per VM, 1-4 VMs
```

| Path | What it holds |
| --- | --- |
| `backend/Dockerfile` | One multi-stage Dockerfile that builds the `api` and `worker` images, along with the original all-in-one `all` image |
| `backend/compose.yaml` | Runs the whole distributed system on one machine |
| `backend/server/cloud/` | Code for the queue, workers, scaling controller, Postgres and S3 |
| `infra/terraform/` | Terraform for every AWS resource |
| `frontend/` | The React web app |

## Run it locally

To run it locally, you need Docker and a [Clerk](https://clerk.com) application with Google sign-in set up.

```bash
cd backend
export CLERK_PUBLISHABLE_KEY=pk_test_... CLERK_SECRET_KEY=sk_test_...
docker compose up --build --scale worker=2
```

This starts Postgres, moto (which fakes S3 and SQS), the API at http://localhost:8080/api and two workers.
For the web app, create `frontend/.env.local`:

```
VITE_API_BASE_URL=http://localhost:8080/api
VITE_CLERK_PUBLISHABLE_KEY=pk_test_...
```

Then run `npm install && npm run dev` in `frontend/` and open http://localhost:5173. After signing in, you
can apply to one of the sample postings under **Jobs**. When running locally, Submit never sends a real
application.

## Deploy to AWS

To deploy, you need Terraform, AWS credentials, a Docker Hub account and the Clerk keys.

1. **Build and push the images** from `backend/`:

   ```bash
   docker build --target api    -t <you>/autoapply-api:<tag> .
   docker build --target worker -t <you>/autoapply-worker:<tag> .
   docker push <you>/autoapply-api:<tag>
   docker push <you>/autoapply-worker:<tag>
   ```

2. **Configure.** In `infra/terraform/`, copy `terraform.tfvars.example` to `terraform.tfvars` and set the
   image names, the frontend URL and an email for alerts. The Clerk keys go in `clerk.auto.tfvars`. Both files
   are ignored by Git, and Terraform stores the keys in SSM.
3. **Apply.** Run `terraform init && terraform apply`. The first run takes 15-20 minutes, mostly because RDS
   and CloudFront are slow to create. Once it finishes, `terraform output api_url` prints the API address.
4. **Frontend.** Build the frontend with `VITE_API_BASE_URL` set to that URL, then deploy `dist/` to Vercel.

To ship a new version, push a new image tag, update `api_image` and `worker_image`, and run apply again. The
full runbook, with every output and setting, is in [infra/README.md](infra/README.md).

## Test it

- Running `curl <api_url>/health` should return `{"ok": true, ...}`.
- To run the unit tests, run `python -m pytest` from `backend/`. The distributed tests in
  `server/tests/test_cloud.py` need a Postgres database (see [infra/README.md](infra/README.md)) and are
  skipped without one.
- In the load test on AWS, all 12 concurrent applications finished, while the single VM ran out of memory.

## Tear down

Running `terraform destroy` in `infra/terraform/` removes every AWS resource, including all data. After that,
delete the Vercel project, the Clerk application and the Docker Hub repositories.