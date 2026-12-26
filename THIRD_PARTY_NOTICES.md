# Third-Party Notices & Authorized External Sources

AURA AI only integrates external open-source packages, MCP servers, and official public APIs
that satisfy both:
1. **Legal Gate:** Permissive OSI licenses (`MIT`, `Apache-2.0`, `BSD-3-Clause`, `BSD-2-Clause`,
   `ISC`, `PSF-2.0`, `Unlicense`) or official APIs used under published Terms of Service.
2. **Runtime Gate:** Strict `PolicyEngine` approval boundaries, local Win32 DPAPI credential
   isolation, telemetry disabled by default, and `<untrusted_observation>` prompt fencing.

## Explicitly Blocked Sources
- **Copyleft / AGPL Traps:** `PyMuPDF` / `fitz` (including `markitdown[ocr]`), `Skyvern`,
  `Cherry Studio`, and any GPL/AGPL-only dependency.
- **Fair-Code / Source-Available Engines:** `n8n` (SUL), `Dify` (modified commercial clause).
- **Unofficial Scrapers / Reverse-Engineered APIs.**

## Approved External Intake Roadmap
| Source | Upstream | License / Auth | Target Module | Status |
| :--- | :--- | :--- | :--- | :--- |
| `ripgrep` (`rg`) | https://github.com/BurntSushi/ripgrep | MIT / Unlicense | `src/aura/tools/filesystem.py` | Next (Phase 2) |
| Microsoft `markitdown` (base only) | https://github.com/microsoft/markitdown | MIT (no `[ocr]`) | `src/aura/knowledge/` | Next (Phase 2) |
| `openWakeWord` | https://github.com/dscripka/openWakeWord | Apache-2.0 | `src/aura/voice/` | Planned (Phase 2) |
| MCP Python SDK | https://github.com/modelcontextprotocol/python-sdk | MIT | `src/aura/integrations/mcp_bridge.py` | Planned (Phase 3) |
| GitHub MCP Server | https://github.com/github/github-mcp-server | MIT (OAuth / PAT) | `McpClientRegistry` | Planned (Phase 3) |
| Playwright MCP | https://github.com/microsoft/playwright-mcp | Apache-2.0 | `McpClientRegistry` | Planned (Phase 3) |
| Upstash Context7 MCP | https://github.com/upstash/context7 | MIT (Bearer key) | `McpClientRegistry` | Planned (Phase 3) |
