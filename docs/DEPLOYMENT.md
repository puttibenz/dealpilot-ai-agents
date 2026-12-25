# DealPilot AI Agents — Production Deployment & Local Parity Guide

This guide covers end-to-end production deployment on **Google Cloud Run** (stateless web portal + Cloud Tasks/Scheduler OIDC execution + Cloud SQL PostgreSQL + GCS artifact storage + Secret Manager + Identity-Aware Proxy) as well as **local Docker Compose production-parity** setup.

---

## 1. Production Architecture Overview

| Component | Service / Backend | Responsibility |
| --- | --- | --- |
| **Web Portal & API** | Cloud Run Service (`dealpilot-web`, `web` mode) | Stateless FastAPI + Jinja2 UI, SSE log console, HITL approval workflows, internal OIDC task webhook (`/internal/tasks/execute`). |
| **DB Migrations & Batch** | Cloud Run Job (`dealpilot-ops-job`, `migrate` / `batch`) | Runs `alembic upgrade head` prior to service rollout; supports ad-hoc CLI batch executions. |
| **Database** | Cloud SQL for PostgreSQL 16 | Stores `sdr_users`, `leads`, `suppression_list`, Fernet-encrypted `oauth_tokens`, `company_research_cache`, `pipeline_runs`, `run_logs`, `outbound_approvals`, `idempotency_keys`, and `audit_events`. |
| **Briefing Artifacts** | Google Cloud Storage (`ARTIFACT_BACKEND=gcs`) | Persists rendered HTML Daily Sales Briefings served via authenticated sandboxed iframe (`/runs/{run_id}/briefing`). |
| **Job Queue & Schedule** | Cloud Tasks (`QUEUE_BACKEND=cloud_tasks`) + Cloud Scheduler | Dispatches async pipeline jobs and daily 07:00 `Asia/Bangkok` runs using signed OIDC Bearer tokens. |
| **Secrets** | Google Cloud Secret Manager | Holds `google-api-key`, `tavily-api-key`, `database-url`, `token-encryption-key`, `session-secret-key`, and optional `hubspot-access-token`. |
| **Edge Authentication** | Cloud Load Balancer + Identity-Aware Proxy (IAP) | Enforces corporate SSO and injects verified `X-Goog-IAP-JWT-Assertion` headers. Unauthenticated access is strictly prohibited. |

---

## 2. Prerequisites & GCP API Enablement

Set shell variables for your target environment:

```bash
export PROJECT_ID="your-gcp-project-id"
export PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
export REGION="asia-southeast1"
export REPO_NAME="dealpilot"
export SQL_INSTANCE="dealpilot-pg"
export GCS_BUCKET="dealpilot-artifacts-${PROJECT_ID}"
export TASKS_QUEUE="dealpilot-runs"

gcloud config set project "$PROJECT_ID"
```

Enable required GCP APIs:

```bash
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  sqladmin.googleapis.com \
  cloudtasks.googleapis.com \
  cloudscheduler.googleapis.com \
  iap.googleapis.com \
  storage.googleapis.com \
  logging.googleapis.com \
  cloudtrace.googleapis.com \
  iamcredentials.googleapis.com
```

---

## 3. Least-Privilege Service Accounts & Workload Identity

Create dedicated service accounts rather than reusing the default Compute Engine service account:

```bash
# Runtime Cloud Run web service identity
gcloud iam service-accounts create dealpilot-web \
  --display-name="DealPilot Cloud Run Web Service"

# Runtime Cloud Run migration/batch job identity
gcloud iam service-accounts create dealpilot-worker \
  --display-name="DealPilot Cloud Run Ops/Worker Job"

# Cloud Tasks & Cloud Scheduler OIDC caller identity
gcloud iam service-accounts create dealpilot-scheduler \
  --display-name="DealPilot Cloud Tasks & Scheduler OIDC Caller"

# GitHub Actions CD deployer identity (via Workload Identity Federation)
gcloud iam service-accounts create dealpilot-deployer \
  --display-name="DealPilot GitHub Actions CD Deployer"
```

Bind minimal IAM roles:

