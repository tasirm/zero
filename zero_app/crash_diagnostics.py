"""Opt-in, locally-built diagnostics bundle for bug reports.

Rules:

* Nothing is created unless ``opt_in=True`` is passed explicitly, and the
  bundle is only ever written to a local zip the user can inspect and
  attach themselves. This module never uploads anything.
* Config values, history tails, and crash-log tails are scrubbed before
  they enter the zip: emails, home-directory paths (which leak the
  Windows username), bearer/API tokens, JWTs, and URL credentials are
  redacted. Secret-looking config keys are dropped to ``"[redacted]"``
  regardless of value, and free-form collections (macros, blocked apps)
  are reduced to counts.

Pure standard library.
"""

from __future__ import annotations

import json
import platform
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Union
from urllib.parse import urlparse

REDACTED = "[redacted]"

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# C:\Users\<name>\... and \\server\share\Users\<name>\...
_WIN_HOME_RE = re.compile(r"(?i)([A-Za-z]:\\Users\\)[^\\\s\"']+")
_UNIX_HOME_RE = re.compile(r"(/(?:home|Users)/)[^/\s\"']+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
# key=value / "key": "value" style secrets
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"password|passwd|secret|credential|private[_-]?key)\b(\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s,;}\]&]+)"
)
# Well-known token shapes: OpenAI-style, Google API keys, GitHub tokens, JWTs.
_TOKEN_SHAPE_RES = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)
_URL_CREDENTIAL_RE = re.compile(r"(://)[^/@\s\"']+@")
_URL_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|token|key|secret|password)=)[^&\s\"']+"
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|passwd|credential|auth|private|cookie|session)"
)
_COUNT_ONLY_KEYS = frozenset({"macros", "blocked_apps", "privacy_accepted_for"})


def redact_text(text: str) -> str:
    """Redact emails, home paths, tokens, and URL credentials from text."""
    if not text:
        return text
    # URL credentials first: otherwise the email pattern eats
    # "password@host" and leaves a dangling "user:" behind.
    out = _URL_CREDENTIAL_RE.sub(r"\g<1>" + REDACTED + "@", text)
    out = _URL_QUERY_SECRET_RE.sub(r"\g<1>" + REDACTED, out)
    out = _EMAIL_RE.sub(REDACTED, out)
    out = _WIN_HOME_RE.sub(r"\g<1>" + REDACTED, out)
    out = _UNIX_HOME_RE.sub(r"\g<1>" + REDACTED, out)
    out = _BEARER_RE.sub("Bearer " + REDACTED, out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    for pattern in _TOKEN_SHAPE_RES:
        out = pattern.sub(REDACTED, out)
    return out


def _scrub_url(value: str) -> str:
    """Keep scheme + host (+port) of a URL; drop userinfo, path, and query."""
    try:
        parsed = urlparse(value)
    except ValueError:
        return REDACTED
    if not parsed.scheme or not parsed.hostname:
        return redact_text(value)
    host = parsed.hostname
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}"


def scrub_value(key: str, value: Any, depth: int = 0) -> Any:
    """Scrub one config value; ``key`` decides how aggressive to be."""
    if _SENSITIVE_KEY_RE.search(key):
        return REDACTED
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if key.endswith("_url") or "://" in value:
            return _scrub_url(value)
        return redact_text(value)[:200]
    if isinstance(value, Mapping):
        if depth >= 2:
            return {"count": len(value)}
        return {str(k): scrub_value(str(k), v, depth + 1) for k, v in list(value.items())[:50]}
    if isinstance(value, (list, tuple)):
        if key in _COUNT_ONLY_KEYS or depth >= 2:
            return {"count": len(value)}
        return [scrub_value(key, item, depth + 1) for item in list(value)[:20]]
    return redact_text(str(value))[:200]


def scrub_config(config: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """A shareable summary of the app config with secrets removed."""
    if not config:
        return {}
    return {str(k): scrub_value(str(k), v) for k, v in config.items()}


def tail_text(
    path: Union[str, Path],
    max_lines: int = 200,
    max_bytes: int = 256 * 1024,
) -> str:
    """Last ``max_lines`` lines of a file (bounded read), scrubbed.

    Returns ``""`` when the file is missing or unreadable.
    """
    try:
        file_path = Path(path)
        size = file_path.stat().st_size
        with file_path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                handle.readline()  # drop the partial first line
            raw = handle.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()[-max_lines:]
    return redact_text("\n".join(lines))


def system_info(app_version: Optional[str] = None) -> dict[str, Any]:
    """Version/OS/Python facts for the bundle manifest (no hostname/username)."""
    return {
        "app": "Zero Desktop AI",
        "app_version": app_version or _detect_app_version(),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "os": platform.system(),
        "os_release": platform.release(),
        "os_version": platform.version(),
        "machine": platform.machine(),
        "frozen": bool(getattr(sys, "frozen", False)),
    }


def _detect_app_version() -> str:
    try:
        from . import __version__

        return str(__version__)
    except Exception:
        return "unknown"


_BUNDLE_README = """\
Zero Desktop AI diagnostics bundle
==================================

This zip was created locally, at your request, to attach to a bug report.
Nothing was uploaded automatically; you choose whether to share it.

Contents:
  manifest.json       app / OS / Python versions (no hostname or username)
  config-summary.json your settings with secrets, emails, and paths redacted
  history-tail.txt    last lines of the command history, scrubbed
  crash-tail.txt      last lines of the crash log, scrubbed

Please skim the files before sharing. Redaction is best-effort: if you
spot anything private, delete that file from the zip or do not share it.
"""


def create_bundle(
    dest_zip: Union[str, Path],
    opt_in: bool,
    config: Optional[Mapping[str, Any]] = None,
    history_path: Optional[Union[str, Path]] = None,
    crash_log_path: Optional[Union[str, Path]] = None,
    app_version: Optional[str] = None,
    max_tail_lines: int = 200,
    now: Optional[datetime] = None,
) -> Optional[Path]:
    """Write a scrubbed diagnostics zip; return its path, or ``None``.

    ``opt_in`` must be explicitly ``True`` — otherwise nothing is created
    and ``None`` is returned. The bundle is written locally only.
    """
    if not opt_in:
        return None
    dest = Path(dest_zip)
    dest.parent.mkdir(parents=True, exist_ok=True)
    created_at = (now or datetime.now(timezone.utc)).isoformat()
    manifest = {"created_at": created_at, **system_info(app_version)}
    history_tail = tail_text(history_path, max_tail_lines) if history_path else ""
    crash_tail = tail_text(crash_log_path, max_tail_lines) if crash_log_path else ""
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("README.txt", _BUNDLE_README)
        bundle.writestr("manifest.json", json.dumps(manifest, indent=2))
        bundle.writestr("config-summary.json", json.dumps(scrub_config(config), indent=2, default=str))
        bundle.writestr("history-tail.txt", history_tail)
        bundle.writestr("crash-tail.txt", crash_tail)
    return dest
