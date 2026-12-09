"""
FastAPI Web Portal — DealPilot Dashboard & Multi-Agent Execution Controller
"""

from __future__ import annotations

import html as html_lib
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse

from agents.writer_agent import load_sdr_style
from config import PROJECT_ROOT, get_settings
from utils.logging import mask_pii

app = FastAPI(title="DealPilot AI Sales Assistant Portal")

DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_BRIEFING_FILE = DATA_DIR / "briefing_sdr001.html"
ACTIVE_BRIEFING_PATH: Path = DEFAULT_BRIEFING_FILE
pipeline_process: Optional[subprocess.Popen] = None


def _current_briefing_file(sdr_id: Optional[str] = None) -> Path:
    if sdr_id:
        candidate = DATA_DIR / f"briefing_{sdr_id.replace('_', '')}.html"
        if candidate.exists():
            return candidate
    if ACTIVE_BRIEFING_PATH.exists():
        return ACTIVE_BRIEFING_PATH
    return DEFAULT_BRIEFING_FILE


@app.get("/health")
@app.get("/api/health")
def health_check():
    """Health check endpoint for Cloud Run & container health probes."""
    settings = get_settings()
    return {
        "status": "healthy",
        "service": "dealpilot-ai-agents",
        "model": settings.adk_model,
        "search_mode": settings.search_mode,
        "integration_mode": settings.integration_mode,
        "mcp_servers": [
            "mcp_servers.crm_server",
            "mcp_servers.web_search_server",
            "mcp_servers.calendar_server",
            "mcp_servers.gmail_server",
        ],
    }