```bash
# Web service: Cloud SQL Client, GCS Object Admin (bucket-scoped below), Cloud Tasks Enqueuer, Trace Agent
for ROLE in roles/cloudsql.client roles/cloudtasks.enqueuer roles/cloudtrace.agent roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:dealpilot-web@${PROJECT_ID}.iam.gserviceaccount.com" \
    --role="$ROLE"
done

# Allow dealpilot-web to act as dealpilot-scheduler when enqueueing OIDC Cloud Tasks
gcloud iam service-accounts add-iam-policy-binding \
  "dealpilot-scheduler@${PROJECT_ID}.iam.gserviceaccount.com" \
  --member="serviceAccount:dealpilot-web@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/iam.serviceAccountUser"

# Worker / migration job: Cloud SQL Client + Trace/Logging
for ROLE in roles/cloudsql.client roles/cloudtrace.agent roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:dealpilot-worker@${PROJECT_ID}.iam.gserviceaccount.com" \
    --role="$ROLE"
done
```

### GitHub Actions Workload Identity Federation (Keyless CD)

Configure a Workload Identity Pool and OIDC Provider for your GitHub repository (never export static JSON service account keys):

```bash
gcloud iam workload-identity-pools create "github-pool" \
  --location="global" \
  --display-name="GitHub Actions Pool"

gcloud iam workload-identity-pools providers create-oidc "github-provider" \
  --location="global" \
  --workload-identity-pool="github-pool" \
  --display-name="GitHub OIDC Provider" \
  --issuer-uri="https://token.actions.githubusercontent.com" \
  --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
  --attribute-condition="assertion.repository == 'ORG/dealpilot-ai-agents'"

gcloud iam service-accounts add-iam-policy-binding \
  "dealpilot-deployer@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/iam.workloadIdentityUser" \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/github-pool/attribute.repository/ORG/dealpilot-ai-agents"
```

---

## 4. Secret Manager Configuration

Generate strong cryptographic keys locally (never commit them):

```bash
# 32-byte URL-safe base64 Fernet key for OAuth token encryption at rest
TOKEN_ENCRYPTION_KEY="$(python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"

# Strong HMAC signing key for session/CSRF tokens
SESSION_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
```

Create secrets in Secret Manager and grant per-secret `roles/secretmanager.secretAccessor` to `dealpilot-web` and `dealpilot-worker`:

```bash
for SECRET in google-api-key tavily-api-key database-url token-encryption-key session-secret-key; do
  gcloud secrets create "$SECRET" --replication-policy="automatic" || true
  for SA in dealpilot-web dealpilot-worker; do
    gcloud secrets add-iam-policy-binding "$SECRET" \
      --member="serviceAccount:${SA}@${PROJECT_ID}.iam.gserviceaccount.com" \
      --role="roles/secretmanager.secretAccessor"
  done
done

printf '%s' "$GOOGLE_API_KEY"       | gcloud secrets versions add google-api-key --data-file=-
printf '%s' "$TAVILY_API_KEY"       | gcloud secrets versions add tavily-api-key --data-file=-
printf '%s' "$TOKEN_ENCRYPTION_KEY" | gcloud secrets versions add token-encryption-key --data-file=-
printf '%s' "$SESSION_SECRET_KEY"   | gcloud secrets versions add session-secret-key --data-file=-
```

> **Optional HubSpot Integration:** If using `CRM_BACKEND=hubspot`, also create secret `hubspot-access-token` and grant `secretAccessor` to both runtime service accounts.

---

## 5. Cloud SQL (PostgreSQL 16), GCS Bucket & Cloud Tasks Queue

### 5.1 Cloud SQL PostgreSQL

```bash
gcloud sql instances create "$SQL_INSTANCE" \
  --database-version=POSTGRES_16 \
  --region="$REGION" \
  --tier=db-custom-1-3840 \
  --storage-type=SSD \
  --storage-size=20GB \
  --availability-type=REGIONAL \
  --backup-start-time=20:00

gcloud sql databases create dealpilot --instance="$SQL_INSTANCE"
gcloud sql users create dealpilot_app --instance="$SQL_INSTANCE" --password="STRONG_DB_PASSWORD"
```

