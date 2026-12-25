# DealPilot Architecture

> **Status:** Active — Single-Org Production-Ready Architecture  
> **Supersedes:** [`docs/archive/capstone_plan_v1.md`](archive/capstone_plan_v1.md)

## 1. System Overview & Design Principles

DealPilot is a **single-organization, production-hardened AI sales assistant** that generates and delivers personalized **Daily Sales Briefings** for Sales Development Representatives (SDRs).

The architecture follows five core production principles:

1. **Deterministic Where Possible, LLM Where Valuable:**
   - Lead ingestion, sanitization, suppression filtering, numeric scoring, Jinja2 HTML rendering, and outbound delivery are executed **deterministically in Python** rather than delegated to an LLM.
   - Only tasks requiring synthesis and stylistic writing—**Company Intelligence (`ResearchAgent`)** and **Persona-Matched Email Drafting (`WriterAgent`)**—invoke LLMs via Google ADK. This cuts latency and token cost while eliminating hallucinated scores, malformed HTML, and unintended tool calls.
2. **Fail-Closed Production Invariants:**
   - Validated at startup by `config.py` (`pydantic-settings`). When `APP_ENV=prod`, mock search/integration modes, disabled PII masking, interactive OAuth flows, and insecure default session keys raise immediate configuration errors.
3. **Decoupled Web & Durable Worker Execution:**
   - `ui/app.py` (FastAPI + Jinja2 + SSE) never blocks HTTP workers on long-running pipelines or spawns ad-hoc subprocesses. Runs are enqueued to a durable queue (**PostgreSQL** or **Google Cloud Tasks**) and processed asynchronously by `dealpilot-worker` (`worker.py`).
4. **Hybrid Human-in-the-Loop (HITL) Safety:**
   - Internal briefings to allowlisted domains (`ALLOWED_BRIEFING_DOMAINS`) can auto-deliver (`AUTO_SEND_BRIEFING=true`), while outbound prospect emails and follow-up calendar mutations can require explicit SDR approval before execution. An `EMERGENCY_KILL_SWITCH` halts all external actions immediately.
5. **Defense in Depth Around Untrusted Data:**
   - External CRM records and web search snippets are treated as hostile input: stripped of control characters/formula prefixes, tagged inside `<untrusted_data>` delimiters before reaching prompts, validated against strict Pydantic schemas on output, and auto-escaped by Jinja2 during HTML generation.

---

## 2. End-to-End Architecture

```mermaid
flowchart TB
    subgraph Clients["Authenticated Entry Points"]
        Browser["SDR Browser\n(Cloud Run IAP / Signed Session)"]
        Scheduler["Cloud Scheduler / Cron\n(OIDC Service Account)"]
        CLI["Unified CLI\n(dealpilot / main.py)"]
    end

    subgraph WebTier["Web & API Service (ui/app.py)"]
        API["FastAPI Routes\nRuns, Approvals, Briefings, /health"]
        SSE["SSE Event Stream\nLive Run Telemetry"]
        Templates["Jinja2 Templates\n(autoescape=True)"]
    end

    subgraph AsyncTier["Durable Queue & Worker"]
        Queue["Queue Adapter\n(Postgres Queue / Cloud Tasks)"]
        Worker["dealpilot-worker\n(worker.py)"]
    end

    subgraph Pipeline["Hybrid DealPilot Pipeline"]
        Stage1["Stage 1: Deterministic CRM\nCRMRepository -> Sanitize -> Suppress -> Score"]
        Stage2["Stage 2: ResearchAgent (ADK)\nGemini + Web Search MCP + TTL Cache"]
        Stage3["Stage 3: WriterAgent (ADK)\nGemini + Few-Shot SDRProfile + Guardrails"]
        Stage4["Stage 4: Hybrid HITL & Delivery\nApproval Queue + Jinja2 Briefing + Calendar/Gmail"]
        Stage1 --> Stage2 --> Stage3 --> Stage4
    end

    subgraph MCP["Hardened FastMCP Adapters (mcp_servers/)"]
        MCP_CRM["crm_server.py"]
        MCP_Web["web_search_server.py\n(Tavily / ddgs)"]
        MCP_Cal["calendar_server.py\n(Google Calendar v3)"]
        MCP_Gmail["gmail_server.py\n(Gmail v1)"]
    end

    subgraph Storage["State, Secrets & Artifacts"]
        DB[("PostgreSQL / SQLite\nSQLAlchemy + Alembic")]
        Artifacts[("Artifact Store\nLocal FS / GCS")]
        Secrets["GCP Secret Manager\n(Fail-Closed TTL Cache)"]
        OTel["Structured JSON Logs +\nOpenTelemetry Traces"]
    end

    Browser --> API
    Scheduler --> API
    API --> Queue
    API --> DB
    API --> Templates
    SSE --> DB
    Queue --> Worker
    CLI --> Pipeline
    Worker --> Pipeline

    Stage1 --> DB
    Stage1 -.-> MCP_CRM
    Stage2 -.-> MCP_Web
    Stage4 -.-> MCP_Cal
    Stage4 -.-> MCP_Gmail
    Stage4 --> Artifacts
    Stage4 --> DB

    WebTier --> Secrets
    Worker --> Secrets
    WebTier --> OTel
    Worker --> OTel
```

