# DealPilot

[![CI](https://github.com/puttibenz/dealpilot-ai-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/puttibenz/dealpilot-ai-agents/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> Single-Org Production-Ready Multi-Agent AI Sales Assistant that delivers a personalized **Daily Sales Briefing** for SDRs — combining deterministic CRM & briefing stages, **Google ADK** Research & Writer LLM agents, **Hybrid Human-in-the-Loop (HITL)** approval gates, and **4 hardened Python FastMCP servers**.
>
> *"Your SDR's morning coffee — but for deals."*

---

## Web UI & Briefing Preview

| Pipeline Runner (SSE Streaming & PII-Redacted Logs) | Generated Daily Sales Briefing |
| :---: | :---: |
| ![Pipeline Runner](docs/assets/demo_pipeline_runner.png) | ![Briefing Dashboard](docs/assets/demo_briefing_dashboard.png) |

- **3-Minute Presentation Script:** [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)
- **Architecture Deep Dive:** [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- **Security Policy & Controls:** [`SECURITY.md`](SECURITY.md)
- **Full Demo Videos:** Binary MP4/GIF recordings are excluded from git to keep the repository lightweight. Download pre-recorded walkthroughs from **GitHub Releases**, or regenerate them locally with `uv sync --extra demo && uv run python scripts/record_demo.py`.

---

## Problem & Solution

Sales Development Representatives (SDRs) spend **60%+ of their day** on repetitive prep instead of selling: deciding which deals to prioritize, researching company updates, writing personalized outreach, and scheduling follow-up cadences.

**DealPilot** automates the daily workflow through a resilient **hybrid deterministic + LLM pipeline**:
1. **Deterministic CRM Ingestion & Prioritization** (`CRMRepository` over PostgreSQL, HubSpot, or CSV) — sanitizes untrusted lead inputs against prompt/formula injection, honors `do_not_contact` suppression lists, and deterministically scores & ranks Top-N leads without wasting LLM tokens.
2. **Live Company Intelligence (`ResearchAgent` via Google ADK + Web Search MCP)** — fetches live company news via `Tavily` or `ddgs` DuckDuckGo with TTL caching, input sanitization, and strict fail-closed `SEARCH_MODE=live` enforcement in production.
3. **Persona-Matched Email Drafting (`WriterAgent` via Google ADK)** — applies few-shot style learning (`sdr_001` formal/ROI vs `sdr_002` casual/concise) grounded in verified company research and `approved_value_props`, strictly enforcing `<= 60` char subjects and `<= 150` word bodies via canonical Pydantic schemas.
4. **Hybrid HITL Approval Gate & Deterministic Briefing Delivery** — renders XSS-safe briefings via Jinja2 (`autoescape=True`), queues outbound Google Calendar cadences and Gmail deliveries behind Hybrid HITL approval + `ALLOWED_BRIEFING_DOMAINS` + `EMERGENCY_KILL_SWITCH` guardrails, and stores immutable artifacts in local storage or GCS.

---

## Architecture

![DealPilot Pipeline Architecture](docs/assets/dealpilot_pipeline_poster.png)

```mermaid
flowchart LR
    User["SDR / Cloud Scheduler\n(Authenticated / IAP)"] --> Web["FastAPI Web & API\n(ui/app.py + Jinja2 + SSE)"]
    Web --> Queue["Job Queue\n(Postgres Queue / Cloud Tasks)"]
    Web --> DB[("PostgreSQL / SQLite\nCRMRepository, Runs, Approvals")]
    Queue --> Worker["Async Worker\n(dealpilot-worker / worker.py)"]
    Worker --> DB

    subgraph Pipeline["Hybrid DealPilot Pipeline"]
        S1["1. Deterministic CRM Stage\nSanitize, Suppress & Score"] --> S2["2. Research LLM Agent\n(Google ADK)"]
        S2 --> S3["3. Writer LLM Agent\n(Google ADK + Few-Shot Persona)"]
        S3 --> S4["4. Hybrid HITL Gate &\nDeterministic Briefing / Delivery"]
    end

    Worker --> Pipeline
    S1 -.->|"CRMRepository / FastMCP"| M1["PostgreSQL / HubSpot / CSV\nmcp_servers/crm_server.py"]
    S2 -.->|"Hardened FastMCP"| M2["mcp_servers/web_search_server.py\n(Tavily / ddgs + Cache)"]
    S4 -.->|"Hardened FastMCP"| M3["mcp_servers/calendar_server.py\n(Google Calendar v3)"]
    S4 -.->|"Hardened FastMCP"| M4["mcp_servers/gmail_server.py\n(Gmail v1 + Jinja2 HTML)"]
    S4 --> Art[("Artifact Store\nLocal / GCS")]
```

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full single-org production architecture, persistence schema, HITL state machine, and deployment topology.

---

## Key Engineering Highlights

| Component | Implementation |
|---|---|
| **Hybrid Orchestration** | Deterministic CRM scoring & Jinja2 briefing assembly paired with Google ADK `ResearchAgent` & `WriterAgent` with cost (`MAX_RUN_COST_USD`), call (`MAX_LLM_CALLS`), and timeout (`PIPELINE_TIMEOUT_SECONDS`) budgets |
| **Persistence & CRM Abstraction** | `SQLAlchemy 2.x` + `Alembic` (`db/`), `CRMRepository` supporting PostgreSQL, HubSpot API, and CSV, plus encrypted OAuth token storage (`cryptography` Fernet) |
| **Async Web, SSE & Worker** | `FastAPI` + `Jinja2` + Server-Sent Events (`ui/app.py`) decoupled from durable background execution via PostgreSQL queue or Google Cloud Tasks (`dealpilot-worker`) |
| **Hardened MCP Adapters** | 4 Python **FastMCP** servers (`mcp_servers/`) with strict Pydantic contracts (`models/schemas.py`), timeouts, `tenacity` retries, idempotent Calendar event IDs, and fail-closed live modes |
| **Security & Guardrails** | `pydantic-settings` (`SecretStr`), fail-closed GCP Secret Manager (`security/secret_manager.py`), `<untrusted_data>` prompt-injection defenses, `ALLOWED_BRIEFING_DOMAINS`, `EMERGENCY_KILL_SWITCH`, structured JSON logging with forced prod PII/secret redaction |
| **Quality & Evaluation** | Locked `uv.lock` + PEP 621 `pyproject.toml`, `ruff`, `mypy`, `bandit`, `pip-audit`, `pytest` (`fail_under=80`), and multi-dimensional [`eval/run_eval.py`](eval/run_eval.py) (`gemini-3.6-flash` judge) |

---

## Setup Instructions

### Prerequisites
- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`
- Gemini API key (`GOOGLE_API_KEY` or `GEMINI_API_KEY`) or Vertex AI (`GOOGLE_GENAI_USE_VERTEXAI=true`) for live LLM mode *(optional for `--demo-mode`)*
- *(Optional)* `TAVILY_API_KEY`, `HUBSPOT_ACCESS_TOKEN`, or Google OAuth credentials (`credentials/client_secret.json`)

### Local Development (Recommended: `uv`)

```bash
# 1. Clone repository
git clone https://github.com/puttibenz/dealpilot-ai-agents.git
cd dealpilot-ai-agents

# 2. Create virtual environment and install locked dependencies + dev toolchain
uv sync --extra dev

# 3. Configure environment
cp .env.example .env
# Edit .env and set GOOGLE_API_KEY (or leave unset to test --demo-mode)
```

### Alternative (`pip` + `requirements.txt`)

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

---

## Usage

### 1. Unified CLI (`dealpilot` / `main.py`)

```bash
# Live hybrid pipeline (ADK Research & Writer + Deterministic CRM/Briefing)
uv run dealpilot --sdr-id sdr_001 --output data/briefing_sdr001.html --recipient-email sdr@example.com

# Offline / Demo Mode (exercises real FastMCP stdio servers without an LLM key)
uv run python main.py --demo-mode --sdr-id sdr_001 --search-mode auto --integration-mode mock
```

### 2. FastAPI Web Portal & Async Worker

```bash
# Start the FastAPI web server (health probe: http://localhost:8080/health)
uv run uvicorn ui.app:app --host 0.0.0.0 --port 8080

# Start the durable background worker (for Postgres queue mode)
uv run dealpilot-worker
```

### 3. Google ADK CLI

```bash
uv run adk run agents
```

---

## Agent Evaluation Suite (`eval/run_eval.py`)

Evaluates **Pydantic Schema Validity**, **Business Constraints**, **Persona Style-Matching (LLM-as-a-Judge across `sdr_001` vs `sdr_002`)**, **Cross-Persona Differentiation**, and **Latency / Token Cost / MCP Telemetry**:

```bash
# Offline CI evaluation (real FastMCP stdio servers + deterministic rubric judge)
uv run python eval/run_eval.py --mode mock --personas sdr_001 sdr_002 --top-n 3

# Live Gemini evaluation + LLM-as-a-Judge (uses EVAL_JUDGE_MODEL=gemini-3.6-flash by default)
uv run python eval/run_eval.py --mode live --personas sdr_001 sdr_002 --top-n 3
```

> Generated evaluation artifacts are written to `eval/results/` (gitignored except `.gitkeep`) so benchmark reports never pollute version control.

---

## Cloud Run Deployment & Container Hardening

- [`docker/Dockerfile`](docker/Dockerfile) runs under a dedicated non-root user (`appuser`), enforces `ALLOW_INTERACTIVE_OAUTH=false`, exposes `$PORT` (default `8080`), and defines a container `HEALTHCHECK` probing `/health`.
- [`.dockerignore`](.dockerignore) excludes `.git/`, `.env*`, credentials, `docs/`, `eval/`, `scripts/`, `tests/`, `docker/`, `deploy/`, media files, and local SQLite databases from container layers.
- Production deployments run behind authenticated Cloud Run / Identity-Aware Proxy (IAP) with `USE_SECRET_MANAGER=true` and `APP_ENV=prod` (which fails closed if mock modes, disabled PII masking, or weak session keys are configured).

```bash
# 1. Build & verify container locally
docker build -t dealpilot -f docker/Dockerfile .
docker run -p 8080:8080 -e GOOGLE_API_KEY="$GOOGLE_API_KEY" dealpilot

# 2. Build & push image to Artifact Registry via Cloud Build
export PROJECT_ID="your-gcp-project-id"
export REGION="us-central1"
export IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/dealpilot/dealpilot:latest"

gcloud builds submit . \
  --project "${PROJECT_ID}" \
  --config /dev/stdin <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args: ["build", "-f", "docker/Dockerfile", "-t", "${IMAGE}", "."]
images:
  - "${IMAGE}"
EOF

# 3. Deploy authenticated Cloud Run service (enforces IAM / IAP auth; no public anonymous access)
gcloud run deploy dealpilot \
  --image "${IMAGE}" \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --no-allow-unauthenticated \
  --set-env-vars APP_ENV=prod,LOG_JSON=true,USE_SECRET_MANAGER=true,ADK_MODEL=gemini-3.5-flash-lite,INTEGRATION_MODE=live,SEARCH_MODE=live,CRM_BACKEND=postgres,ARTIFACT_BACKEND=gcs,QUEUE_BACKEND=cloud_tasks
```

*(Grant IAM `roles/run.invoker` only to authorized org users, IAP, or the Cloud Tasks service account. Verify `/health` with an identity token.)*

---

## Quality Gates, Tests & Demo Recording

```bash
# Run test suite with coverage enforcement (>=80%)
uv run pytest -v --cov

# Static analysis, formatting, type-checking, SAST & dependency audit
uv run ruff check .
uv run mypy .
uv run bandit -c pyproject.toml -r agents db mcp_servers models prompts security services tools ui utils config.py main.py
uv run pip-audit

# Optional: re-record demo screenshots/videos locally
uv sync --extra demo
uv run python scripts/record_demo.py
```

---

## Tech Stack

| Component | Technology |
|---|---|
| Agent Framework | Google ADK (`LlmAgent`, `SequentialAgent`, `McpToolset`) |
| LLM Models | Gemini 3.5 Flash-Lite (runtime) & Gemini 3.6 Flash (eval judge) via `config.py` |
| MCP Protocol | Python `mcp` (4 hardened FastMCP `stdio` servers) |
| Persistence & Queue | SQLAlchemy 2.x (async), Alembic, PostgreSQL (`psycopg`) / SQLite (`aiosqlite`), Google Cloud Tasks |
| Web UI & API | FastAPI + Uvicorn + Jinja2 (`autoescape=True`) + Server-Sent Events (SSE) |
| External Integrations | HubSpot CRM, Tavily / DuckDuckGo (`ddgs`), Google Calendar v3 & Gmail v1 |
| Security & Telemetry | GCP Secret Manager, `cryptography` (Fernet), `pydantic-settings` (`SecretStr`), OpenTelemetry, PII-redacting JSON logs |
| Packaging & QA | PEP 621 `pyproject.toml`, `uv` + `uv.lock`, `pytest`, `ruff`, `mypy`, `bandit`, `pip-audit` |

---

## License

Released under the [MIT License](LICENSE). See [`SECURITY.md`](SECURITY.md) for security reporting and production hardening guidance.