Store the Cloud SQL Unix socket connection URI in Secret Manager (`database-url`):

```bash
DB_URL="postgresql+psycopg://dealpilot_app:STRONG_DB_PASSWORD@/dealpilot?host=/cloudsql/${PROJECT_ID}:${REGION}:${SQL_INSTANCE}"
printf '%s' "$DB_URL" | gcloud secrets versions add database-url --data-file=-
```

### 5.2 GCS Briefing Artifacts Bucket

```bash
gcloud storage buckets create "gs://${GCS_BUCKET}" \
  --location="$REGION" \
  --uniform-bucket-level-access \
  --public-access-prevention

for SA in dealpilot-web dealpilot-worker; do
  gcloud storage buckets add-iam-policy-binding "gs://${GCS_BUCKET}" \
    --member="serviceAccount:${SA}@${PROJECT_ID}.iam.gserviceaccount.com" \
    --role="roles/storage.objectAdmin"
done
```

### 5.3 Cloud Tasks Queue

```bash
gcloud tasks queues create "$TASKS_QUEUE" \
  --location="$REGION" \
  --max-dispatches-per-second=2 \
  --max-concurrent-dispatches=5 \
  --max-attempts=3 \
  --min-backoff=10s \
  --max-backoff=300s
```

---

## 6. Artifact Registry & Container Build

Create an Artifact Registry repository and build a digest-pinned production image:

```bash
gcloud artifacts repositories create "$REPO_NAME" \
  --repository-format=docker \
  --location="$REGION" \
  --description="DealPilot AI Agents container images"

IMAGE_TAG="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/dealpilot:$(git rev-parse --short HEAD)"

gcloud builds submit \
  --region="$REGION" \
  --tag="$IMAGE_TAG" \
  --file=docker/Dockerfile \
  .

# Resolve immutable sha256 digest for production manifests
IMAGE_DIGEST="$(gcloud artifacts docker images describe "$IMAGE_TAG" --format='value(image_summary.digest)')"
export IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/dealpilot@${IMAGE_DIGEST}"
echo "Pinned Image: $IMAGE_URI"
```

---

## 7. Run Database Migrations & Deploy Authenticated Cloud Run Service

### 7.1 Update Placeholders & Run Alembic Migration Job

Substitute `PROJECT_ID`, `REGION`, `CLOUD_SQL_INSTANCE`, and `IMAGE_URI` in `deploy/cloudrun-job.yaml` and `deploy/cloudrun-service.yaml`, then run migrations before serving traffic:

```bash
gcloud run jobs replace deploy/cloudrun-job.yaml --region="$REGION"
gcloud run jobs execute dealpilot-ops-job --region="$REGION" --wait
```

### 7.2 Deploy Cloud Run Service (Authenticated Only)

```bash
gcloud run services replace deploy/cloudrun-service.yaml --region="$REGION"
```

> **CRITICAL:** Never run `gcloud run services add-iam-policy-binding ... --member=allUsers`. Grant `roles/run.invoker` strictly to `dealpilot-scheduler` (for Cloud Tasks / Cloud Scheduler OIDC calls) and authorized IAP/IAM principals:

```bash
gcloud run services add-iam-policy-binding dealpilot-web \
  --region="$REGION" \
  --member="serviceAccount:dealpilot-scheduler@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/run.invoker"
```

### 7.3 Enable Identity-Aware Proxy (IAP) & Set `IAP_AUDIENCE`

1. Create a Serverless NEG targeting `dealpilot-web` and attach it to a Global External HTTPS Load Balancer with a managed TLS certificate.
2. Enable **Identity-Aware Proxy (IAP)** on the backend service and grant `roles/iap.httpsResourceAccessor` to authorized SDRs and admins.
3. Retrieve the backend service ID and set `IAP_AUDIENCE` on `dealpilot-web`:

```bash
BACKEND_SERVICE_ID="$(gcloud compute backend-services describe dealpilot-backend --global --format='value(id)')"
gcloud run services update dealpilot-web \
  --region="$REGION" \
  --update-env-vars="IAP_AUDIENCE=/projects/${PROJECT_NUMBER}/global/backendServices/${BACKEND_SERVICE_ID}"
```

