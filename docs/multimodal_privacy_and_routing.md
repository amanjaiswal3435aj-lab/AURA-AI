# Phase 14 Multimodal Intelligence -- Privacy Controls & Provider Routing

AURA AI extends reasoning to images, authorized screenshots, PDF page visuals, application UI inspection, and voice-plus-image workflows while enforcing strict privacy, scope confinement, and approval gates.

## Input Scope & Privacy Rules

1. **Approved File Confinement**: Local image files and PDF files are loaded exclusively through `resolve_approved_path` inside configured `agent_approved_directories`. Files outside approved directories are rejected and audited.
2. **Explicit Screenshot Authorization**: Screen and application-window captures require `authorized=True` when `multimodal_require_screenshot_authorization` is enabled (the default).
3. **Automatic Sensitive-Context Restriction**: Captures whose window title or source label references sensitive contexts (e.g., password managers, credentials, banking, incognito windows, `.env` files) are automatically classified as `restricted` and can **never** be routed to a cloud vision provider.
4. **Local-First Provider Routing**:
   - Local providers (`OllamaVisionProvider` strictly limited to HTTP loopback, plus offline `LocalHeuristicVisionProvider` fallback) are preferred by default.
   - Cloud vision (`OpenAICompatibleVisionProvider`, strict HTTPS without embedded credentials or redirects) is disabled by default (`multimodal_allow_cloud_vision=False`).
   - Screenshots and app windows require an additional explicit opt-in (`multimodal_allow_cloud_for_screenshots=True`) and are still blocked when classified `restricted`.
5. **Approval-Gated Remediation**: When visual analysis detects an error (e.g., *"Explain the error shown on my screen."*), AURA explains the error and records candidate `ProposedFixAction` objects with `requires_approval=True` and `executed=False`. No fix executes until explicitly approved.
6. **Redacted Audit Trail**: Every visual request, scope denial, routing decision, and approved fix execution is logged with SHA-256 digests and provenance metadata -- never raw image bytes or API keys.
