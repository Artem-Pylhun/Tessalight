"""Security utilities: secret redaction, payload size capping, and localhost guards."""

from __future__ import annotations

from collections.abc import Mapping
import hmac
import json
import os
import re
import secrets
from typing import Any

SESSION_COOKIE_NAME = "tessella_session"
REDACTED_PLACEHOLDER = "[REDACTED]"

_STANDALONE_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Private key PEM blocks
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    ),
    # JSON Web Tokens (header.payload.signature)
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    # Google API keys
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    # OpenAI / Anthropic / Stripe / HF / npm / PyPI / GitHub / Slack / AWS Key IDs
    re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{24,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{24,}\b"),
    re.compile(r"\bpypi-[A-Za-z0-9_-]{24,}\b"),
)

_AUTH_HEADER_PATTERN = re.compile(
    r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}"
)

# Any URI scheme with embedded user:password@host (http, postgres, mysql, redis, mongodb+srv, amqp, etc.)
_URI_CREDENTIAL_PATTERN = re.compile(
    r"\b([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@\"']+:)"
    r"([^@\s/\"']+)"
    r"(@)"
)

# Key=value or JSON "key": "value" for secret-bearing variable/property names
_KV_SECRET_PATTERN = re.compile(
    r'(?i)(["\']?\b[A-Za-z0-9_-]*'
    r'(?:secret|password|passwd|pwd|api[_-]?key|private[_-]?key|'
    r'(?:access|refresh|auth|session|client|bot|api|bearer|id)[_-]?token|(?<![A-Za-z0-9_])token)'
    r'[A-Za-z0-9_-]*["\']?\s*[:=]\s*["\']?)'
    r'([^"\',\s\}\]]{6,})'
    r'(["\']?)'
)


def redact_secrets(text: str) -> tuple[str, bool]:
    """Redact likely credentials/tokens from text. Returns (redacted_text, was_modified)."""
    if not text:
        return text, False

    current = text
    modified = False

    for pattern in _STANDALONE_SECRET_PATTERNS:
        updated, count = pattern.subn(REDACTED_PLACEHOLDER, current)
        if count > 0:
            current = updated
            modified = True

    updated, count = _AUTH_HEADER_PATTERN.subn(rf"\1 {REDACTED_PLACEHOLDER}", current)
    if count > 0:
        current = updated
        modified = True

    def _replace_uri(match: re.Match[str]) -> str:
        nonlocal modified
        if match.group(2) == REDACTED_PLACEHOLDER:
            return match.group(0)
        modified = True
        return f"{match.group(1)}{REDACTED_PLACEHOLDER}{match.group(3)}"

    current = _URI_CREDENTIAL_PATTERN.sub(_replace_uri, current)

    def _replace_kv(match: re.Match[str]) -> str:
        nonlocal modified
        key_part = match.group(1).lower()
        # Do not redact token count telemetry fields (e.g. prompt_tokens / completion_tokens)
        if "tokens" in key_part:
            return match.group(0)
        val = match.group(2)
        if val == REDACTED_PLACEHOLDER:
            return match.group(0)
        modified = True
        return f"{match.group(1)}{REDACTED_PLACEHOLDER}{match.group(3)}"

    current = _KV_SECRET_PATTERN.sub(_replace_kv, current)
    return current, modified


def sanitize_payload(
    payload: Any,
    *,
    max_bytes: int = 16_384,
) -> tuple[str, bool, bool]:
    """Serialize, redact secrets, and strictly enforce UTF-8 byte size cap on JSON output.

    Returns (payload_json, was_redacted, was_truncated).
    """
    raw_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    redacted_json, was_redacted = redact_secrets(raw_json)
    encoded = redacted_json.encode("utf-8")
    if len(encoded) <= max_bytes:
        return redacted_json, was_redacted, False

    original_bytes = len(encoded)
    best_wrapped = json.dumps(
        {
            "_truncated": True,
            "original_bytes": original_bytes,
            "preview": "",
        },
        ensure_ascii=False,
        sort_keys=True,
    )

    low = 0
    high = min(len(redacted_json), max_bytes)
    while low <= high:
        mid = (low + high) // 2
        candidate = json.dumps(
            {
                "_truncated": True,
                "original_bytes": original_bytes,
                "preview": redacted_json[:mid],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        if len(candidate.encode("utf-8")) <= max_bytes:
            best_wrapped = candidate
            low = mid + 1
        else:
            high = mid - 1

    return best_wrapped, was_redacted, True


def generate_session_token() -> str:
    """Generate a cryptographically random local session cookie value."""
    return secrets.token_urlsafe(32)


def verify_session_token(candidate: str | None, expected: str) -> bool:
    """Constant-time verification of the local session cookie."""
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate, expected)


def is_valid_localhost_host(host_header: str | None, *, allowed_port: int) -> bool:
    """Validate HTTP Host header strictly matches loopback interface and port."""
    if not host_header:
        return False
    normalized = host_header.strip().lower()
    allowed = {
        f"127.0.0.1:{allowed_port}",
        f"localhost:{allowed_port}",
    }
    return normalized in allowed


def is_valid_localhost_origin(origin_header: str | None, *, allowed_port: int) -> bool:
    """Validate HTTP Origin header on POST requests strictly matches loopback UI."""
    if not origin_header:
        return False
    normalized = origin_header.strip().lower().rstrip("/")
    allowed = {
        f"http://127.0.0.1:{allowed_port}",
        f"http://localhost:{allowed_port}",
    }
    return normalized in allowed


_STRIPPED_ENV_PREFIXES: tuple[str, ...] = (
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_APPLICATION_",
    "STRIPE_",
    "SLACK_",
)

_STRIPPED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "HF_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "TESSELLA_SESSION_SECRET",
        "DATABASE_URL",
    }
)


def build_sanitized_agent_env(
    base_env: Mapping[str, str] | None = None,
    *,
    allow_keys: set[str] | None = None,
) -> dict[str, str]:
    """Return a scrubbed environment dict for child CLI agents, stripping unrelated host secrets."""
    source = base_env if base_env is not None else os.environ
    allowed = {k.upper() for k in (allow_keys or set())}
    sanitized: dict[str, str] = {}
    for k, v in source.items():
        upper_k = k.upper()
        if upper_k in allowed:
            sanitized[k] = v
            continue
        if upper_k in _STRIPPED_ENV_KEYS:
            continue
        if any(upper_k.startswith(pref) for pref in _STRIPPED_ENV_PREFIXES):
            continue
        sanitized[k] = v
    return sanitized