4. Register SDR accounts in the `sdr_users` table (matching their Google Workspace / IAP email addresses) with role `sdr` or `admin`.

---

## 8. Google OAuth 2.0 Web Redirect URI Setup

Interactive desktop OAuth (`run_local_server`) is strictly disabled in production (`ALLOW_INTERACTIVE_OAUTH=false`).

1. In Google Cloud Console -> **APIs & Services -> Credentials**, create an **OAuth 2.0 Client ID** of type **Web application**.
2. Add your production redirect URI (e.g., `https://dealpilot.yourdomain.com/oauth/google/callback`) to **Authorized redirect URIs**.
3. Request only minimal scopes:
   - `https://www.googleapis.com/auth/calendar.events`
   - `https://www.googleapis.com/auth/gmail.send`
4. Store per-SDR OAuth credentials encrypted via `services.oauth_store.OAuthTokenStore` (Fernet key sourced from `TOKEN_ENCRYPTION_KEY`).

---

## 9. Cloud Scheduler Daily Trigger (07:00 Asia/Bangkok)

Provision the daily briefing trigger defined in `deploy/cloud-scheduler.yaml`:

```bash
export SERVICE_URL="dealpilot.yourdomain.com"

gcloud scheduler jobs create http dealpilot-daily-briefing \
  --location="$REGION" \
  --schedule="0 7 * * *" \
  --time-zone="Asia/Bangkok" \
  --uri="https://${SERVICE_URL}/internal/tasks/execute" \
  --http-method="POST" \
  --headers="Content-Type=application/json" \
  --message-body='{"sdr_id":"sdr_001","params":{"top_n":5,"search_mode":"live","dry_run":false}}' \
  --oidc-service-account-email="dealpilot-scheduler@${PROJECT_ID}.iam.gserviceaccount.com" \
  --oidc-token-audience="https://${SERVICE_URL}/internal/tasks/execute" \
  --attempt-deadline="300s" \
  --max-retry-attempts=2 \
  --min-backoff="30s" \
  --max-backoff="300s"
```

---

## 10. Operations, Smoke Checks & Emergency Controls

### Authenticated Smoke Check

```bash
ID_TOKEN="$(gcloud auth print-identity-token)"
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" "https://${SERVICE_URL}/health"
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" "https://${SERVICE_URL}/ready"
```

- `/health` & `/api/health`: lightweight liveness probe (zero DB/Secret Manager RPCs).
- `/ready` & `/api/ready`: validates configuration and PostgreSQL `SELECT 1` connectivity (returns HTTP 503 when unhealthy).

### Emergency Kill Switch

To immediately block all outbound emails and calendar writes without redeploying code:

```bash
gcloud run services update dealpilot-web \
  --region="$REGION" \
  --update-env-vars="EMERGENCY_KILL_SWITCH=true"
```

### Instant Revision Rollback

```bash
gcloud run revisions list --service=dealpilot-web --region="$REGION"
gcloud run services update-traffic dealpilot-web \
  --region="$REGION" \
  --to-revisions="PREVIOUS_HEALTHY_REVISION=100"
```

---

## 11. Local Docker Compose Production-Parity Guide

Run the full multi-container stack locally (`postgres:16-alpine` + Alembic `migrate` + stateless `web` + background `worker`):

```bash
# 1. Optionally export keys in .env (or leave empty for auto/mock search & integration modes)
cp .env.example .env

# 2. Build and start the stack
docker compose up --build
```

Verify services:

1. Health probe: `curl http://localhost:8080/health`
2. Readiness probe (verifies PostgreSQL connectivity): `curl http://localhost:8080/ready`
3. Open `http://localhost:8080/login` in your browser, sign in as **Somchai** (`somchai@example.com`) or **Kevin** (`kevin@example.com`), launch a pipeline run from the Dashboard, watch live SSE logs on `/runs/{run_id}`, and approve/reject outbound drafts on `/approvals`.

Stop and clean up containers (add `-v` to wipe PostgreSQL and local artifact volumes):

```bash
docker compose down
```