@app.get("/", response_class=HTMLResponse)
async def dashboard(sdr_id: str = Query(default="sdr_001")):
    """Main dashboard page displaying the Daily Sales Briefing Report."""
    briefing_file = _current_briefing_file(sdr_id)
    has_report = briefing_file.exists()
    sdr_profile = load_sdr_style(sdr_id)
    sdr_name = html_lib.escape(str(sdr_profile.get("sdr_name", sdr_id)))
    rel_source = f"data/{briefing_file.name}"
    settings = get_settings()
    has_api_key = bool(settings.google_api_key)
    mode_badge = (
        f"Live ADK + FastMCP ({html_lib.escape(settings.adk_model)})"
        if has_api_key
        else "MCP Demo Mode (4 Real FastMCP Stdio Servers)"
    )

    report_block = (
        f"""
        <div class="report-info">
            <div class="report-title">Latest: Daily Sales Briefing Report — {sdr_name} ({html_lib.escape(sdr_id)})</div>
            <div style="font-size: 14px; color: #64748b;">Source: {html_lib.escape(rel_source)} | Engine: {mode_badge}</div>
        </div>
        <div class="iframe-container">
            <iframe src="/view-raw-report?sdr_id={html_lib.escape(sdr_id)}"></iframe>
        </div>
        """
        if has_report
        else f"""
        <div class="empty-state">
            <div style="font-size: 60px; margin-bottom: 20px;">&#9749;</div>
            <h2>No daily briefing report generated yet</h2>
            <p>Trigger the DealPilot SequentialAgent pipeline to rank CRM leads, search live company news via Web Search MCP, draft persona-matched emails, and schedule Google Calendar follow-ups.</p>
            <a href="/run?sdr_id={html_lib.escape(sdr_id)}" class="btn-run" style="font-size: 16px; padding: 14px 28px;">Trigger Multi-Agent Pipeline</a>
        </div>
        """
    )

    sel_001 = "selected" if sdr_id == "sdr_001" else ""
    sel_002 = "selected" if sdr_id == "sdr_002" else ""

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>DealPilot AI Portal</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;700&display=swap" rel="stylesheet">
    <style>
        body {{
            font-family: 'Outfit', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background-color: #f8fafc;
            color: #0f172a;
            margin: 0;
            padding: 0;
            line-height: 1.5;
        }}
        .navbar {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            background-color: #ffffff;
            border-bottom: 1px solid #e2e8f0;
            padding: 16px 40px;
            gap: 16px;
        }}
        .logo {{
            font-size: 22px;
            font-weight: 700;
            color: #4f46e5;
            text-decoration: none;
            display: flex;
            align-items: center;
            gap: 8px;
        }}
        .nav-controls {{
            display: flex;
            align-items: center;
            gap: 12px;
        }}
        .persona-select {{
            padding: 8px 12px;
            border-radius: 8px;
            border: 1px solid #cbd5e1;
            font-family: inherit;
            font-size: 14px;
            background: #ffffff;
            color: #0f172a;
        }}
        .btn-run {{
            background: linear-gradient(135deg, #4f46e5, #7c3aed);
            color: white;
            border: none;
            padding: 10px 20px;
            border-radius: 8px;
            font-weight: 600;
            cursor: pointer;
            text-decoration: none;
            transition: opacity 0.2s;
            font-size: 14px;
            display: inline-block;
        }}
        .btn-run:hover {{ opacity: 0.9; }}
        .main-container {{
            max-width: 1200px;
            margin: 32px auto;
            padding: 0 20px;
        }}
        .empty-state {{
            background-color: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 16px;
            padding: 80px 40px;
            text-align: center;
            box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);
            max-width: 640px;
            margin: 70px auto;
        }}
        .empty-state h2 {{ font-size: 28px; margin-top: 0; color: #0f172a; }}
        .empty-state p {{ color: #475569; font-size: 16px; margin-bottom: 30px; }}
        .iframe-container {{
            background-color: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 16px;
            overflow: hidden;
            box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);
            height: 82vh;
        }}
        iframe {{ width: 100%; height: 100%; border: none; }}
        .report-info {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 16px;
            flex-wrap: wrap;
            gap: 8px;
        }}
        .report-title {{ font-size: 20px; font-weight: 700; color: #0f172a; }}
    </style>
</head>
<body>
    <nav class="navbar">
        <a href="/?sdr_id={html_lib.escape(sdr_id)}" class="logo">DealPilot AI Portal</a>
        <div class="nav-controls">
            <label for="sdr-select" style="font-size: 13px; color: #475569;">SDR Persona:</label>
            <select id="sdr-select" class="persona-select" onchange="window.location.href='/?sdr_id=' + this.value">
                <option value="sdr_001" {sel_001}>Somchai (sdr_001 - Formal/ROI)</option>
                <option value="sdr_002" {sel_002}>Kevin (sdr_002 - Casual/Concise)</option>
            </select>
            <a id="run-pipeline-link" href="/run?sdr_id={html_lib.escape(sdr_id)}" class="btn-run">Run Daily Pipeline</a>
        </div>
    </nav>
    <div class="main-container">
        {report_block}
    </div>
</body>
</html>"""
    return HTMLResponse(content=html_content)


@app.get("/view-raw-report")
def view_raw_report(sdr_id: str = Query(default="sdr_001")):
    """Render the generated HTML briefing report directly inside the iframe."""
    briefing_file = _current_briefing_file(sdr_id)
    if briefing_file.exists():
        return HTMLResponse(content=briefing_file.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>No report found</h1>")


@app.get("/run", response_class=HTMLResponse)
def run_pipeline_page(
    sdr_id: str = Query(default="sdr_001"),
    search_mode: str = Query(default=""),
):
    """Control panel page running the multi-agent pipeline with live terminal log polling."""
    settings = get_settings()
    recipient_email = settings.briefing_recipient_email
    resolved_search = search_mode or settings.search_mode
    sdr_profile = load_sdr_style(sdr_id)
    sdr_name = html_lib.escape(str(sdr_profile.get("sdr_name", sdr_id)))
    style_desc = html_lib.escape(str(sdr_profile.get("style_description", "")))
    has_api_key = bool(settings.google_api_key)
    runtime_mode_label = (
        f"Live ADK SequentialAgent ({html_lib.escape(settings.adk_model)} + 4 FastMCP Servers)"
        if has_api_key
        else "MCP Demo Mode (4 Real FastMCP Stdio Servers, GOOGLE_API_KEY unset)"
    )

    html_page = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>DealPilot Pipeline Runner</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;700&display=swap" rel="stylesheet">
    <style>
        body {{
            font-family: 'Outfit', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background-color: #0f172a;
            color: #f8fafc;
            margin: 0;
            padding: 40px 20px;
        }}
        .runner-card {{
            max-width: 820px;
            margin: 0 auto;
            background-color: #1e293b;
            border: 1px solid #334155;
            border-radius: 16px;
            padding: 30px;
            box-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.3);
        }}
        h2 {{
            margin-top: 0;
            font-size: 24px;
            color: #38bdf8;
            border-bottom: 1px solid #334155;
            padding-bottom: 12px;
        }}
        .parameter-box {{
            background-color: #0f172a;
            padding: 16px;
            border-radius: 8px;
            border: 1px solid #334155;
            font-size: 14px;
            margin-bottom: 20px;
        }}
        .terminal-box {{
            background-color: #020617;
            border: 1px solid #1e293b;
            border-radius: 8px;
            height: 390px;
            overflow-y: auto;
            padding: 20px;
            font-family: monospace;
            font-size: 13px;
            line-height: 1.6;
            color: #34d399;
            margin-bottom: 20px;
            white-space: pre-wrap;
        }}
        .btn-action {{
            background: linear-gradient(135deg, #4f46e5, #7c3aed);
            color: white;
            border: none;
            padding: 12px 24px;
            border-radius: 8px;
            font-weight: 600;
            cursor: pointer;
            font-size: 15px;
            display: inline-block;
            text-decoration: none;
        }}
        .btn-back {{
            background: transparent;
            border: 1px solid #475569;
            color: #94a3b8;
            padding: 12px 24px;
            border-radius: 8px;
            font-size: 15px;
            text-decoration: none;
            margin-right: 12px;
        }}
        .status-tag {{
            font-weight: bold;
            color: #e2e8f0;
            display: flex;
            align-items: center;
            gap: 8px;
            margin-bottom: 12px;
        }}
        .spinner {{
            width: 16px;
            height: 16px;
            border: 2px solid #38bdf8;
            border-top: 2px solid transparent;
            border-radius: 50%;
            animation: spin 1s linear infinite;
            display: inline-block;
        }}
        @keyframes spin {{
            0% {{ transform: rotate(0deg); }}
            100% {{ transform: rotate(360deg); }}
        }}
    </style>
</head>
<body>
    <div class="runner-card">
        <h2>DealPilot Agentic Pipeline Controller</h2>
        <div class="parameter-box">
            <div style="margin-bottom: 8px;"><strong>Daily Briefing Pipeline Configuration:</strong></div>
            <div><strong>Persona:</strong> {sdr_name} ({html_lib.escape(sdr_id)}) &mdash; {style_desc}</div>
            <div><strong>Recipient Email:</strong> {html_lib.escape(recipient_email)}</div>
            <div><strong>Execution Engine:</strong> {runtime_mode_label} | <strong>Web Search:</strong> {html_lib.escape(resolved_search)}</div>
        </div>

        <div class="status-tag" id="status-tag">
            <span class="spinner" id="spinner"></span>
            <span id="status-text">Initializing Multi-Agent MCP pipeline...</span>
        </div>

        <div class="terminal-box" id="terminal"></div>

        <div style="display: flex; justify-content: flex-end;">
            <a href="/?sdr_id={html_lib.escape(sdr_id)}" class="btn-back">Back to Dashboard</a>
            <a href="/?sdr_id={html_lib.escape(sdr_id)}" class="btn-action" id="btn-view" style="display: none;">View Generated Report</a>
        </div>
    </div>

    <script>
        const terminal = document.getElementById('terminal');
        const statusText = document.getElementById('status-text');
        const spinner = document.getElementById('spinner');
        const btnView = document.getElementById('btn-view');

        terminal.innerHTML = "=== INITIALIZING PIPELINE RUN ===\\n";

        fetch('/run/start?sdr_id={html_lib.escape(sdr_id)}&search_mode={html_lib.escape(resolved_search)}')
            .then(response => response.json())
            .then(data => {{
                terminal.innerHTML += "System initialized (" + (data.mode || "live") + "). Running sequential agents...\\n";

                const pollInterval = setInterval(() => {{
                    fetch('/run/status')
                        .then(res => res.json())
                        .then(status => {{
                            if (status.logs) {{
                                terminal.innerHTML = "=== INITIALIZING PIPELINE RUN ===\\n" + status.logs;
                                terminal.scrollTop = terminal.scrollHeight;

                                if (status.logs.includes("[Step 1]")) {{
                                    statusText.innerText = "Step 1/4: Ranking CRM leads via CRM MCP...";
                                }}
                                if (status.logs.includes("[Step 2]")) {{
                                    statusText.innerText = "Step 2/4: Researching companies via Web Search MCP...";
                                }}
                                if (status.logs.includes("[Step 3]")) {{
                                    statusText.innerText = "Step 3/4: Drafting personalized emails via Writer Agent...";
                                }}
                                if (status.logs.includes("[Step 4]")) {{
                                    statusText.innerText = "Step 4/4: Scheduling Calendar & sending Briefing via MCP...";
                                }}
                            }}

                            if (!status.is_running) {{
                                clearInterval(pollInterval);
                                if (status.exit_code === 0 || status.exit_code === null) {{
                                    statusText.innerText = "Multi-Agent MCP pipeline run completed successfully!";
                                    statusText.style.color = "#34d399";
                                    btnView.style.display = "inline-block";
                                }} else {{
                                    statusText.innerText = "Pipeline finished with exit code " + status.exit_code;
                                    statusText.style.color = "#f87171";
                                }}
                                spinner.style.display = "none";
                            }}
                        }})
                        .catch(err => console.error("Error fetching pipeline status:", err));
                }}, 600);
            }})
            .catch(err => {{
                terminal.innerHTML += "[ERROR] Failed to start pipeline runner: " + err + "\\n";
                statusText.innerText = "Error starting pipeline!";
                statusText.style.color = "#ef4444";
                spinner.style.display = "none";
            }});
    </script>
</body>
</html>"""
    return HTMLResponse(content=html_page)


@app.get("/run/start")
def start_pipeline(
    sdr_id: str = Query(default="sdr_001"),
    search_mode: str = Query(default=""),
    demo: bool = Query(default=False),
):
    """Start main.py in the background and stream PII-masked logs to data/pipeline_run.log."""
    global pipeline_process, ACTIVE_BRIEFING_PATH

    if pipeline_process and pipeline_process.poll() is None:
        return {"status": "already_running"}

    settings = get_settings()
    DATA_DIR.mkdir(exist_ok=True)
    log_file_path = DATA_DIR / "pipeline_run.log"
    if log_file_path.exists():
        try:
            log_file_path.unlink()
        except Exception:
            pass

    safe_sdr = "sdr_002" if sdr_id == "sdr_002" else "sdr_001"
    out_file = DATA_DIR / f"briefing_{safe_sdr.replace('_', '')}.html"
    ACTIVE_BRIEFING_PATH = out_file

    use_demo = demo or not bool(settings.google_api_key)
    resolved_search = search_mode or settings.search_mode

    cmd = [
        sys.executable,
        "-u",
        str(PROJECT_ROOT / "main.py"),
        "--sdr-id",
        safe_sdr,
        "--output",
        str(out_file),
        "--recipient-email",
        settings.briefing_recipient_email,
        "--search-mode",
        resolved_search,
        "--integration-mode",
        settings.integration_mode,
    ]
    if use_demo:
        cmd.append("--demo-mode")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)

    try:
        with open(log_file_path, "w", encoding="utf-8", errors="replace") as log_file:
            pipeline_process = subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
            )
        return {
            "status": "started",
            "mode": "demo" if use_demo else "live",
            "sdr_id": safe_sdr,
            "output": str(out_file),
        }
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


@app.get("/run/status")
def get_pipeline_status():
    """Return masked pipeline logs and process completion state."""
    global pipeline_process

    log_file_path = DATA_DIR / "pipeline_run.log"
    logs = ""
    if log_file_path.exists():
        try:
            logs = log_file_path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            logs = f"Error reading logs: {exc}"

    masked_logs = mask_pii(logs)
    exit_code: Optional[int] = None
    is_running = False
    if pipeline_process is not None:
        exit_code = pipeline_process.poll()
        is_running = exit_code is None

    return {
        "is_running": is_running,
        "exit_code": exit_code,
        "logs": masked_logs,
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
