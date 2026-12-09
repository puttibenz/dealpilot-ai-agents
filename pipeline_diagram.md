# DealPilot Multi-Agent Pipeline Diagram

Below is the Mermaid diagram representing the sequential Google ADK (`SequentialAgent`) flow and Python FastMCP tool servers.

```mermaid
flowchart TD
    A["CRM CSV Data (data/mock_crm.csv)"] --> B["1. CRM Agent (output_key: ranked_leads)"]
    B -->|McpToolset stdio| B1["crm_server.py"]
    B -->|Top 5 Prioritized Leads| C["2. Research Agent (output_key: company_research)"]
    C -->|McpToolset stdio| C1["web_search_server.py (Tavily / ddgs)"]
    C -->|Live News & Pain Points| D["3. Writer Agent (output_key: email_drafts)"]
    D -->|Persona-Matched Email Drafts| E["4. Scheduler Agent (output_key: scheduler_result)"]
    E -->|McpToolset stdio| E1["calendar_server.py + gmail_server.py"]
    E --> F["HTML Daily Briefing Report & Calendar Cadence"]
```

### Flow Explanation

1. **CRM Agent**: Connects to `mcp_servers/crm_server.py` over `stdio`, sanitizes inputs against prompt injection, computes win-probability scores, and outputs the top N leads into `session.state["ranked_leads"]`.
2. **Research Agent**: Reads `ranked_leads`, queries `mcp_servers/web_search_server.py` (`Tavily` or live `ddgs` DuckDuckGo search with mock fallback), and outputs structured research into `session.state["company_research"]`.
3. **Writer Agent**: Applies few-shot persona learning (`sdr_001` or `sdr_002`) grounded in live research to draft personalized outreach emails into `session.state["email_drafts"]`.
4. **Scheduler Agent**: Invokes `mcp_servers/calendar_server.py` for 4-touch cadences (Day 0, 3, 7, 14) and `mcp_servers/gmail_server.py` to generate and deliver the HTML Daily Briefing report.
