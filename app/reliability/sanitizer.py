"""
Credential and sensitive data sanitization for ModelMux.
Ensures API keys, bearer tokens, passwords, and authorization headers
are never leaked in attempt logs, database records, or error messages.
"""

import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# Regular expression patterns for common credentials and sensitive tokens
SENSITIVE_PATTERNS = [
    # Authorization header / Bearer token (e.g. "Bearer ya29...", "Bearer sk-...")
    (re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]+", re.IGNORECASE), r"\1[REDACTED]"),
    # Standard OpenAI / Groq / Anthropic API keys (e.g. sk-..., gsk-..., gsk_...)
    (re.compile(r"\b((?:g?sk[-_])[A-Za-z0-9_\-\.]{8,})\b", re.IGNORECASE), r"[REDACTED_API_KEY]"),
    # Google Gemini API key format (e.g. AIzaSy...)
    (re.compile(r"\b(AIza[0-9A-Za-z\-_]{20,})\b"), r"[REDACTED_API_KEY]"),
    # ModelMux API key format (e.g. mm_...)
    (re.compile(r"\b(mm_[0-9A-Za-z\-_]{16,})\b"), r"[REDACTED_API_KEY]"),
    # URI query parameters and headers: key=..., api_key=..., token=..., secret=...
    (re.compile(r"((?:api[_-]?key|key|token|secret|password)=)[^&\s]+", re.IGNORECASE), r"\1[REDACTED]"),
    # Generic Authorization, X-API-Key, and X-Admin-Secret header lines
    (re.compile(r"((?:Authorization|X-API-Key|X-Admin-Secret):\s*)[^\r\n]+", re.IGNORECASE), r"\1[REDACTED]"),
]


def sanitize_error_message(message: str) -> str:
    """Scrub sensitive credentials, tokens, and keys from an error string."""
    if not message:
        return ""
    sanitized = str(message)
    for pattern, replacement in SENSITIVE_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


def sanitize_error(err: Any) -> str | None:
    """
    Produce a clean error category and sanitized error message.
    Never exposes raw secrets or credentials.
    """
    if err is None:
        return None
    if isinstance(err, str):
        return sanitize_error_message(err)
    category = type(err).__name__
    msg = str(err).strip()
    if not msg:
        return category
    return f"{category}: {sanitize_error_message(msg)}"


def redact_url_password(url: str) -> str:
    """Redact embedded passwords in connection URLs (e.g., DATABASE_URL, REDIS_URL) before logging."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        if parts.password is None:
            return url
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port is not None else ""
        user = parts.username or ""
        netloc = f"{user}:[REDACTED]@{host}{port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        return "[REDACTED_URL]"
