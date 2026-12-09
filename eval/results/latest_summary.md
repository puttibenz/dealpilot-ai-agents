# DealPilot Agent Evaluation Report

- **Timestamp:** `2026-12-09T11:18:35.598240`
- **Eval Mode:** `live` | **Search Mode:** `auto` | **Model:** `gemini-3.5-flash-lite`
- **Overall Verdict:** **PASS**

## 1. Overall Quality & Compliance Summary

| Metric | Value | Threshold | Status |
|---|---:|---:|:---:|
| Schema Validity Rate | 100.0% | 100.0% | PASS |
| Business Constraint Compliance | 100.0% | >= 90.0% | PASS |
| Pipeline Completion Rate | 100.0% | 100.0% | PASS |
| Mean Style-Match Score (1–5) | 4.92 / 5.0 | >= 4.00 | PASS |
| Cross-Persona Differentiation | Overlap 0.153 | Distinct (<0.70) | PASS |

## 2. Style-Matching Rubric by Persona

| Persona | Tone (1–5) | Greeting/Sign-off (1–5) | Grounding (1–5) | CTA (1–5) | Overall (1–5) |
|---|---:|---:|---:|---:|---:|
| `sdr_001` (Somchai) | 5.00 | 5.00 | 5.00 | 5.00 | **5.00** |
| `sdr_002` (Kevin) | 5.00 | 4.33 | 5.00 | 5.00 | **4.83** |

## 3. Latency, Token Usage, Cost & MCP Telemetry

- **End-to-End Mean Latency:** `54302.4 ms` (P95: `59734.4 ms`)
- **Avg Tokens / Briefing:** `140152` (prompt: `132971`, output: `7181`)
- **Estimated Cost / Briefing:** `$0.057843` (~`$57.84` per 1,000 briefings)
- **Avg MCP Tool Calls / Run:** `9.0`

| Agent | Mean Latency (ms) | P95 Latency (ms) | Avg Tokens | Est. Cost (USD) | Avg MCP Calls |
|---|---:|---:|---:|---:|---:|
| `crm_agent` | 18479.5 | 21218.0 | 4615 | $0.002451 | 1.0 |
| `research_agent` | 14030.7 | 20029.9 | 12748 | $0.006022 | 3.0 |
| `writer_agent` | 3354.9 | 3643.5 | 11940 | $0.005182 | 0.0 |
| `scheduler_agent` | 14535.0 | 16590.4 | 110849 | $0.044188 | 5.0 |
