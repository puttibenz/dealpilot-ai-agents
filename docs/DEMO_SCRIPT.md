# DealPilot AI Agents — 3-Minute Demo Video Script & Shot List

**Target Duration:** ~3:00  
**Audience:** Engineering hiring managers, AI engineers, and technical reviewers  
**Visual Assets:** Recorded via `python scripts/record_demo.py` (`docs/assets/dealpilot_demo.mp4` & `docs/assets/dealpilot_demo.gif`)

---

## 0:00 – 0:30 | Hook & Problem Statement
- **Visual:** Show `README.md` hero banner & [`data/dealpilot_pipeline_poster.png`](../data/dealpilot_pipeline_poster.png).
- **Voiceover:**
  > "Sales Development Representatives spend over 60% of their day on non-selling work: figuring out who to follow up with, researching recent company news, and rewriting repetitive outreach emails.
  > **DealPilot** turns that morning prep into a fully automated, single-click Daily Sales Briefing powered by Google ADK and real Model Context Protocol (MCP) servers."

---

## 0:30 – 1:05 | Architecture & Real FastMCP Integration
- **Visual:** Show the architecture diagram in `README.md` and briefly highlight `agents/orchestrator.py`, `mcp_servers/`, and `config.py`.
- **Voiceover:**
  > "Under the hood, DealPilot runs a 4-stage `SequentialAgent` orchestrator in Google ADK using a single centralized model config (`gemini-3.5-flash-lite` in `config.py`).
  > Instead of calling APIs directly inside agent code, each domain tool is isolated behind a real Python **FastMCP** server connected over `stdio` via ADK's `McpToolset`:
  > 1. **CRM MCP** ingests leads, sanitizes prompt-injection patterns, and ranks win probability.
  > 2. **Web Search MCP** queries live company news via Tavily or DuckDuckGo (`ddgs`), with safe fallback handling.
  > 3. **Writer Agent** applies few-shot persona learning to draft tailored emails under 150 words.
  > 4. **Calendar & Gmail MCP** schedules the 4-step follow-up cadence (Day 0, 3, 7, 14) and generates + delivers the HTML briefing."

---

## 1:05 – 2:00 | Live Web UI & End-to-End Pipeline Demo
- **Visual:** Play Playwright recording (`docs/assets/dealpilot_demo.mp4`):
  - Dashboard at `http://localhost:8080` (`docs/assets/demo_dashboard_empty.png`) -> select SDR persona (`Somchai` vs `Kevin`).
  - Click **Run Daily Pipeline** -> watch live PII-masked terminal streaming on `/run` (`docs/assets/demo_pipeline_runner.png`).
  - Click **View Generated Report** -> scroll through the Top Prioritized Deals table, live company news & sources, personalized email draft, and Calendar MCP follow-up table (`docs/assets/demo_briefing_dashboard.png`).
- **Voiceover:**
  > "Here is the live FastAPI portal. We select an SDR persona—like Somchai for formal, metrics-driven outreach—and trigger the pipeline. You can watch all four steps stream in real time with PII masking applied to every log line. Once complete, the generated Daily Briefing shows our ranked leaderboard, live company intelligence with cited sources, persona-matched email drafts, and the 4-touch Google Calendar cadence."

---

## 2:00 – 2:35 | Automated Agent Evaluation Suite (`eval/run_eval.py`)
- **Visual:** Show terminal output of `python eval/run_eval.py` and `eval/results/latest_summary.md`.
- **Voiceover:**
  > "To verify reliability before shipping, we built a multi-dimensional evaluation suite in `eval/run_eval.py`. It checks 100% Pydantic schema validity and business constraints across all 4 agents, runs an LLM-as-a-Judge across both SDR personas (`sdr_001` vs `sdr_002`) on tone, greeting fidelity, research grounding, and CTA clarity, and tracks per-agent latency, token usage, USD cost, and MCP tool calls."

---

## 2:35 – 3:00 | Security, Container Hardening & Cloud Run Deployment
- **Visual:** Show `docker/Dockerfile`, `.dockerignore`, `utils/logging.py`, and Cloud Run deploy command in `README.md`.
- **Voiceover:**
  > "Finally, DealPilot is hardened for production on Google Cloud Run: secrets route through Google Cloud Secret Manager, CRM inputs are sanitized against prompt injection, logs mask PII on `stderr`, and the container runs as a non-root user with a `.dockerignore` and `/health` probe. Check out the repo to run the unified CLI (`python main.py`) or the evaluation suite yourself."
