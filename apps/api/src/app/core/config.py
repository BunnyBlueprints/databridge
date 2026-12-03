"""Environment-driven application configuration."""

import base64
import binascii
import ipaddress
import json
import os
import re
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_KEY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_AES_256_KEY_BYTES = 32


def _parse_origin_list(value: object, *, field_label: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            parsed = json.loads(stripped)
            if not isinstance(parsed, list):
                raise ValueError(f"{field_label} JSON must be a list of origins.")
            return [str(item).strip().rstrip("/") for item in parsed if str(item).strip()]
        return [origin.strip().rstrip("/") for origin in stripped.split(",") if origin.strip()]
    if isinstance(value, list):
        return [str(item).strip().rstrip("/") for item in value if str(item).strip()]
    raise ValueError(f"Invalid {field_label} format.")


def _validate_origin_entries(origins: list[str], *, field_label: str) -> list[str]:
    for origin in origins:
        if origin == "*":
            raise ValueError(f"Wildcard '*' in {field_label} is not allowed.")
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{field_label} entries must be valid http:// or https:// origins.")
    return origins


def parse_credential_keyring_json(raw_json: str) -> dict[str, bytes]:
    """Parse and validate Base64-encoded 32-byte keys from CREDENTIAL_ENCRYPTION_KEYS."""
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError("CREDENTIAL_ENCRYPTION_KEYS must be valid JSON.") from exc

    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("CREDENTIAL_ENCRYPTION_KEYS must be a non-empty JSON object.")

    keyring: dict[str, bytes] = {}
    for key_id, raw_key in parsed.items():
        if not isinstance(key_id, str) or not _KEY_ID_RE.match(key_id):
            raise ValueError("CREDENTIAL_ENCRYPTION_KEYS contains an invalid key ID.")
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError("CREDENTIAL_ENCRYPTION_KEYS values must be Base64 strings.")
        try:
            decoded = base64.b64decode(raw_key.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(
                "CREDENTIAL_ENCRYPTION_KEYS contains invalid Base64 key material."
            ) from exc
        if len(decoded) != _AES_256_KEY_BYTES:
            raise ValueError(
                "Each key in CREDENTIAL_ENCRYPTION_KEYS must decode to exactly 32 bytes."
            )
        keyring[key_id] = decoded

    return keyring


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables."""

    app_env: Literal["development", "staging", "production"] = "development"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    cors_allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]
    )
    api_max_request_bytes: int = Field(default=524_288, ge=1024, le=4_194_304)
    connection_test_timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    connection_test_max_file_bytes: int = Field(default=262_144, ge=64, le=2_097_152)
    rest_api_max_response_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)
    schema_discovery_timeout_seconds: float = Field(default=15.0, gt=0.0, le=60.0)
    schema_discovery_max_objects: int = Field(default=250, ge=1, le=2000)
    schema_discovery_max_fields_per_object: int = Field(default=500, ge=1, le=2000)
    schema_discovery_default_sample_limit: int = Field(default=100, ge=1, le=500)
    schema_discovery_max_sample_limit: int = Field(default=500, ge=1, le=1000)
    enable_api_docs: bool = True

    # PostgreSQL persistence configuration (optional; absent = stateless mode)
    database_url: SecretStr | None = None
    database_pool_min_size: int = Field(default=1, ge=1, le=50)
    database_pool_max_size: int = Field(default=10, ge=1, le=100)
    database_pool_timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    database_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    database_health_check_enabled: bool = True

    # Credential encryption configuration (required when DATABASE_URL is configured)
    credential_encryption_keys: SecretStr | None = None
    credential_active_key_id: str | None = None

    # Task 10 execution log sanitization & retention defaults
    execution_log_retention_days: int = Field(default=30, ge=1, le=3650)
    execution_log_max_context_bytes: int = Field(default=4096, ge=256, le=16384)
    execution_log_max_message_chars: int = Field(default=500, ge=100, le=1000)
    execution_log_cleanup_batch_limit: int = Field(default=5000, ge=100, le=50000)
    execution_auto_recovery_on_startup: bool = True

    # Task 11 pipeline scheduling & background execution settings
    scheduler_enabled: bool = True
    scheduler_poll_interval_seconds: float = Field(default=5.0, ge=0.2, le=300.0)
    scheduler_job_lease_seconds: int = Field(default=60, ge=10, le=3600)
    scheduler_lease_renewal_interval_seconds: float = Field(default=15.0, gt=0.5, le=1800.0)
    scheduler_batch_size: int = Field(default=25, ge=1, le=200)
    scheduler_max_concurrent_executions: int = Field(default=4, ge=1, le=50)
    scheduler_max_dispatch_attempts: int = Field(default=3, ge=1, le=10)
    scheduler_min_interval_seconds: int = Field(default=60, ge=1, le=86400)
    scheduler_max_interval_seconds: int = Field(default=31_536_000, ge=60, le=157_680_000)
    scheduler_max_catchup_occurrences: int = Field(default=1, ge=1, le=25)
    scheduler_shutdown_timeout_seconds: float = Field(default=10.0, ge=0.5, le=120.0)

    # Task 13 authentication, session lifecycle, CSRF, rate-limiting & proxy settings
    auth_cookie_name: str = "databridge_session"
    auth_csrf_cookie_name: str = "databridge_csrf"
    auth_csrf_header_name: str = "X-CSRF-Token"
    auth_cookie_secure: bool | None = None
    auth_cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    auth_cookie_path: str = "/"
    auth_trusted_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    auth_session_idle_timeout_seconds: int = Field(default=1800, ge=60, le=86_400)
    auth_session_absolute_lifetime_seconds: int = Field(default=43_200, ge=300, le=2_592_000)
    auth_session_cleanup_batch_limit: int = Field(default=500, ge=10, le=10_000)
    auth_login_rate_limit_window_seconds: int = Field(default=300, ge=30, le=3600)
    auth_login_rate_limit_ip_max_attempts: int = Field(default=20, ge=1, le=500)
    auth_login_rate_limit_email_max_attempts: int = Field(default=5, ge=1, le=100)
    auth_login_rate_limit_lockout_seconds: int = Field(default=300, ge=30, le=3600)
    auth_password_min_length: int = Field(default=12, ge=8, le=64)
    auth_password_max_length: int = Field(default=128, ge=64, le=1024)
    auth_trust_proxy_headers: bool = False
    auth_trusted_proxy_cidrs: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["127.0.0.1/32", "::1/128"]
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    @property
    def database_enabled(self) -> bool:
        """Return True when PostgreSQL persistence is configured."""
        return self.database_url is not None

    @property
    def encryption_configured(self) -> bool:
        """Return True when credential encryption keys and active key ID are configured."""
        return (
            self.credential_encryption_keys is not None
            and self.credential_active_key_id is not None
        )

    @property
    def resolved_auth_cookie_secure(self) -> bool:
        """Return effective Secure flag for auth cookies (strict by default outside development)."""
        if self.auth_cookie_secure is not None:
            return self.auth_cookie_secure
        return self.app_env != "development"

    @field_validator("database_url", mode="before")
    @classmethod
    def _validate_database_url(cls, value: object) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        stripped = raw.strip()
        if not stripped:
            return None

        parsed = urlparse(stripped)
        if parsed.scheme not in ("postgresql", "postgres"):
            raise ValueError("DATABASE_URL must use a postgresql:// or postgres:// scheme.")
        if not parsed.hostname or not parsed.netloc:
            raise ValueError("DATABASE_URL must include a valid hostname.")
        if not parsed.path or not parsed.path.strip("/"):
            raise ValueError("DATABASE_URL must include a target database name.")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("DATABASE_URL contains an invalid port.") from exc
        if port is not None and (port < 1 or port > 65535):
            raise ValueError("DATABASE_URL port must be between 1 and 65535.")

        return value if isinstance(value, SecretStr) else SecretStr(stripped)

    @field_validator("credential_encryption_keys", mode="before")
    @classmethod
    def _validate_credential_encryption_keys(cls, value: object) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        stripped = raw.strip()
        if not stripped:
            return None
        parse_credential_keyring_json(stripped)
        return value if isinstance(value, SecretStr) else SecretStr(stripped)

    @field_validator("credential_active_key_id", mode="before")
    @classmethod
    def _validate_credential_active_key_id(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("CREDENTIAL_ACTIVE_KEY_ID must be a string.")
        stripped = value.strip()
        if not stripped:
            return None
        if not _KEY_ID_RE.match(stripped):
            raise ValueError("CREDENTIAL_ACTIVE_KEY_ID has an invalid format.")
        return stripped

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> list[str]:
        return _parse_origin_list(value, field_label="CORS_ALLOWED_ORIGINS")

    @field_validator("cors_allowed_origins")
    @classmethod
    def _validate_cors_origins(cls, origins: list[str]) -> list[str]:
        return _validate_origin_entries(origins, field_label="CORS_ALLOWED_ORIGINS")

    @field_validator("auth_trusted_origins", mode="before")
    @classmethod
    def _parse_auth_trusted_origins(cls, value: object) -> list[str]:
        return _parse_origin_list(value, field_label="AUTH_TRUSTED_ORIGINS")

    @field_validator("auth_trusted_origins")
    @classmethod
    def _validate_auth_trusted_origins(cls, origins: list[str]) -> list[str]:
        return _validate_origin_entries(origins, field_label="AUTH_TRUSTED_ORIGINS")

    @field_validator("auth_cookie_name", "auth_csrf_cookie_name")
    @classmethod
    def _validate_cookie_names(cls, value: str) -> str:
        stripped = value.strip()
        if not _COOKIE_NAME_RE.match(stripped):
            raise ValueError("Auth cookie names must contain only [A-Za-z0-9_.-].")
        return stripped

    @field_validator("auth_csrf_header_name")
    @classmethod
    def _validate_csrf_header_name(cls, value: str) -> str:
        stripped = value.strip()
        if not _HEADER_NAME_RE.match(stripped):
            raise ValueError("AUTH_CSRF_HEADER_NAME has an invalid header name.")
        return stripped

    @field_validator("auth_cookie_path")
    @classmethod
    def _validate_cookie_path(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped.startswith("/"):
            raise ValueError("AUTH_COOKIE_PATH must start with '/'.")
        return stripped

    @field_validator("auth_trusted_proxy_cidrs", mode="before")
    @classmethod
    def _parse_trusted_proxy_cidrs(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("AUTH_TRUSTED_PROXY_CIDRS JSON must be a list.")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in stripped.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("Invalid AUTH_TRUSTED_PROXY_CIDRS format.")

    @field_validator("auth_trusted_proxy_cidrs")
    @classmethod
    def _validate_trusted_proxy_cidrs(cls, cidrs: list[str]) -> list[str]:
        validated: list[str] = []
        for entry in cidrs:
            try:
                net = ipaddress.ip_network(entry, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid CIDR in AUTH_TRUSTED_PROXY_CIDRS: {entry}") from exc
            validated.append(str(net))
        return validated

    @model_validator(mode="after")
    def _validate_runtime_invariants(self) -> "Settings":
        if self.database_pool_min_size > self.database_pool_max_size:
            raise ValueError(
                "DATABASE_POOL_MIN_SIZE must be less than or equal to DATABASE_POOL_MAX_SIZE."
            )

        if self.schema_discovery_default_sample_limit > self.schema_discovery_max_sample_limit:
            raise ValueError(
                "SCHEMA_DISCOVERY_DEFAULT_SAMPLE_LIMIT must be <= "
                "SCHEMA_DISCOVERY_MAX_SAMPLE_LIMIT."
            )

        if (self.credential_encryption_keys is None) != (self.credential_active_key_id is None):
            raise ValueError(
                "CREDENTIAL_ENCRYPTION_KEYS and CREDENTIAL_ACTIVE_KEY_ID must both be set together."
            )

        if (
            self.credential_encryption_keys is not None
            and self.credential_active_key_id is not None
        ):
            keyring = parse_credential_keyring_json(
                self.credential_encryption_keys.get_secret_value()
            )
            if self.credential_active_key_id not in keyring:
                raise ValueError(
                    "CREDENTIAL_ACTIVE_KEY_ID must match a key defined in "
                    "CREDENTIAL_ENCRYPTION_KEYS."
                )

        if self.scheduler_min_interval_seconds > self.scheduler_max_interval_seconds:
            raise ValueError(
                "SCHEDULER_MIN_INTERVAL_SECONDS must be <= SCHEDULER_MAX_INTERVAL_SECONDS."
            )

        if self.scheduler_lease_renewal_interval_seconds >= self.scheduler_job_lease_seconds:
            raise ValueError(
                "SCHEDULER_LEASE_RENEWAL_INTERVAL_SECONDS must be strictly less than "
                "SCHEDULER_JOB_LEASE_SECONDS."
            )

        # In production, do not keep localhost defaults unless explicitly configured.
        if self.app_env == "production" and self.cors_allowed_origins == [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]:
            if "CORS_ALLOWED_ORIGINS" not in os.environ:
                self.cors_allowed_origins = []

        if self.auth_session_idle_timeout_seconds > self.auth_session_absolute_lifetime_seconds:
            raise ValueError(
                "AUTH_SESSION_IDLE_TIMEOUT_SECONDS must be <= "
                "AUTH_SESSION_ABSOLUTE_LIFETIME_SECONDS."
            )

        if self.auth_password_min_length > self.auth_password_max_length:
            raise ValueError("AUTH_PASSWORD_MIN_LENGTH must be <= AUTH_PASSWORD_MAX_LENGTH.")

        if self.auth_cookie_name == self.auth_csrf_cookie_name:
            raise ValueError("AUTH_COOKIE_NAME and AUTH_CSRF_COOKIE_NAME must be distinct.")

        if self.auth_cookie_samesite == "none" and not self.resolved_auth_cookie_secure:
            raise ValueError("AUTH_COOKIE_SAMESITE='none' requires secure cookies.")

        if not self.auth_trusted_origins:
            self.auth_trusted_origins = list(self.cors_allowed_origins)

        if self.app_env == "production":
            if self.auth_cookie_secure is False:
                raise ValueError("AUTH_COOKIE_SECURE cannot be false when APP_ENV=production.")
            if not self.auth_trusted_origins:
                raise ValueError(
                    "AUTH_TRUSTED_ORIGINS or CORS_ALLOWED_ORIGINS must be configured in production."
                )
            for origin in self.auth_trusted_origins:
                parsed_origin = urlparse(origin)
                if parsed_origin.scheme != "https" and parsed_origin.hostname not in (
                    "localhost",
                    "127.0.0.1",
                ):
                    raise ValueError(
                        "Production AUTH_TRUSTED_ORIGINS must use https:// for non-localhost hosts."
                    )

        return self


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