---

## 3. Repository & Module Layout

| Path | Responsibility |
|---|---|
| `config.py` | Single source of truth (`pydantic-settings` `BaseSettings`, `SecretStr`, prod invariants, model pricing table, retry-enabled ADK Gemini builder). |
| `models/schemas.py` | Canonical Pydantic v2 domain schemas (`Lead`, `RankedLead`, `CompanyResearch`, `DraftEmailSchema`, `LeadEmailDraft`, `CalendarEvent`, `EmailDeliveryResult`, `BriefingItem`, `SDRProfile`, `RunMetrics`, `IntegrationError`). |
| `prompts/` | Versioned prompt templates (`*.txt`) with SHA-256 hashing via `prompts/loader.py`, `<untrusted_data>` delimiters, and anti-hallucination constraints. |
| `db/` | Async SQLAlchemy 2.x engine/session factory, ORM models (runs, leads, SDR profiles, approval actions, encrypted OAuth tokens, audit events), Alembic migrations, and `CRMRepository`. |
| `services/` | Domain orchestration services, queue backends (PostgreSQL / Cloud Tasks), artifact storage backends (local / GCS), and isolated dev/test mock fixtures (`mock_fixtures.py`). |
| `agents/` | Google ADK `ResearchAgent`, `WriterAgent`, orchestrator glue, and execution budget enforcement (`MAX_RUN_COST_USD`, `MAX_LLM_CALLS`, `PIPELINE_TIMEOUT_SECONDS`). |
| `tools/` | Pure business-logic adapters for CRM scoring/sanitization, web search (`httpx` pool + `tenacity` retries + bounded LRU cache), Jinja2 briefing rendering, Gmail delivery, and Google Calendar cadence scheduling. |
| `mcp_servers/` | 4 FastMCP `stdio` servers (`crm_server.py`, `web_search_server.py`, `calendar_server.py`, `gmail_server.py`) and ADK `McpToolset` factory. |
| `security/` | Fail-closed Secret Manager client (`secret_manager.py`), symlink/traversal-safe path resolver (`paths.py`), outbound policy & input sanitization guards (`policies.py`), and Fernet token encryption. |
| `utils/` | Structured JSON / stderr logging with mandatory prod PII & secret redaction (`logging.py`) and OpenTelemetry tracing hooks. |
| `ui/` | FastAPI application (`app.py`), Jinja2 HTML templates (`ui/templates/`), SSE streaming, CSRF/session protection, and `/health` / `/ready` probes. |
| `main.py` / `worker.py` | CLI entrypoint (`dealpilot`) and background queue consumer (`dealpilot-worker`). |
| `eval/` | Offline deterministic and live LLM-as-a-Judge (`gemini-3.6-flash`) evaluation harness (`run_eval.py`, `judge.py`, `metrics.py`). |

---

## 4. Hybrid Pipeline Execution & Guardrails

### Stage 1 — Deterministic CRM Ingestion & Scoring
- Loads leads through `CRMRepository` (`CRM_BACKEND=postgres`, `hubspot`, or `csv`).
- Validates numeric deal values and UTC-normalized `last_contact_date`; invalid rows are rejected with redacted warnings rather than silently defaulted.
- Filters out `do_not_contact=true` leads and organization suppression lists.
- Applies `sanitize_csv_cell` (neutralizing `=`, `+`, `-`, `@`, `\t`, `\r` formula prefixes) and `sanitize_untrusted_text`.
- Deterministically computes a 0–100 priority score weighted across deal value, recency, and deal stage, producing Top-N `RankedLead` records.

### Stage 2 — Research LLM Agent (`ResearchAgent`)
- Invokes the Web Search FastMCP server (`Tavily` Bearer auth -> `ddgs` DuckDuckGo fallback; raises `IntegrationError` under `SEARCH_MODE=live` if live providers fail).
- Reuses a pooled `httpx.Client` with explicit timeouts, `tenacity` retries on 429/5xx/timeouts, and a bounded TTL cache (`RESEARCH_CACHE_TTL_SECONDS`).
- Wraps scraped titles and snippets in `<untrusted_data>` tags and enforces `CompanyResearch` schema output (`1–3` news items, cited sources, zero fabricated mock overrides on live results).

