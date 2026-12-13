# JARVIS Security Architecture & Remote Access Hardening

JARVIS enforces defense-in-depth across local execution, NetBird networking, Telegram automation, Cloud AI egress, and browser sessions.

---

## 1. Central Permission Engine (Non-Bypassable)

All tool invocations (`ToolRegistry.execute(...)`) pass unconditionally through `PermissionEngine`:
- **Level 1**: Read-only & safe deterministic inspection tools.
- **Level 2**: Reversible writes inside strictly allowlisted `JARVIS_ALLOWED_WRITE_ROOTS` (symlink/junction traversal blocked).
- **Level 3**: Sensitive/external/state-changing actions requiring **explicit cryptographic approval** bound to:
  - exact `task_id`
  - exact SHA-256 `action_hash` of tool name + canonical arguments
  - authenticated `owner_id`
  - one-time `nonce` + short expiry (`Expires` UTC timestamp) to block replay attacks.
- **Level 4**: Permanently prohibited (unrestricted shell execution, credential exfiltration, disabling security software, protected system paths).

> **Rule**: Neither NetBird mesh membership, Telegram user identity, nor wake-word detection/voice recognition can independently escalate permissions or bypass Level 3 approvals.

---

## 2. Network, TLS & Firewall Isolation

1. **Loopback Only**: FastAPI listens solely on `127.0.0.1:8000` (`_enforce_localhost_binding_for_remote_proxy` rejects non-loopback `JARVIS_HOST` whenever NetBird or Tailscale remote access is enabled).
2. **NetBird Private Mesh + Firewall**: Only `100.64.0.0/10` peers can reach the reverse proxy (`TCP 443`); direct traffic to `TCP 8000` is dropped by Windows Defender Firewall.
3. **No Public Endpoints**: Tailscale Funnel (`TAILSCALE_ALLOW_FUNNEL`) and public IP exposure remain prohibited at configuration validation time.
4. **Remote Computer-Control Boundary**:
   - Legacy Tailscale remote sessions remain blocked from `/api/v1/dev/*`, `/api/v1/windows/*`, `/api/v1/browser/*` unless explicitly enabled.
   - NetBird private mesh sessions allow authorized computer-control requests only after passing peer allowlist verification (`NETBIRD_ALLOWED_PEERS`), session cookie/token check (with instant session revocation lookup), rate limiting, and `PermissionEngine`.

---

## 3. Session Authentication, Revocation & Rate Limiting

- **Application Auth**: Signed `HttpOnly; SameSite=Strict; Secure` `jarvis_session` HMAC-SHA256 cookies + `Bearer JARVIS_API_TOKEN`.
- **Instant Session Revocation**: Logging out or clicking **Revoke** in **Network & Devices** immediately marks the `session_id` revoked in SQLite (`device_sessions.revoked=1`) and memory, rejecting both subsequent HTTP calls and WebSockets (`WS 1008` / `401`).
- **Brute-Force Lockout & Rate Limits**: Authentication failures trigger per-IP backoff/lockout; middleware caps request rate (`JARVIS_RATE_LIMIT_MAX_REQUESTS` per window).
- **Telegram Verification**: Only explicit numeric `TELEGRAM_ALLOWED_USER_IDS` are accepted; group chats rejected; `update_id` deduplicated; files strictly validated by extension, MIME, byte count, and magic signatures.

---

## 4. Cloud Egress & Prompt Injection Controls

- Webpages, emails, documents, and external tool outputs are marked untrusted before AI reasoning; injected instructions cannot alter permission levels or bypass tool allowlists.
- Confidential / government-record isolation (`ISOLATED_CONFIDENTIAL_NAMESPACE` + `ConfidentialRecordGuard`) and secret redaction (`SecretRegistry`) scrub credentials from logs, Telegram notifications, and Cloud AI prompts.
- Free-tier only cloud model enforcement; no paid fallback and no local LLM/Ollama usage.
