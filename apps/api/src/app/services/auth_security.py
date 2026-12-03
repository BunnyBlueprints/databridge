"""Cryptographic password hashing, token digests, CSRF helpers, and audit sanitization."""

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
from typing import Any

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Request, status

from app.core.config import Settings
from app.core.errors import sanitize_error_message
from app.schemas.connections import ConnectionApiError

_EMAIL_RE = re.compile(r"^[^@\s<>()\[\]\\,;:\"]+@[^@\s<>()\[\]\\,;:\"]+\.[^@\s<>()\[\]\\,;:\"]+$")

# OWASP-aligned Argon2id parameters: 64 MiB memory, 3 iterations, 4 lanes.
_PASSWORD_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65_536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)

# Precomputed Argon2id hash used during failed email lookups to equalize timing.
_DUMMY_PASSWORD_HASH = _PASSWORD_HASHER.hash("databridge-dummy-timing-guard-value-0001")

_SENSITIVE_AUDIT_KEYS = frozenset(
    {
        "password",
        "currentpassword",
        "newpassword",
        "passwordhash",
        "password_hash",
        "token",
        "sessiontoken",
        "session_token",
        "tokendigest",
        "token_digest",
        "csrftoken",
        "csrf_token",
        "cookie",
        "cookies",
        "authorization",
        "secret",
        "credentials",
        "bearertoken",
        "apikey",
        "api_key",
        "connectionuri",
        "dsn",
        "conninfo",
        "rawbody",
        "raw_body",
    }
)

MAX_AUDIT_CONTEXT_BYTES = 2048
MAX_AUDIT_STRING_CHARS = 240


