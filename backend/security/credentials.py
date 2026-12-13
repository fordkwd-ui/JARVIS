"""Windows Credential Manager integration and runtime secret redaction."""

from __future__ import annotations

import platform
from typing import Protocol

import structlog

logger = structlog.get_logger(__name__)

CREDENTIAL_TARGET_PREFIX = "JARVIS/"

KNOWN_CREDENTIAL_KEYS: dict[str, str] = {
    "gemini": "gemini_api_key",
    "groq": "groq_api_key",
    "openrouter": "openrouter_api_key",
    "mistral": "mistral_api_key",
    "custom": "custom_ai_api_key",
    "hermes": "hermes_api_key",
    "telegram": "telegram_bot_token",
    "api_token": "jarvis_api_token",
}


class CredentialStore(Protocol):
    """Abstract OS-protected credential store."""

    @property
    def backend_name(self) -> str: ...

    @property
    def available(self) -> bool: ...

    def get_secret(self, name: str) -> str | None: ...

    def set_secret(self, name: str, secret: str) -> None: ...

    def delete_secret(self, name: str) -> bool: ...


class WindowsCredentialStore:
    """Stores API keys securely in Windows Credential Manager (CRED_TYPE_GENERIC)."""

    def __init__(self, target_prefix: str = CREDENTIAL_TARGET_PREFIX) -> None:
        self._prefix = target_prefix
        self._is_windows = platform.system().lower() == "windows"
        self._win32cred = self._load_win32cred() if self._is_windows else None

    @staticmethod
    def _load_win32cred():  # type: ignore[no-untyped-def]
        try:
            import win32cred  # type: ignore[import-untyped]

            return win32cred
        except ImportError:
            return None

    @property
    def backend_name(self) -> str:
        return "windows_credential_manager"

    @property
    def available(self) -> bool:
        return self._is_windows and self._win32cred is not None

    def _target(self, name: str) -> str:
        return f"{self._prefix}{name}"

    def get_secret(self, name: str) -> str | None:
        if not self.available:
            return None
        try:
            cred = self._win32cred.CredRead(self._target(name), self._win32cred.CRED_TYPE_GENERIC)
            blob = cred.get("CredentialBlob")
            if isinstance(blob, bytes):
                return blob.decode("utf-16-le", errors="replace").rstrip("\x00")
            if isinstance(blob, str):
                return blob
            return None
        except Exception:
            return None

    def set_secret(self, name: str, secret: str) -> None:
        if not self.available:
            raise RuntimeError("Windows Credential Manager is not available on this host.")
        cleaned = secret.strip()
        if not cleaned:
            raise ValueError("Secret value cannot be empty.")
        credential = {
            "Type": self._win32cred.CRED_TYPE_GENERIC,
            "TargetName": self._target(name),
            "UserName": "JARVIS",
            "CredentialBlob": cleaned,
            "Comment": "JARVIS protected credential",
            "Persist": self._win32cred.CRED_PERSIST_LOCAL_MACHINE,
        }
        self._win32cred.CredWrite(credential, 0)
        logger.info("credentials.stored", key_name=name, backend=self.backend_name)

    def delete_secret(self, name: str) -> bool:
        if not self.available:
            return False
        try:
            self._win32cred.CredDelete(self._target(name), self._win32cred.CRED_TYPE_GENERIC, 0)
            logger.info("credentials.deleted", key_name=name, backend=self.backend_name)
            return True
        except Exception:
            return False


class InMemoryCredentialStore:
    """Ephemeral credential store used for deterministic unit tests."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._data: dict[str, str] = dict(initial or {})

    @property
    def backend_name(self) -> str:
        return "in_memory_test"

    @property
    def available(self) -> bool:
        return True

    def get_secret(self, name: str) -> str | None:
        return self._data.get(name)

    def set_secret(self, name: str, secret: str) -> None:
        cleaned = secret.strip()
        if not cleaned:
            raise ValueError("Secret value cannot be empty.")
        self._data[name] = cleaned

    def delete_secret(self, name: str) -> bool:
        return self._data.pop(name, None) is not None


class SecretRegistry:
    """Resolves credentials from OS store -> env fallback and redacts active secrets."""

    def __init__(self, store: CredentialStore) -> None:
        self._store = store
        self._known_secrets: set[str] = set()

    @property
    def store(self) -> CredentialStore:
        return self._store

    def register_secret(self, value: str) -> None:
        cleaned = value.strip()
        if len(cleaned) >= 8:
            self._known_secrets.add(cleaned)

    def resolve(self, key_name: str, env_fallback: str = "") -> tuple[str, str]:
        """Return (secret_value, source) without ever logging the secret."""
        stored = self._store.get_secret(key_name)
        if stored and stored.strip():
            val = stored.strip()
            self.register_secret(val)
            return val, self._store.backend_name
        env_val = env_fallback.strip()
        if env_val:
            self.register_secret(env_val)
            return env_val, "environment"
        return "", "unconfigured"

    def redact(self, text: str) -> str:
        """Mask any known secret values before persisting or displaying text."""
        result = text
        for secret in sorted(self._known_secrets, key=len, reverse=True):
            if secret in result:
                result = result.replace(secret, "[REDACTED_SECRET]")
        return result