### Stage 3 — Writer LLM Agent (`WriterAgent`)
- Loads the SDR's `SDRProfile` (style description, few-shot past replies, `approved_value_props`, timezone, locale).
- Enforces anti-hallucination rules (prohibiting invented ROI percentages not grounded in `approved_value_props`) and validates strict constraints (`subject <= 60` chars, `body <= 150` words) via `DraftEmailSchema`.

### Stage 4 — Hybrid HITL & Deterministic Briefing / Cadence Delivery
- Renders the Daily Sales Briefing using `ui/templates/briefing_email.html` with Jinja2 `autoescape=True` and system fonts (no third-party font beacons).
- Saves immutable briefing artifacts to local storage (`ARTIFACT_BACKEND=local`) or Google Cloud Storage (`ARTIFACT_BACKEND=gcs`).
- Checks `EMERGENCY_KILL_SWITCH` and `ALLOWED_BRIEFING_DOMAINS` before any external delivery.
- Generates deterministic, idempotent Calendar event IDs (RFC base32hex safe) adjusted to the SDR's timezone and skipping weekends (Saturday/Sunday rolled to Monday).
- Persists pending outbound actions for SDR review/approval when Hybrid HITL gating is enabled.

---

## 5. Persistence, Secrets & Reliability

- **Relational State (`db/`):** SQLAlchemy 2.x async engine backed by PostgreSQL (`psycopg[binary]`) in staging/prod and SQLite (`aiosqlite`) in local development; schema changes managed via Alembic.
- **Encrypted OAuth Tokens:** Google OAuth refresh tokens are scoped to least privilege (`calendar.events`, `gmail.send`), refreshed in-place, and encrypted at rest with Fernet (`TOKEN_ENCRYPTION_KEY`).
- **Secrets Management:** `security/secret_manager.py` uses a thread-safe singleton `SecretManagerServiceClient` with a 300s TTL cache and 5s RPC timeout. When `USE_SECRET_MANAGER=true`, missing project configuration or RPC errors fail closed with `SecretManagerError`.
- **Execution Budgets:** Every pipeline run tracks `prompt_tokens`, `candidates_tokens`, `estimated_cost_usd`, LLM call counts, and wall-clock duration against `MAX_RUN_COST_USD`, `MAX_LLM_CALLS`, and `PIPELINE_TIMEOUT_SECONDS`.

---

## 6. Observability & Evaluation

- **Logging:** Structured JSON logs (`LOG_JSON=true`, auto-enabled in staging/prod) emitted to `stderr` so MCP `stdio` JSON-RPC framing is never corrupted. PII and secret redaction covers emails, international/US phone numbers, API keys (`AIza...`, `tvly-...`, `sk-...`, `pat-...`), `Authorization: Bearer` headers, URL secret params, SSNs, and credit card numbers.
- **Tracing:** OpenTelemetry API/SDK + FastAPI instrumentation (`opentelemetry-instrumentation-fastapi`) propagates trace context across web requests, queued jobs, and pipeline stages.
- **Evaluation:** `eval/run_eval.py` separates offline deterministic CI checks (`--mode mock`) from live LLM-as-a-Judge benchmarks (`--mode live`, `EVAL_JUDGE_MODEL=gemini-3.6-flash`), recording prompt SHA-256 hashes, schema validity, constraint compliance, cross-persona differentiation, latency, and USD cost.

---

## 7. Single-Org GCP Production Topology

| Cloud Component | Role |
|---|---|
| **Cloud Run (Web)** | Runs `uvicorn ui.app:app`, authenticated via IAM / IAP (`--no-allow-unauthenticated`), serves UI/API/SSE and enqueues jobs. |
| **Cloud Run (Worker)** | Runs `dealpilot-worker` (or Cloud Tasks HTTP target), executes hybrid pipelines within strict cost/time budgets. |
| **Cloud SQL (PostgreSQL)** | Primary store for CRM repository, pipeline runs, HITL approvals, audit logs, and encrypted OAuth tokens. |
| **Cloud Tasks** | Durable, retryable job delivery between Web and Worker (`QUEUE_BACKEND=cloud_tasks`). |
| **Cloud Storage (GCS)** | Immutable storage for generated HTML briefings (`ARTIFACT_BACKEND=gcs`). |
| **Secret Manager** | Authoritative secret store (`google-api-key`, `database-url`, `token-encryption-key`, `session-secret-key`, `tavily-api-key`, `hubspot-access-token`). |
| **Artifact Registry & Cloud Build** | Builds hardened non-root container images from `docker/Dockerfile` with locked `requirements.txt` / `uv.lock`. |
