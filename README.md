# DealPilot 🎯

[![CI](https://github.com/puttibenz/dealpilot-ai-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/puttibenz/dealpilot-ai-agents/actions/workflows/ci.yml)

> Multi-Agent AI Sales Assistant that delivers a personalized **Daily Sales Briefing** for SDRs — powered by **Google ADK (`SequentialAgent` + `McpToolset`)** and **4 Python FastMCP Servers**.
>
> *"Your SDR's morning coffee — but for deals."*

---

## Live Demo Preview

![DealPilot Web UI & Pipeline Demo](docs/assets/dealpilot_demo.gif)

- **Full Recorded Walkthrough (MP4):** [`docs/assets/dealpilot_demo.mp4`](docs/assets/dealpilot_demo.mp4)
- **3-Minute Presentation Script:** [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md)
- **Deployment:** Ready for **Google Cloud Run** (non-root Docker + `/health` probe — see [Cloud Run Deployment](#cloud-run-deployment--container-hardening))

| Pipeline Runner (PII-Masked Streaming Logs) | Generated Daily Sales Briefing |
| :---: | :---: |
| ![Pipeline Runner](docs/assets/demo_pipeline_runner.png) | ![Briefing Dashboard](docs/assets/demo_briefing_dashboard.png) |

---

## Problem & Solution

Sales Development Representatives (SDRs) spend **60%+ of their day** on repetitive prep instead of selling: deciding which deals to prioritize, researching company updates, writing personalized outreach, and scheduling follow-up cadences.

**DealPilot** automates the entire daily workflow into a single `SequentialAgent` pipeline:
1. **Top 5 Prioritized Leads** ranked by deal value, deal stage, and recency (with prompt-injection sanitization).
2. **Live Company Intelligence** fetched via Web Search MCP (`Tavily` or free `ddgs` DuckDuckGo news/search with deterministic fallback).
3. **Persona-Matched Email Drafts** generated via few-shot style learning (`sdr_001` formal/ROI vs `sdr_002` casual/concise).
4. **Automated Follow-Up Cadence & Delivery** scheduling Day 0, Day 3, Day 7, and Day 14 touchpoints via Google Calendar MCP and generating/delivering the HTML briefing via Gmail MCP.

---

## Architecture

![DealPilot Pipeline Architecture](data/dealpilot_pipeline_poster.png)

```mermaid
flowchart LR
    CLI["main.py / ui/app.py / adk run"] --> Orch["ADK SequentialAgent (dealpilot_orchestrator)"]
    Orch --> CRM["1. CRM Agent\noutput_key: ranked_leads"]
    CRM --> Res["2. Research Agent\noutput_key: company_research"]
    Res --> Writer["3. Writer Agent\noutput_key: email_drafts"]
    Writer --> Sched["4. Scheduler Agent\noutput_key: scheduler_result"]

    CRM -.->|"McpToolset (stdio)"| M1["mcp_servers/crm_server.py"]
    Res -.->|"McpToolset (stdio)"| M2["mcp_servers/web_search_server.py"]
    Sched -.->|"McpToolset (stdio)"| M3["mcp_servers/calendar_server.py"]
    Sched -.->|"McpToolset (stdio)"| M4["mcp_servers/gmail_server.py"]
```

---

## Key Engineering Highlights

| Component | Implementation |
|---|---|
| **Multi-Agent Orchestration** | Google ADK `SequentialAgent` ([`agents/orchestrator.py`](agents/orchestrator.py)) chaining 4 `LlmAgent`s via `session.state` (`output_key`) |
| **Genuine MCP Integration** | 4 Python **FastMCP** servers (`mcp_servers/`) connected over `stdio` via Google ADK `McpToolset` (`StdioConnectionParams`) |
| **Centralized Configuration** | Single source of truth in [`config.py`](config.py) (`gemini-3.5-flash-lite` default for higher free-tier RPD, env/Secret Manager overrides, model pricing table) |
| **Live Web Search + Fallbacks** | `Tavily` (optional key) -> `ddgs` (free live news/text search) -> deterministic `MOCK_COMPANY_DATABASE` fallback |
| **Security & Hygiene** | GCP Secret Manager ([`security/secret_manager.py`](security/secret_manager.py)), regex prompt-injection sanitization, `stderr`-only PII-masked logging ([`utils/logging.py`](utils/logging.py)), non-root Docker + `.dockerignore` |
| **Evaluation Suite** | [`eval/run_eval.py`](eval/run_eval.py) measuring Pydantic Schema Validity, Business Constraints, Style-Matching LLM-as-a-Judge, Cross-Persona Differentiation, and Latency/Token Cost |

---

## Setup Instructions

### Prerequisites
- Python 3.11+
- Gemini API key (`GOOGLE_API_KEY`) for live LLM mode *(optional for `--demo-mode` over real MCP stdio servers)*
- *(Optional)* `TAVILY_API_KEY` for Tavily web search, or `credentials/client_secret.json` for live Google Calendar/Gmail OAuth

### Local Development

```bash
# 1. Clone repository
git clone https://github.com/puttibenz/dealpilot-ai-agents.git
cd dealpilot-ai-agents

# 2. Create virtual environment
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
cp .env.example .env
# Edit .env and set GOOGLE_API_KEY (or leave unset to test --demo-mode)
```

---

## Usage

### 1. Unified CLI (`main.py`)

```bash
# Live ADK SequentialAgent + Gemini 3.5 Flash-Lite + 4 FastMCP stdio servers
python main.py --sdr-id sdr_001 --output data/briefing_sdr001.html --recipient-email sdr@example.com

# Offline / Demo Mode (executes all 4 real FastMCP stdio servers + live ddgs search without LLM key)
python main.py --demo-mode --sdr-id sdr_001 --search-mode auto --integration-mode mock
```

### 2. Google ADK CLI

```bash
adk run agents
```

### 3. FastAPI Web UI

```bash
python ui/app.py
# Open http://localhost:8080 (health probe: http://localhost:8080/health)
```

---

## Agent Evaluation Suite (`eval/run_eval.py`)

Evaluates **Schema Validity**, **Business Constraints**, **Persona Style-Matching (LLM-as-a-Judge across `sdr_001` vs `sdr_002`)**, **Cross-Persona Differentiation**, and **Latency / Token Cost / MCP Telemetry**:

```bash
# Offline CI evaluation (real FastMCP stdio servers + deterministic rubric judge)
python eval/run_eval.py --mode mock --personas sdr_001 sdr_002 --top-n 3

# Live Gemini evaluation + LLM-as-a-Judge (requires GOOGLE_API_KEY)
python eval/run_eval.py --mode live --personas sdr_001 sdr_002 --top-n 3
```

Latest verified benchmark (`eval/results/latest_summary.md`, `--mode live`, `gemini-3.5-flash-lite`, live `ddgs` web search, LLM-as-a-Judge across `sdr_001` & `sdr_002`):

| Metric | Result | Threshold | Status |
|---|---:|---:|:---:|
| Schema Validity Rate (`CRMAgent`, `ResearchAgent`, `WriterAgent`, `SchedulerAgent`) | **100.0%** | 100.0% | PASS |
| Business Constraint Compliance (`top_n`, sorted scores, <=60 char subject, <150 word body, 4 calendar events/lead) | **100.0%** | >= 90.0% | PASS |
| Pipeline End-to-End Completion Rate | **100.0%** | 100.0% | PASS |
| Mean Style-Match Score (LLM-as-a-Judge: `sdr_001` 5.00, `sdr_002` 4.83) | **4.92 / 5.0** | >= 4.00 | PASS |
| Cross-Persona Differentiation (Jaccard overlap) | **0.153** | < 0.70 | PASS |
| End-to-End Mean Latency / Est. Cost | **54.3 s** / **$0.0578** | — | — |
| Avg MCP Tool Calls / Run | **9.0** | > 0 | PASS |

| Agent | Mean Latency (ms) | Avg Tokens | Est. Cost (USD) | Avg MCP Calls |
|---|---:|---:|---:|---:|
| `crm_agent` | 18,479.5 | 4,615 | $0.002451 | 1.0 |
| `research_agent` | 14,030.7 | 12,748 | $0.006022 | 3.0 |
| `writer_agent` | 3,354.9 | 11,940 | $0.005182 | 0.0 |
| `scheduler_agent` | 14,535.0 | 110,849 | $0.044188 | 5.0 |

---

## Cloud Run Deployment & Container Hardening

- [`docker/Dockerfile`](docker/Dockerfile) runs under a dedicated non-root user (`appuser`), configures `ALLOW_INTERACTIVE_OAUTH=false`, exposes `$PORT` (default `8080`), and defines a container `HEALTHCHECK` probing `/health`.
- [`.dockerignore`](.dockerignore) prevents `.git/`, `.env`, `credentials/`, `token.json`, `tests/`, and generated media from leaking into container layers.

```bash
# Build & verify locally
docker build -t dealpilot -f docker/Dockerfile .
docker run -p 8080:8080 -e GOOGLE_API_KEY="$GOOGLE_API_KEY" dealpilot

# Deploy to Google Cloud Run
gcloud run deploy dealpilot \
  --source . \
  --dockerfile docker/Dockerfile \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars ADK_MODEL=gemini-3.5-flash-lite,USE_SECRET_MANAGER=true,INTEGRATION_MODE=auto
```

*(After deploying, retrieve your live URL via `gcloud run services describe dealpilot --region us-central1 --format='value(status.url)'` and verify the `/health` probe.)*

---

## Automated Tests & Demo Recording

```bash
# Run full unit, MCP stdio protocol, ADK McpToolset, config hygiene, and eval tests
pytest -v

# Re-record Web UI demo video (MP4), README GIF, and screenshots
pip install -r requirements-dev.txt
python scripts/record_demo.py
```

---

## Tech Stack

| Component | Technology |
|---|---|
| Agent Framework | Google ADK (`SequentialAgent`, `LlmAgent`, `McpToolset`) |
| LLM | Gemini 3.5 Flash-Lite (`config.py`) |
| MCP Protocol | Python `mcp` (FastMCP `stdio` servers) |
| Web Search | Tavily API (optional) + `ddgs` (DuckDuckGo live news/text) |
| Google APIs | `google-api-python-client` (Calendar v3 & Gmail v1 inside MCP servers) |
| Web UI | FastAPI + Uvicorn + Jinja2 |
| Security | Google Cloud Secret Manager, Prompt Sanitization, PII Masking (`stderr`) |
| Containerization | Docker (non-root `appuser`, `.dockerignore`, `/health`) -> Cloud Run |
| Testing & Media | `pytest`, `pytest-asyncio`, Playwright, PyAV, Pillow |
