# Phase 8 -- Browser and Internet Automation

## Overview

Phase 8 adds isolated, policy-controlled browser and internet automation to **AURA AI** using **Playwright Chromium** inside a fresh ephemeral `BrowserContext` per session. All webpage text, titles, links, search snippets, and downloaded files are treated strictly as **untrusted external data** and can never modify AURA's frozen `PolicyConfig`, approval gates, or permissions.

## Architecture

* **`src/aura/browser/contracts.py`** -- Immutable `BrowserConfig`, `BrowserTabInfo`, `PageSnapshot`, `SearchResultItem`, `CitationRecord`, `VerificationReport`, and `DownloadReceipt` models.
* **`src/aura/browser/url_security.py`** -- Strict HTTPS-by-default URL validation, domain allowlist/blocklist matching, SSRF blocking (`localhost`, `127.0.0.0/8`, `::1`, RFC 1918 private networks, `169.254.169.254` metadata, `file://`, `javascript:`, `data:`), and sensitive credential/payment selector detection (`password`, `otp`, `cvv`, `api_key`, etc.).
* **`src/aura/browser/untrusted.py`** -- Control/bidi character stripping, stdlib HTML visible-text extraction, prompt-injection signal detection, and `<UNTRUSTED_WEB_DATA ...>` fencing.
* **`src/aura/browser/backend.py`** -- `BrowserBackend` async protocol and lazy `PlaywrightBrowserBackend` with route-level redirect interception (`context.route("**/*", ...)`), ephemeral context isolation, and bounded downloads.
* **`src/aura/browser/session_manager.py`** -- `BrowserSessionManager` lifecycle component registered in `Application` (`LifecycleManager`), ensuring lazy startup and guaranteed browser/tab teardown on shutdown.
* **`src/aura/browser/research.py`** -- Grounded extractive page summarization, verifiable `CitationRecord` collection (URL, domain, timestamp, SHA-256 digest, excerpt), and deterministic `verify_research_result()` checks.
* **`src/aura/tools/browser_automation.py`** -- 12 strictly typed `ToolCategory.WEB` tools registered in `Application` (bringing total built-in tools to **42**).

## Registered Browser Tools (12)

| Tool | Risk Tier | Default Policy Posture |
| :--- | :--- | :--- |
| `browser_list_tabs` | `read_only` | Auto-allowed (never launches Chromium eagerly) |
| `browser_extract_text` | `read_only` | Auto-allowed on already-open isolated tab; fenced output |
| `browser_summarize_page` | `read_only` | Auto-allowed on already-open tab; returns summary + citation |
| `browser_switch_tab` | `local_write` | Requires approval |
| `browser_close_tab` | `local_write` | Requires approval |
| `browser_open_tab` | `external_network` | Default-deny unless URL domain is in `AURA_BROWSER_ALLOWED_DOMAINS`; requires approval |
| `browser_navigate` | `external_network` | Default-deny unless domain allowlisted; requires approval |
| `browser_search` | `external_network` | Default-deny unless domains allowlisted; filters disallowed result URLs |
| `browser_research` | `external_network` | Default-deny unless domains allowlisted; collects citations + verification report |
| `browser_fill_form` | `external_network` | Default-deny unless `AURA_BROWSER_ALLOW_FORM_SUBMISSION=true`; blocks passwords/OTP/cards; requires approval |
| `browser_download_file` | `external_network` | Default-deny unless `AURA_BROWSER_ALLOW_FILE_TRANSFER=true` + path inside `AURA_AGENT_APPROVED_DIRECTORIES`; requires approval |
| `browser_upload_file` | `external_network` | Default-deny unless `AURA_BROWSER_ALLOW_FILE_TRANSFER=true` + path inside `AURA_AGENT_APPROVED_DIRECTORIES`; requires approval |

## Configuration (`AURA_BROWSER_*`)

```powershell
$env:AURA_BROWSER_ALLOWED_DOMAINS = "docs.python.org;peps.python.org;html.duckduckgo.com"
$env:AURA_BROWSER_BLOCKED_DOMAINS = ""
$env:AURA_BROWSER_HEADLESS = "true"
$env:AURA_BROWSER_MAX_TABS = "8"
$env:AURA_BROWSER_ALLOW_FORM_SUBMISSION = "false"
$env:AURA_BROWSER_ALLOW_FILE_TRANSFER = "false"
```

## Optional Playwright Runtime Setup (Live Chromium)

All automated tests run offline with deterministic fake backends. To enable live isolated Chromium browsing in your `.venv`:

```powershell
uv add playwright
uv run playwright install chromium
```
