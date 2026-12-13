"""Typed application configuration with strict cloud-only and zero-budget defaults."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SUPPORTED_CLOUD_PROVIDERS = frozenset({"gemini", "groq", "openrouter", "mistral", "custom"})
FORBIDDEN_LOCAL_PROVIDERS = frozenset(
    {"ollama", "llamacpp", "llama.cpp", "vllm", "lmstudio", "local", "koboldcpp", "textgen"}
)


class Settings(BaseSettings):
    """Runtime settings for JARVIS loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Core application
    jarvis_app_name: str = "JARVIS"
    jarvis_environment: Literal["development", "production", "test"] = "development"
    jarvis_runtime_role: Literal["unified", "background_service", "interactive_agent"] = "unified"
    jarvis_enforce_single_instance: bool = False
    jarvis_host: str = "127.0.0.1"
    jarvis_port: int = Field(default=8000, ge=1, le=65535)
    jarvis_log_level: str = "INFO"
    jarvis_log_json: bool = False
    jarvis_log_dir: Path = Path("logs")
    jarvis_log_max_bytes: int = Field(
        default=10 * 1024 * 1024, ge=1024 * 1024, le=100 * 1024 * 1024
    )
    jarvis_log_backup_count: int = Field(default=5, ge=1, le=30)
    jarvis_data_dir: Path = Path("data")
    jarvis_db_path: Path = Path("data/jarvis.db")
    jarvis_backup_dir: Path = Path("data/backups")
    jarvis_backup_retain_count: int = Field(default=10, ge=1, le=100)
    jarvis_memory_retention_days: int = Field(default=90, ge=1, le=3650)
    jarvis_turn_retention_days: int = Field(default=30, ge=1, le=3650)
    jarvis_audit_retention_days: int = Field(default=90, ge=1, le=3650)
    jarvis_memory_context_max_tokens: int = Field(default=600, ge=100, le=8000)
    jarvis_max_concurrent_tasks: int = Field(default=1, ge=1, le=4)
    jarvis_browser_idle_ttl_seconds: float = Field(default=300.0, ge=30.0, le=3600.0)
    jarvis_browser_max_sessions: int = Field(default=3, ge=1, le=10)
    jarvis_maintenance_interval_seconds: float = Field(default=60.0, ge=10.0, le=3600.0)
    jarvis_db_backup_interval_seconds: float = Field(default=21600.0, ge=300.0, le=604800.0)
    jarvis_memory_soft_limit_mb: int = Field(default=1536, ge=256, le=8192)
    jarvis_frontend_dist_dir: Path = Path("frontend/dist")
    jarvis_allowed_cors_origins: str = "http://127.0.0.1:5173,http://localhost:5173"
    jarvis_api_token: str = ""

    # Cloud AI policy (strict zero-budget / cloud-only defaults)
    jarvis_allow_paid_models: bool = False
    jarvis_provider_priority: str = "gemini,groq,openrouter"
    jarvis_request_timeout_seconds: float = Field(default=45.0, ge=1.0, le=300.0)
    jarvis_ai_max_retries: int = Field(default=2, ge=0, le=5)
    jarvis_ai_retry_base_seconds: float = Field(default=0.5, ge=0.01, le=10.0)
    jarvis_ai_retry_max_seconds: float = Field(default=4.0, ge=0.05, le=30.0)

    # Google Gemini
    gemini_api_key: str = ""
    gemini_default_model: str = "gemini-2.5-flash"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_approved_free_models: str = (
        "gemini-2.5-flash,gemini-2.5-flash-lite,gemini-2.0-flash,"
        "gemini-2.0-flash-lite,gemini-1.5-flash,gemini-1.5-flash-8b,"
        "gemma-3-27b-it,gemma-3-12b-it"
    )

    # Groq
    groq_api_key: str = ""
    groq_default_model: str = "llama-3.3-70b-versatile"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_approved_free_models: str = (
        "llama-3.3-70b-versatile,llama-3.1-8b-instant,gemma2-9b-it,"
        "mixtral-8x7b-32768,qwen/qwen3-32b,deepseek-r1-distill-llama-70b,"
        "meta-llama/llama-4-scout-17b-16e-instruct"
    )

    # OpenRouter
    openrouter_api_key: str = ""
    openrouter_default_model: str = "meta-llama/llama-3.3-70b-instruct:free"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # Mistral API
    mistral_api_key: str = ""
    mistral_default_model: str = "mistral-small-latest"
    mistral_base_url: str = "https://api.mistral.ai/v1"
    mistral_approved_free_models: str = (
        "mistral-small-latest,open-mistral-nemo,ministral-8b-latest,"
        "codestral-latest,pixtral-12b-2409"
    )

    # Optional OpenAI-compatible custom cloud endpoint
    custom_ai_enabled: bool = False
    custom_ai_api_key: str = ""
    custom_ai_base_url: str = ""
    custom_ai_default_model: str = ""
    custom_ai_approved_free_models: str = ""
    custom_ai_supports_tools: bool = True
    custom_ai_supports_structured_output: bool = True

    # Hermes integration
    hermes_integration_mode: Literal["auto", "api_server", "cli", "disabled"] = "auto"
    hermes_api_base_url: str = "http://127.0.0.1:8642"
    hermes_api_key: str = ""
    hermes_cli_path: str = ""
    hermes_home: str = ""
    hermes_request_timeout_seconds: float = Field(default=60.0, ge=1.0, le=600.0)

    # Security, permissions & automation
    jarvis_use_windows_credential_manager: bool = True
    jarvis_block_sensitive_cloud_egress: bool = True
    jarvis_allow_privileged_execution: bool = False
    jarvis_block_private_network_browser: bool = False
    jarvis_api_rate_limit_max_requests: int = Field(default=120, ge=5, le=10000)
    jarvis_api_rate_limit_window_seconds: float = Field(default=60.0, ge=1.0, le=3600.0)
    jarvis_workspace_root: Path = Path(r"c:\JARVIS")
    jarvis_allowed_read_roots: str = r"c:\JARVIS"
    jarvis_allowed_write_roots: str = r"c:\JARVIS"
    jarvis_allowed_apps: str = (
        "notepad.exe,calc.exe,mspaint.exe,explorer.exe,code.exe,wt.exe,chrome.exe,brave.exe"
    )
    jarvis_allowed_services: str = (
        "AudioSrv,Audiosrv,W32Time,Schedule,Dnscache,Spooler,Winmgmt,postgresql-x64-17"
    )
    jarvis_approval_ttl_seconds: int = Field(default=900, ge=30, le=86400)
    jarvis_enable_windows_automation: bool = True
    jarvis_enable_browser_automation: bool = False
    jarvis_browser_profile_dir: Path = Path("data/browser_profile")
    jarvis_browser_downloads_dir: Path = Path("data/browser_downloads")
    jarvis_browser_headless: bool = True
    jarvis_browser_timeout_ms: int = Field(default=30000, ge=2000, le=120000)
    jarvis_browser_max_download_bytes: int = Field(
        default=25 * 1024 * 1024, ge=1024, le=200 * 1024 * 1024
    )
    jarvis_browser_allowed_download_extensions: str = (
        ".pdf,.txt,.csv,.json,.md,.png,.jpg,.jpeg,.webp,.docx,.xlsx,.zip"
    )
    jarvis_browser_search_url: str = "https://html.duckduckgo.com/html/"

    # Voice processing (local wake-word/VAD/STT/TTS; no local LLMs; no ambient cloud audio)
    jarvis_voice_enabled: bool = True
    jarvis_voice_auto_listen: bool = False
    jarvis_voice_tts_backend: Literal["windows_sapi", "piper"] = "windows_sapi"
    jarvis_voice_piper_path: str = ""
    jarvis_voice_piper_model_path: str = ""
    jarvis_voice_stt_backend: Literal["faster_whisper", "auto"] = "faster_whisper"
    jarvis_voice_whisper_model: str = "base"
    jarvis_voice_whisper_compute_type: str = "int8"
    jarvis_voice_language: Literal["auto", "en", "hi", "hinglish"] = "auto"
    jarvis_voice_wake_phrase: str = "hey_jarvis"
    jarvis_voice_wake_threshold: float = Field(default=0.5, ge=0.05, le=0.99)
    jarvis_voice_vad_threshold: float = Field(default=0.45, ge=0.05, le=0.95)
    jarvis_voice_mic_gain: float = Field(default=1.0, ge=0.1, le=5.0)
    jarvis_voice_silence_ms: int = Field(default=1100, ge=300, le=5000)
    jarvis_voice_max_utterance_seconds: float = Field(default=18.0, ge=3.0, le=60.0)
    jarvis_voice_followup_seconds: float = Field(default=8.0, ge=0.0, le=30.0)
    jarvis_voice_barge_in_enabled: bool = True
    jarvis_voice_barge_in_multiplier: float = Field(default=3.0, ge=1.2, le=10.0)
    jarvis_voice_post_speak_cooldown_ms: int = Field(default=350, ge=0, le=2000)
    jarvis_voice_input_device: str = ""
    jarvis_voice_output_device: str = ""
    jarvis_voice_audio_queue_max_frames: int = Field(default=250, ge=32, le=2000)
    jarvis_voice_retain_audio: bool = False
    jarvis_voice_cloud_stt_enabled: bool = False
    jarvis_voice_ack_phrases: str = "Yes, listening.,Go ahead.,I'm listening."

    # Scheduler (APScheduler + SQLite, defaults to Asia/Kolkata)
    jarvis_scheduler_enabled: bool = True
    jarvis_scheduler_poll_seconds: float = Field(default=5.0, ge=0.5, le=300.0)
    jarvis_timezone: str = "Asia/Kolkata"
    jarvis_scheduler_max_concurrent_ai: int = Field(default=2, ge=1, le=8)
    jarvis_scheduler_default_timeout_seconds: float = Field(default=60.0, ge=5.0, le=600.0)
    jarvis_scheduler_default_max_retries: int = Field(default=1, ge=0, le=5)
    jarvis_scheduler_default_notification_policy: Literal[
        "on_change", "always", "on_failure", "silent"
    ] = "on_change"

    # Remote communication (Telegram)
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_allowed_user_ids: str = ""
    telegram_allow_groups: bool = False
    telegram_owner_chat_id: int | None = None
    telegram_notify_on_task_progress: bool = True
    telegram_notify_on_task_completion: bool = True
    telegram_notify_on_approvals: bool = True
    telegram_poll_interval_seconds: float = Field(default=3.0, ge=0.5, le=60.0)
    telegram_poll_timeout_seconds: int = Field(default=20, ge=5, le=50)
    telegram_drop_pending_updates: bool = False
    telegram_reconnect_base_seconds: float = Field(default=2.0, ge=0.2, le=60.0)
    telegram_reconnect_max_seconds: float = Field(default=60.0, ge=1.0, le=600.0)
    telegram_rate_limit_max_requests: int = Field(default=20, ge=1, le=200)
    telegram_rate_limit_window_seconds: float = Field(default=60.0, ge=1.0, le=3600.0)
    telegram_outbound_min_interval_seconds: float = Field(default=0.25, ge=0.0, le=10.0)
    telegram_notification_queue_max_size: int = Field(default=500, ge=10, le=5000)
    telegram_notification_max_retries: int = Field(default=5, ge=0, le=20)
    telegram_max_download_bytes: int = Field(default=20 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    telegram_max_upload_bytes: int = Field(default=45 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    telegram_allowed_download_extensions: str = (
        ".ogg,.oga,.mp3,.wav,.m4a,.txt,.md,.csv,.json,.pdf,.docx,.xlsx,.pptx,.png,.jpg,.jpeg,.webp"
    )
    telegram_allowed_upload_extensions: str = (
        ".txt,.md,.csv,.json,.pdf,.docx,.xlsx,.pptx,.png,.jpg,.jpeg,.webp,.log"
    )
    telegram_uploads_dir: Path = Path("data/telegram_uploads")

    # Remote dashboard access (NetBird primary, Tailscale legacy fallback — private mesh only)
    netbird_enabled: bool = False
    netbird_management_url: str = "https://api.netbird.io:443"
    netbird_setup_key: str = ""
    netbird_reverse_proxy_port: int = Field(default=443, ge=1, le=65535)
    netbird_https_enabled: bool = True
    netbird_require_app_auth: bool = True
    netbird_allow_computer_control: bool = True
    netbird_allowed_peers: str = ""
    netbird_auto_reconnect: bool = True
    netbird_reconnect_interval_seconds: float = Field(default=30.0, ge=5.0, le=600.0)
    tailscale_enabled: bool = False
    tailscale_serve_port: int = Field(default=443, ge=1, le=65535)
    tailscale_allow_funnel: bool = False
    tailscale_require_app_auth: bool = True
    tailscale_allow_computer_control: bool = False
    tailscale_allowed_users: str = ""
    jarvis_session_ttl_seconds: int = Field(default=43200, ge=300, le=604800)
    jarvis_auth_max_failed_attempts: int = Field(default=5, ge=1, le=50)
    jarvis_auth_lockout_seconds: int = Field(default=300, ge=10, le=3600)

    # Proactive notifications
    jarvis_notifications_enabled: bool = True
    jarvis_notify_cpu_threshold_percent: float = Field(default=90.0, ge=20.0, le=100.0)
    jarvis_notify_ram_threshold_percent: float = Field(default=88.0, ge=20.0, le=100.0)
    jarvis_notify_disk_threshold_percent: float = Field(default=92.0, ge=20.0, le=100.0)
    jarvis_notify_quiet_start_hour: int | None = Field(default=None, ge=0, le=23)
    jarvis_notify_quiet_end_hour: int | None = Field(default=None, ge=0, le=23)
    jarvis_notify_dedup_window_seconds: int = Field(default=300, ge=10, le=86400)

    # Office, Document Generation & Optional Google Workspace (minimal OAuth scopes)
    jarvis_office_dir: Path | None = None
    google_oauth_client_secrets_file: str = ""
    google_gmail_enabled: bool = False
    google_calendar_enabled: bool = False
    google_drive_enabled: bool = False
    google_minimal_scopes_only: bool = True

    @field_validator("jarvis_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = value.strip() or "Asia/Kolkata"
        try:
            ZoneInfo(cleaned)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: '{cleaned}'") from exc
        return cleaned

    @field_validator("jarvis_provider_priority")
    @classmethod
    def _reject_local_llm_providers(cls, value: str) -> str:
        providers = [p.strip().lower() for p in value.split(",") if p.strip()]
        bad = FORBIDDEN_LOCAL_PROVIDERS.intersection(providers)
        if bad:
            raise ValueError(
                f"Local LLM providers are prohibited by policy: {', '.join(sorted(bad))}"
            )
        unknown = set(providers) - SUPPORTED_CLOUD_PROVIDERS
        if unknown:
            raise ValueError(f"Unsupported cloud providers: {', '.join(sorted(unknown))}")
        if not providers:
            raise ValueError("At least one cloud provider must be configured in priority list.")
        return ",".join(providers)

    @field_validator("gemini_base_url", "groq_base_url", "openrouter_base_url", "mistral_base_url")
    @classmethod
    def _reject_local_llm_urls(cls, value: str) -> str:
        lower = value.strip().lower()
        if not lower.startswith("https://"):
            raise ValueError("Cloud AI provider base URLs must use HTTPS (no local LLM servers).")
        if "11434" in lower or "ollama" in lower or "localhost" in lower or "127.0.0.1" in lower:
            raise ValueError("Local LLM and Ollama endpoints are prohibited.")
        return value.rstrip("/")

    @field_validator("custom_ai_base_url")
    @classmethod
    def _validate_custom_cloud_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        lower = cleaned.lower()
        if not lower.startswith("https://"):
            raise ValueError("Custom cloud AI base URL must use HTTPS.")
        for forbidden in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "11434", "ollama"):
            if forbidden in lower:
                raise ValueError(
                    f"Local LLM / Ollama endpoint prohibited in custom URL: {forbidden}"
                )
        return cleaned.rstrip("/")

    @property
    def office_output_dir(self) -> Path:
        if self.jarvis_office_dir is not None:
            return self.jarvis_office_dir.resolve()
        return (self.jarvis_workspace_root / "data" / "office").resolve()

    @property
    def provider_priority(self) -> list[str]:
        return [p.strip().lower() for p in self.jarvis_provider_priority.split(",") if p.strip()]

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.jarvis_allowed_cors_origins.split(",") if o.strip()]

    @property
    def allowed_read_roots(self) -> list[Path]:
        roots = [
            Path(p.strip()).resolve()
            for p in self.jarvis_allowed_read_roots.split(",")
            if p.strip()
        ]
        ws = self.jarvis_workspace_root.resolve()
        if ws not in roots:
            roots.append(ws)
        return roots

    @property
    def allowed_write_roots(self) -> list[Path]:
        roots = [
            Path(p.strip()).resolve()
            for p in self.jarvis_allowed_write_roots.split(",")
            if p.strip()
        ]
        ws = self.jarvis_workspace_root.resolve()
        if ws not in roots:
            roots.append(ws)
        return roots

    @property
    def allowed_apps(self) -> frozenset[str]:
        return self.parse_csv_set(self.jarvis_allowed_apps)

    @property
    def allowed_services(self) -> frozenset[str]:
        return self.parse_csv_set(self.jarvis_allowed_services)

    @property
    def telegram_allowed_ids(self) -> set[int]:
        ids: set[int] = set()
        for raw in self.telegram_allowed_user_ids.split(","):
            item = raw.strip()
            if item:
                ids.add(int(item))
        return ids

    @property
    def telegram_download_extensions(self) -> frozenset[str]:
        return self.parse_csv_set(self.telegram_allowed_download_extensions)

    @property
    def telegram_upload_extensions(self) -> frozenset[str]:
        return self.parse_csv_set(self.telegram_allowed_upload_extensions)

    @property
    def tailscale_allowed_user_logins(self) -> frozenset[str]:
        return self.parse_csv_set(self.tailscale_allowed_users)

    @property
    def netbird_allowed_peer_names(self) -> frozenset[str]:
        return self.parse_csv_set(self.netbird_allowed_peers)

    @field_validator("tailscale_allow_funnel")
    @classmethod
    def _reject_tailscale_funnel(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "Tailscale Funnel is prohibited by security policy; "
                "use private Tailscale Serve only."
            )
        return value

    @field_validator("jarvis_allowed_cors_origins")
    @classmethod
    def _reject_wildcard_cors(cls, value: str) -> str:
        origins = [o.strip() for o in value.split(",") if o.strip()]
        if "*" in origins:
            raise ValueError(
                "Wildcard CORS origin '*' is prohibited when credentials are enabled."
            )
        return value

    @model_validator(mode="after")
    def _enforce_localhost_binding_for_remote_proxy(self) -> Settings:
        if self.netbird_enabled or self.tailscale_enabled:
            host = self.jarvis_host.strip().lower()
            if host not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError(
                    "JARVIS_HOST must remain bound to localhost (127.0.0.1 / ::1) when "
                    "NetBird or Tailscale remote access is enabled."
                )
        return self

    @staticmethod
    def parse_csv_set(raw: str) -> frozenset[str]:
        return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())

    @field_validator("jarvis_browser_profile_dir")
    @classmethod
    def _reject_main_user_browser_profiles(cls, value: Path) -> Path:
        lower = str(value).lower()
        forbidden_profiles = (
            "google\\chrome\\user data",
            "microsoft\\edge\\user data",
            "brave-browser\\user data",
            "mozilla\\firefox\\profiles",
        )
        if any(frag in lower for frag in forbidden_profiles):
            raise ValueError(
                "JARVIS must use a dedicated browser profile directory, "
                "not the owner's main browser profile."
            )
        return value

    def ensure_directories(self) -> None:
        self.jarvis_data_dir.mkdir(parents=True, exist_ok=True)
        self.jarvis_log_dir.mkdir(parents=True, exist_ok=True)
        self.jarvis_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.jarvis_backup_dir.mkdir(parents=True, exist_ok=True)
        self.jarvis_browser_profile_dir.mkdir(parents=True, exist_ok=True)
        self.jarvis_browser_downloads_dir.mkdir(parents=True, exist_ok=True)
        self.telegram_uploads_dir.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    """Return a freshly loaded Settings instance (used by CLI and PowerShell scripts)."""
    return Settings()
