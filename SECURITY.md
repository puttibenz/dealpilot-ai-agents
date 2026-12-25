# Security Policy

## Supported Versions

Security fixes are maintained on the `main` branch for the current `1.x` production-ready architecture.

| Version | Supported |
|---|---|
| `1.x` (`main`) | Yes |
| `< 1.0` (archived capstone prototype) | No |

---

## Security Architecture & Production Controls

DealPilot is engineered for **single-organization production deployments** with defense-in-depth controls across secrets, authentication, prompt/data boundaries, outbound actions, logging, and containers:

### 1. Secrets & Credential Handling
- **Centralized Secret Types:** All sensitive settings (`GOOGLE_API_KEY`, `GEMINI_API_KEY`, `TAVILY_API_KEY`, `HUBSPOT_ACCESS_TOKEN`, `DATABASE_URL`, `TOKEN_ENCRYPTION_KEY`, `SESSION_SECRET_KEY`) use Pydantic `SecretStr` in `config.py` so secrets never leak in `repr()` or tracebacks.
- **Fail-Closed Secret Manager:** When `USE_SECRET_MANAGER=true`, `security/secret_manager.py` enforces strict secret ID/version validation, a 5-second RPC timeout, and fails closed (`SecretManagerError`) without silently falling back to environment variables.
- **Encrypted OAuth Tokens & Least Privilege:** Google API OAuth scopes are split to least privilege (`https://www.googleapis.com/auth/calendar.events` and `https://www.googleapis.com/auth/gmail.send`). Refresh tokens are encrypted at rest via `cryptography` (Fernet) using `TOKEN_ENCRYPTION_KEY`. Interactive browser OAuth is disabled in containers (`ALLOW_INTERACTIVE_OAUTH=false`).
- **Repository & Build Hygiene:** `.gitignore` and `.dockerignore` block `.env`, `.env.*`, `credentials/`, `token.json`, `client_secret*.json`, `*service*account*.json`, `*.key`, `*.pem`, `*.p12`, and `*.pfx`.

### 2. Authentication, Sessions & Network Boundary
- **Authenticated Cloud Run / IAP:** Production deployments MUST use `--no-allow-unauthenticated` behind IAM or Identity-Aware Proxy (`IAP_AUDIENCE` verification).
- **Session Signing:** Web sessions are signed with `SESSION_SECRET_KEY` (`itsdangerous`); production startup (`APP_ENV=prod`) rejects insecure default session keys.
- **Path Traversal Prevention:** `security/paths.py` (`safe_resolve_path`) resolves symlinks, enforces containment within allowed directories, and validates file extensions and identifiers.

### 3. Prompt Injection, XSS & Injection Defenses
- **Untrusted Data Isolation:** All CRM lead fields and live web search results pass through `security/policies.py` (`sanitize_untrusted_text`, `sanitize_csv_cell`, `wrap_untrusted_data`) before reaching LLM prompts, neutralizing control characters, XML tag escapes, CSV spreadsheet formula prefixes (`=`, `+`, `-`, `@`), and role-override patterns.
- **Strict Output Validation:** LLM outputs are validated against canonical Pydantic v2 schemas (`models/schemas.py`).
- **XSS-Safe Rendering:** All HTML briefings and web views render through Jinja2 with `autoescape=True` and zero third-party external CDN scripts or fonts.

### 4. Outbound Action Guardrails (HITL & Kill Switch)
- **Domain Allowlisting:** `ALLOWED_BRIEFING_DOMAINS` restricts briefing email recipients; in `staging`/`prod`, unauthorized domains raise `PolicyViolationError`.
- **Header Injection Protection:** `validate_email_address` and `validate_no_crlf` block CR/LF header injection on all outbound emails.
- **Emergency Kill Switch:** Setting `EMERGENCY_KILL_SWITCH=true` halts all external email and calendar actions immediately.
- **Fail-Closed Live Modes:** Under `APP_ENV=prod`, `SEARCH_MODE=mock`, `INTEGRATION_MODE=mock`, and `ENABLE_PII_MASKING=false` are rejected at startup.

### 5. PII & Secret Redaction in Logs
- `utils/logging.py` enforces redaction on all logs (forced on in `APP_ENV=prod`), replacing email addresses (`[REDACTED_EMAIL]`), phone numbers (`[REDACTED_PHONE]`), API keys (`AIza...`, `tvly-...`, `sk-...`, `pat-...`), Bearer tokens, secret query parameters, SSNs, and payment card numbers.

### 6. Container & Supply-Chain Hardening
- `docker/Dockerfile` executes as non-root `appuser` with a `/health` probe and minimal build context via `.dockerignore`.
- Dependencies are pinned via `uv.lock` and verified in CI with `ruff` (including Bandit rules), `bandit`, and `pip-audit`.

---

## Reporting a Vulnerability

**Please do not report security vulnerabilities via public GitHub issues or pull requests.**

1. Use **GitHub Private Vulnerability Reporting** (Security tab -> *Report a vulnerability*) on this repository, or contact the repository maintainers privately.
2. Include:
   - A clear description of the vulnerability and affected component/file path.
   - Steps to reproduce or a minimal proof of concept.
   - Potential impact and any suggested remediation.
3. **Response Targets:**
   - Initial acknowledgment within **48 hours**.
   - Triage and severity assessment within **5 business days**.
   - Coordinated disclosure once a fix is verified and released.
