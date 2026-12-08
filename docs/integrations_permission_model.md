# Phase 13 External Application Integrations -- Permission Model

AURA AI connects to approved third-party services strictly through official HTTPS APIs, OAuth 2.0 least-privilege scopes, encrypted local token storage (Windows DPAPI on Windows with keyed local fallback), redacted audit logging, and immediate token revocation on disconnect.

## Core Security Guarantees

1. **Separated Operations**: Reading (`read`), drafting (`draft`), creating (`create`), and sending (`send`) are separate operations with independent OAuth scopes and approval rules.
2. **Least-Privilege Scope Enforcement**: Disallowed or wildcard scopes are rejected at connect time. Each action verifies its exact required scopes before invoking any API.
3. **Explicit Approval Gates**: Sending messages (`send`) and creating external resources (`create`) fail closed with `approval_required` unless explicitly approved by the user.
4. **Official API Allowlisting**: Every outbound request is validated against the provider's official HTTPS endpoint prefix with redirects disabled and URL credentials forbidden.
5. **Safe Disconnect & Revocation**: Calling `disconnect_and_revoke()` purges encrypted token material from the vault, clears granted scopes, marks the connection `revoked`, records an audit entry, and denies all subsequent operations.

## Provider Permission Matrix

| Provider | Official API Base | Actions | Required Least-Privilege Scopes | Explicit Approval Required |
| :--- | :--- | :--- | :--- | :--- |
| **Gmail** (`gmail`) | `https://gmail.googleapis.com/gmail/v1/` | `read`, `draft`, `send` | `gmail.readonly` / `gmail.compose` / `gmail.send` | `read`: No, `draft`: No, `send`: **Yes** |
| **Google Calendar** (`google_calendar`) | `https://www.googleapis.com/calendar/v3/` | `read`, `create` | `calendar.readonly` / `calendar.events` | `read`: No, `create`: **Yes** |
| **Google Contacts** (`google_contacts`) | `https://people.googleapis.com/v1/` | `read` | `contacts.readonly` | `read`: No |
| **Google Drive** (`google_drive`) | `https://www.googleapis.com/drive/v3/` | `read`, `create` | `drive.readonly` / `drive.file` | `read`: No, `create`: **Yes** |
| **Microsoft Outlook** (`microsoft_outlook`) | `https://graph.microsoft.com/v1.0/me/messages` | `read`, `draft`, `send` | `Mail.Read` / `Mail.ReadWrite` / `Mail.Send` | `read`: No, `draft`: No, `send`: **Yes** |
| **Microsoft Calendar** (`microsoft_calendar`) | `https://graph.microsoft.com/v1.0/me/events` | `read`, `create` | `Calendars.Read` / `Calendars.ReadWrite` | `read`: No, `create`: **Yes** |
| **GitHub** (`github`) | `https://api.github.com/` | `read`, `create` | `repo:status`, `public_repo:read` / `issues:write` | `read`: No, `create`: **Yes** |
