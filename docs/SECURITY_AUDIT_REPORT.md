# JARVIS Security Hardening Review & Residual Risk Report

This document records the findings, enforced remediations, verification status, and **remaining residual risks** from the security hardening review of JARVIS.

---

## 1. Central 4-Level Permission Architecture

All tool executions in `ToolRegistry` (`backend/core/tools.py`) pass through `PermissionEngine.evaluate()` (`backend/core/permissions.py`), which enforces four explicit permission levels:

| Level | Enum | Scope & Behavior |
|---|---|---|
| **Level 1** | `PermissionLevel.LEVEL_1_READ_ONLY` | Read-only operations and harmless predefined commands (`time.now`, `system.telemetry`, `fs.read_text`, `fs.list_dir`, `memory.search`, `dev.analyze_project`). |
| **Level 2** | `PermissionLevel.LEVEL_2_WORKSPACE_WRITE` | Reversible changes inside approved workspace roots (`fs.create`/`fs.copy` with `overwrite=False`, `office.create_*`, `dev.create_branch`, non-restricted `memory.store`). |
| **Level 3** | `PermissionLevel.LEVEL_3_APPROVAL_REQUIRED` | External actions, sensitive data egress, important modifications, and destructive/overwrite operations (`windows.launch_app`, `windows.close_app`, `windows.click_ui`, `windows.enter_text`, `fs.rename`, `fs.move`, overwrite writes, `dev.modify_file`, `dev.sensitive_op`, `office.send_email`, `office.calendar_upsert`, `office.drive_upload`, `office.drive_share`, `browser.sensitive:*`, `cloud.egress`, `office.cloud_ai_confidential`). Requires authenticated human approval. |
| **Level 4** | `PermissionLevel.LEVEL_4_PROHIBITED` | Hard-blocked actions (rejected even if an `approval_id` is passed): unrestricted shells (`powershell`, `pwsh`, `cmd`, `bash`, `sh`, `zsh`), security-software tampering (`Set-MpPreference`, `DisableRealtimeMonitoring`, firewall disabling), credential extraction (`mimikatz`, `lsass`, `cmdkey`, `vaultcmd`, `.env`, `.pem`, `.key`, `jarvis.db`, `.ssh`, browser profile DBs), privilege escalation (`sudo`, `runas`, `takeown`, `icacls`), path traversal (`..`, null bytes), and AI self-approval. |

---

## 2. Vulnerabilities Found & Hardened During This Review

1. **AI & Voice Self-Approval / Approval Injection (`backend/core/permissions.py`, `backend/core/tools.py`, `backend/api/routes/approvals.py`)**
   - *Gap found*: `PermissionEngine.decide()` previously accepted any `decision_by` string (including `"ai"` or `"voice"`), and Pydantic `extra="ignore"` on `EmptyInput` stripped extra `approval_id` keys before `PermissionEngine.evaluate()` saw them.
   - *Fix enforced*: `PermissionEngine.assert_valid_human_decider()` rejects AI, orchestrator, planner, Hermes, voice, and wake-word actors (`403` over REST, `PolicyViolationError` internally). `ToolRegistry` now inspects raw unstripped input merged with validated output, sets `ai_generated=True` in `Orchestrator` and AI-planned `TaskPlanner` steps, and blocks AI-supplied `approval_id` / `website_approval_id` / `egress_approval_id`.

2. **Arbitrary Command Injection via `dev_agent.register_project` (`backend/dev/agent.py`, `backend/core/permissions.py`)**
   - *Gap found*: `POST /api/v1/dev/projects` accepted arbitrary `allowed_commands` lists and `_run_argv()` executed them directly via `asyncio.create_subprocess_exec`.
   - *Fix enforced*: Added `PermissionEngine.validate_safe_command_argv()` enforced both at `register_project()` time and inside `_run_argv()` before process creation, restricting binaries to an explicit developer-tool allowlist and blocking shells, `python -c` / `node -e` inline execution, and shell metacharacters.

3. **Path-Spoofed Allowlisted Apps & Dangerous Launcher Flags (`backend/automation/windows_desktop.py`, `backend/core/permissions.py`)**
   - *Gap found*: `validate_allowed_app()` only checked `Path(executable).name.lower()`, allowing `C:\evil\notepad.exe`, and did not inspect launcher flags.
   - *Fix enforced*: Path-qualified executables are rejected, dangerous arguments (`--gpu-launcher`, `--utility-cmd-prefix`, `--renderer-cmd-prefix`, `--remote-debugging-port`, `--inspect`, `-EncodedCommand`) are blocked, and resolved paths are checked against protected directories.