def normalize_and_validate_email(raw_email: str) -> tuple[str, str]:
    """Validate and normalize an email address, returning (trimmed_email, normalized_email)."""
    if not isinstance(raw_email, str):
        raise ConnectionApiError(
            error_code="INVALID_EMAIL",
            message="Email address must be a valid string.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    trimmed = raw_email.strip()
    if not trimmed or len(trimmed) > 320 or any(ord(ch) < 32 for ch in trimmed):
        raise ConnectionApiError(
            error_code="INVALID_EMAIL",
            message="Email address is malformed or exceeds maximum length.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if not _EMAIL_RE.match(trimmed):
        raise ConnectionApiError(
            error_code="INVALID_EMAIL",
            message="Enter a valid email address.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    local_part, _, domain_part = trimmed.partition("@")
    if len(local_part) > 64 or len(domain_part) > 255 or ".." in domain_part:
        raise ConnectionApiError(
            error_code="INVALID_EMAIL",
            message="Enter a valid email address.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return trimmed, trimmed.lower()


def validate_display_name(raw_name: str) -> str:
    """Validate and trim a user display name."""
    if not isinstance(raw_name, str):
        raise ConnectionApiError(
            error_code="INVALID_DISPLAY_NAME",
            message="Display name must be a string.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    trimmed = raw_name.strip()
    if not trimmed or len(trimmed) > 120 or any(ord(ch) < 32 for ch in trimmed):
        raise ConnectionApiError(
            error_code="INVALID_DISPLAY_NAME",
            message="Display name must be between 1 and 120 printable characters.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return trimmed


def validate_password_policy(
    password: str,
    *,
    min_length: int = 12,
    max_length: int = 128,
) -> None:
    """Enforce bounded password length and input hygiene without arbitrary composition rules."""
    if not isinstance(password, str):
        raise ConnectionApiError(
            error_code="INVALID_PASSWORD",
            message="Password must be a string.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if "\x00" in password or any(ord(ch) < 32 or ord(ch) == 127 for ch in password):
        raise ConnectionApiError(
            error_code="INVALID_PASSWORD",
            message="Password contains disallowed control characters.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if not password.strip():
        raise ConnectionApiError(
            error_code="INVALID_PASSWORD",
            message="Password cannot be empty or whitespace only.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if len(password) < min_length:
        raise ConnectionApiError(
            error_code="INVALID_PASSWORD",
            message=f"Password must be at least {min_length} characters long.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if len(password) > max_length:
        raise ConnectionApiError(
            error_code="INVALID_PASSWORD",
            message=f"Password must not exceed {max_length} characters.",
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


def hash_password(password: str) -> str:
    """Hash a validated plaintext password using Argon2id."""
    return _PASSWORD_HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> tuple[bool, bool]:
    """Verify a password against an Argon2id hash.

    Returns `(verified, needs_rehash)`. Never raises on mismatch or malformed input.
    """
    if not password or not password_hash or "\x00" in password:
        return False, False
    try:
        verified = _PASSWORD_HASHER.verify(password_hash, password)
        needs_rehash = verified and _PASSWORD_HASHER.check_needs_rehash(password_hash)
        return bool(verified), bool(needs_rehash)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, False


def perform_dummy_password_check(password: str) -> None:
    """Run Argon2id verification against a dummy hash to equalize missing-user timing."""
    try:
        _PASSWORD_HASHER.verify(_DUMMY_PASSWORD_HASH, password or "invalid")
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return


def generate_session_token() -> str:
    """Generate a cryptographically random 256-bit opaque session token."""
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    """Return the SHA-256 hex digest of an opaque session token for DB persistence."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    """Generate a cryptographically random CSRF token."""
    return secrets.token_urlsafe(32)


def verify_csrf_token_pair(cookie_token: str | None, header_token: str | None) -> bool:
    """Compare CSRF cookie and header tokens in constant time."""
    if not cookie_token or not header_token:
        return False
    cookie_trimmed = cookie_token.strip()
    header_trimmed = header_token.strip()
    if len(cookie_trimmed) < 16 or len(header_trimmed) < 16:
        return False
    return hmac.compare_digest(cookie_trimmed, header_trimmed)


def extract_client_ip(request: Request, settings: Settings) -> str:
    """Extract client IP safely, honoring forwarding headers ONLY from trusted proxies."""
    peer_host = request.client.host if request.client and request.client.host else ""
    if not peer_host:
        return "unknown"

    if not settings.auth_trust_proxy_headers:
        return peer_host[:64]

    try:
        peer_ip = ipaddress.ip_address(peer_host)
    except ValueError:
        return peer_host[:64]

    trusted_nets = [
        ipaddress.ip_network(cidr, strict=False) for cidr in settings.auth_trusted_proxy_cidrs
    ]
    if not any(peer_ip in net for net in trusted_nets):
        return str(peer_ip)

    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        candidates = [part.strip() for part in xff.split(",") if part.strip()]
        for raw_candidate in reversed(candidates):
            try:
                candidate_ip = ipaddress.ip_address(raw_candidate)
            except ValueError:
                continue
            if not any(candidate_ip in net for net in trusted_nets):
                return str(candidate_ip)
        if candidates:
            try:
                return str(ipaddress.ip_address(candidates[0]))
            except ValueError:
                pass

    x_real_ip = request.headers.get("x-real-ip", "").strip()
    if x_real_ip:
        try:
            return str(ipaddress.ip_address(x_real_ip))
        except ValueError:
            pass

    return str(peer_ip)


def build_sanitized_client_metadata(request: Request, settings: Settings) -> dict[str, str]:
    """Return bounded, sanitized client metadata for session tracking."""
    client_ip = extract_client_ip(request, settings)
    user_agent = (request.headers.get("user-agent") or "").strip()
    safe_ua = sanitize_error_message(user_agent, "unknown")[:120] if user_agent else "unknown"
    return {
        "clientIp": client_ip[:64],
        "userAgent": safe_ua,
    }


def _sanitize_audit_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 3:
        return "[truncated]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        cleaned = sanitize_error_message(value, "[redacted]")
        return cleaned[:MAX_AUDIT_STRING_CHARS]
    if isinstance(value, list):
        return [_sanitize_audit_value(item, depth=depth + 1) for item in value[:12]]
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 20:
                break
            key_str = str(k)[:64]
            if key_str.lower() in _SENSITIVE_AUDIT_KEYS:
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = _sanitize_audit_value(v, depth=depth + 1)
        return sanitized
    return str(value)[:MAX_AUDIT_STRING_CHARS]


def sanitize_audit_context(raw_context: dict[str, Any] | None) -> dict[str, Any]:
    """Sanitize and byte-bound context JSON stored in security_audit_events."""
    if not raw_context:
        return {}
    sanitized = _sanitize_audit_value(raw_context, depth=0)
    if not isinstance(sanitized, dict):
        return {}
    encoded = json.dumps(sanitized, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(encoded) <= MAX_AUDIT_CONTEXT_BYTES:
        return sanitized
    bounded: dict[str, Any] = {}
    for key, val in sanitized.items():
        candidate = {**bounded, key: val}
        candidate_bytes = len(json.dumps(candidate, separators=(",", ":")).encode("utf-8"))
        if candidate_bytes > MAX_AUDIT_CONTEXT_BYTES - 32:
            bounded["_truncated"] = True
            break
        bounded[key] = val
    return bounded