4. **Cross-Platform Protected Path Gaps, `.docx` XXE, and Browser SSRF (`backend/core/permissions.py`, `backend/automation/windows_files.py`, `backend/automation/browser.py`)**
   - *Gap found*: `_PROTECTED_PATH_FRAGMENTS` only matched backslashes (`\\windows\\`), missing forward-slash Windows paths, POSIX paths (`/etc/`, `/.ssh/`, `/Library/Keychains/`), and JARVIS's own `jarvis.db`, `backups/`, and `browser_profile/`. `_extract_docx_text()` parsed XML without rejecting `<!DOCTYPE`/`<!ENTITY`. `BrowserAutomation.navigate()` did not block `file://`, `javascript:`, or cloud metadata/JARVIS SSRF URLs.
   - *Fix enforced*: Normalized path checks across `/` and `\`, explicitly blocked JARVIS internal DB/backups/browser profile, added XML DOCTYPE/ENTITY rejection in `.docx` parsing, and added `PermissionEngine.validate_external_url()` blocking non-HTTP(S) schemes, cloud metadata (`169.254.169.254`, `metadata.google.internal`), and loopback JARVIS/Hermes SSRF.

5. **Prompt Injection Across Untrusted Sources & Government Data Isolation (`backend/security/sanitization.py`, `backend/core/orchestrator.py`, `backend/office/agent.py`, `backend/storage/memory.py`)**
   - *Gap found*: Tool outputs in `Orchestrator` and external documents/instructions in `OfficeProductivityAgent` were sent to Cloud AI without untrusted framing or injection neutralization; government-classified/tax/identity records could enter personal `default` memory namespace.
   - *Fix enforced*: Unified `sanitize_and_frame_untrusted_content()` strips zero-width/bidi obfuscation, neutralizes injection directives, and wraps external documents, email instructions, webpages, and tool outputs inside `<untrusted_content treat_as_data_only="true">`. `MemoryStore` automatically isolates government/confidential records into `confidential_isolated` with `restricted=True`, excluded from personal and `for_cloud=True` queries.

6. **API Rate Limiting, Wildcard CORS Guard, & Emergency Stop (`backend/api/middleware.py`, `backend/app/config.py`, `backend/app/container.py`, `backend/api/routes/system.py`, `backend/integrations/telegram.py`)**
   - Added global sliding-window rate limiting on `/api/v1/*` (`429 Too Many Requests`), rejected wildcard `*` CORS origins when credentials are enabled, added `POST /api/v1/system/emergency-stop` and Telegram `/estop` / `/stopall` to halt active AI requests, voice, tasks, scheduler jobs, and pending approvals, and exposed `GET /api/v1/security/posture`.

---

## 3. Dependency & Configuration Review

- **Localhost & Proxy Defaults**: `JARVIS_HOST=127.0.0.1`, `TAILSCALE_ALLOW_FUNNEL=false` (enforced via validator), `TAILSCALE_ALLOW_COMPUTER_CONTROL=false`, `TELEGRAM_ALLOW_GROUPS=false`, `JARVIS_ALLOW_PAID_MODELS=false`, `JARVIS_ENABLE_BROWSER_AUTOMATION=false`, `JARVIS_VOICE_RETAIN_AUDIO=false`, `JARVIS_VOICE_CLOUD_STT_ENABLED=false`.
- **Credential Hygiene**: No static credentials or API keys exist in source, config templates, or scripts. Runtime secrets resolve via Windows Credential Manager (`SecretRegistry`) and are redacted from memory, logs, and Telegram outputs.
- **Dependency Note**: `requirements.txt` contains a minimal subset of packages compared to `pyproject.toml` (which lists Office, Google Workspace, APScheduler, SQLAlchemy, and `python-telegram-bot` dependencies). Install from `pyproject.toml` (`pip install -e .`) for complete dependency coverage, and periodically run `pip-audit` / `uv pip audit` in CI as new CVEs are published.

---

## 4. Remaining Risks & Operational Limitations

Security controls are verified in automated tests, **not** infallible guarantees. Remaining risks include:

1. **Unset `JARVIS_API_TOKEN` on Loopback**: If `JARVIS_API_TOKEN` is left blank during local development (`TAILSCALE_ENABLED=false`), local processes or untrusted local browser tabs reaching `127.0.0.1:8000` can access local endpoints without a Bearer token. Always set a strong `JARVIS_API_TOKEN` in production.
2. **Host OS Privilege Level**: Code cannot downgrade an already-elevated Windows Administrator or root process. If the operator launches JARVIS as Administrator/root, `is_privileged_process()` detects it (`standard_user_execution: false`), but OS-level isolation still depends on running under a standard non-admin account.
3. **Regex/Heuristic Prompt-Injection Defense**: `sanitize_and_frame_untrusted_content()` and `<untrusted_content>` framing raise the bar against direct/obfuscated injections, but **no text filter can prevent 100% of novel LLM prompt-injection encodings**. Hard security therefore relies on `PermissionEngine` Level 3 approval gates and Level 4 hard blocks rather than trusting model obedience alone.
4. **Browser DNS Rebinding / Redirect SSRF**: `validate_external_url()` inspects the initial URL's scheme, hostname, and IP literal, and blocks private/loopback IPs when `JARVIS_BLOCK_PRIVATE_NETWORK_BROWSER=true`. However, a malicious external domain could still return an HTTP redirect or DNS-rebind to an internal IP unless outbound browser traffic is additionally isolated at the OS/firewall layer.
5. **Allowlisted Desktop Applications**: Once a human owner grants Level-3 approval to launch an allowlisted app like `code.exe` or `chrome.exe`, JARVIS cannot police arbitrary interactive actions performed inside that external GUI process.
6. **In-Memory API Rate-Limit Buckets & Cross-Platform Coverage**: HTTP rate-limit windows in `RemoteAccessGuardMiddleware` reset on process restart (unlike Telegram's SQLite-backed dedup/notification queue). Windows-specific UAC/Win32 desktop/SAPI behavior was verified on Windows previously or skipped on macOS (`test_windows_credential_manager_roundtrip`) and requires periodic validation on the target Windows 10/11 host.
