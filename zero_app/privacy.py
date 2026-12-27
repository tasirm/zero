"""Privacy centre for Zero: local-only gating, capture consent, redaction, data-flow ledger.

Pure stdlib, no Windows imports, so every rule here is unit-testable anywhere.

Design notes
------------
* Local-only is a *hard* gate and fails closed: an unrecognised provider is
  treated as cloud, and a ``custom`` provider is local only when its base URL
  points at loopback (``localhost`` / ``127.0.0.1`` / ``::1``).  LAN addresses
  are not loopback, so they do not pass a local-only gate.
* Redaction is on by default (``should_redact=True``).  ``redact_text`` always
  redacts when called explicitly; :meth:`PrivacyCenter.redact` honours the
  user's toggle.
* The data-flow ledger records *that* data left (provider, purpose, modality,
  byte count, app, timestamp) — never the payload itself.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlparse

__all__ = [
    "PrivacyError",
    "PrivacyCenter",
    "DataFlowLedger",
    "is_local_provider",
    "is_cloud_provider",
    "provider_vendor",
    "redact_text",
    "redact_with_report",
    "scrub_secrets",
    "luhn_valid",
    "LOCAL_VENDORS",
    "CLOUD_VENDORS",
    "MODALITIES",
]


class PrivacyError(RuntimeError):
    """Raised when an action would violate the configured privacy rules."""


LOCAL_VENDORS = frozenset({
    "fake", "mock", "offline", "local", "ollama", "lmstudio", "lm-studio",
    "lm_studio", "vllm", "llamacpp", "llama.cpp", "llama-cpp", "jan",
    "gpt4all", "koboldcpp", "textgen", "localai", "whisper-local",
})
CLOUD_VENDORS = frozenset({
    "gemini", "google", "openrouter", "nvidia", "openai", "anthropic",
    "deepseek", "azure", "bedrock", "aws", "groq", "together", "mistral",
    "cohere", "xai", "perplexity", "fireworks", "huggingface", "hf",
    "replicate", "elevenlabs", "deepgram", "assemblyai",
})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})
MODALITIES = frozenset({"screenshot", "audio", "text", "video", "file", "other"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _spec_parts(provider_spec: Any) -> tuple[str, str]:
    """Return ``(vendor, base_url)`` from a spec string / mapping / object."""
    if provider_spec is None:
        return "", ""
    if isinstance(provider_spec, Mapping):
        vendor = str(provider_spec.get("vendor") or provider_spec.get("provider") or "")
        url = str(provider_spec.get("base_url") or provider_spec.get("url") or "")
        if not vendor and provider_spec.get("spec"):
            return _spec_parts(str(provider_spec["spec"]))
        return vendor.strip().lower(), url.strip()
    vendor = getattr(provider_spec, "vendor", None) or getattr(provider_spec, "provider", None)
    if vendor:
        url = getattr(provider_spec, "base_url", "") or getattr(provider_spec, "url", "")
        return str(vendor).strip().lower(), str(url or "").strip()
    spec = str(provider_spec).strip()
    if "://" in spec:
        # A bare URL, or "custom:http://127.0.0.1:1234/v1".
        head, _, rest = spec.partition(":")
        if head.lower() in ("http", "https"):
            return "custom", spec
        return head.strip().lower(), rest.strip()
    vendor, _, _model = spec.partition(":")
    return vendor.strip().lower(), ""


def provider_vendor(provider_spec: Any) -> str:
    """Normalised vendor token for a provider spec (``gemini:flash`` -> ``gemini``)."""
    return _spec_parts(provider_spec)[0]


def _is_loopback_url(url: str) -> bool:
    if not url:
        return False
    candidate = url if "://" in url else f"http://{url}"
    try:
        host = (urlparse(candidate).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS or host.endswith(".localhost")


def is_local_provider(provider_spec: Any, base_url: Optional[str] = None) -> bool:
    """True only when the provider is known-local or a loopback custom endpoint.

    Unknown vendors fail closed (treated as cloud).
    """
    vendor, spec_url = _spec_parts(provider_spec)
    url = (base_url or spec_url or "").strip()
    if vendor in LOCAL_VENDORS:
        # A nominally-local vendor pointed at a remote URL is not local.
        return not url or _is_loopback_url(url)
    if vendor == "custom":
        return _is_loopback_url(url)
    if vendor in CLOUD_VENDORS:
        return False
    if not vendor:
        return _is_loopback_url(url)
    return False


def is_cloud_provider(provider_spec: Any, base_url: Optional[str] = None) -> bool:
    """Inverse of :func:`is_local_provider` (unknown providers count as cloud)."""
    return not is_local_provider(provider_spec, base_url)


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_API_KEY_RES = (
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),
    re.compile(r"\bsk-or-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{16,}\b"),
)
_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|pwd|"
    r"private[_-]?key|client[_-]?secret)\b(\s*[:=]\s*)(\"[^\"]+\"|'[^']+'|\S+)"
)
_OTP_RE = re.compile(
    r"(?i)\b(otp|one[- ]time (?:code|password)|verification code|security code|"
    r"passcode|pin)\b(\s*(?:is|:|=)?\s*)(\d{4,8})\b"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
_PHONE_RES = (
    # International: +91 98765 43210, +1 (415) 555-0132
    re.compile(r"(?<![\w+])\+\d{1,3}[\s.-]?\(?\d{2,5}\)?(?:[\s.-]?\d{3,5}){1,3}(?!\d)"),
    # Indian mobile with optional trunk 0: 098765 43210 / 9876543210
    re.compile(r"(?<![\d])0?[6-9]\d{4}[\s-]?\d{5}(?![\d])"),
    # US style: (415) 555-0132 / 415-555-0132
    re.compile(r"(?<![\d])\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?![\d])"),
)


def luhn_valid(digits: str) -> bool:
    """Standard Luhn checksum over a string of digits."""
    ds = [int(c) for c in digits if c.isdigit()]
    if len(ds) < 13:
        return False
    total = 0
    for i, d in enumerate(reversed(ds)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def redact_with_report(text: str) -> tuple[str, dict[str, int]]:
    """Redact PII/secrets, returning ``(clean_text, {kind: count})``."""
    out = text or ""
    counts: dict[str, int] = {}

    def sub(pattern: re.Pattern[str], repl: Any, kind: str) -> None:
        nonlocal out
        out, n = pattern.subn(repl, out)
        if n:
            counts[kind] = counts.get(kind, 0) + n

    sub(_JWT_RE, "[JWT_REDACTED]", "jwt")
    sub(_BEARER_RE, "Bearer [TOKEN_REDACTED]", "bearer_token")
    for pat in _API_KEY_RES:
        sub(pat, "[API_KEY_REDACTED]", "api_key")
    sub(_ASSIGNMENT_RE, lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", "credential")
    sub(_OTP_RE, lambda m: f"{m.group(1)}{m.group(2)}[OTP_REDACTED]", "otp")
    sub(_EMAIL_RE, "[EMAIL_REDACTED]", "email")

    def _card(m: re.Match[str]) -> str:
        raw = m.group(0)
        digits = re.sub(r"\D", "", raw)
        if 13 <= len(digits) <= 19 and luhn_valid(digits):
            counts["card"] = counts.get("card", 0) + 1
            return "[CARD_REDACTED]"
        return raw

    out = _CARD_CANDIDATE_RE.sub(_card, out)
    for pat in _PHONE_RES:
        sub(pat, "[PHONE_REDACTED]", "phone")
    return out, counts


def redact_text(text: str) -> str:
    """Redact emails, phones, Luhn-valid cards, JWTs, API keys and OTPs."""
    return redact_with_report(text)[0]


def scrub_secrets(text: str) -> str:
    """Alias used by audit/memory writers; same guarantees as :func:`redact_text`."""
    return redact_text(text)


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(k): ("[REDACTED]" if _is_secret_key(str(k)) else _scrub_value(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_value(v) for v in value]
    return value


_SECRET_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|auth|bearer|secret|password|passwd|"
    r"credential|private[_-]?key|otp|pin$|session|cookie)"
)


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key))


# --------------------------------------------------------------------------
# Data-flow ledger
# --------------------------------------------------------------------------

@dataclass
class DataFlowLedger:
    """Append-only record of what left the device (metadata only, never payloads).

    With ``path=None`` it is purely in-memory; with a path it appends JSONL and
    reloads any existing entries on construction.
    """

    path: Optional[Path] = None
    max_bytes: int = 2_000_000
    _entries: list[dict[str, Any]] = field(default_factory=list, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if self.path is not None:
            self.path = Path(self.path)
            self._load()

    def _load(self) -> None:
        assert self.path is not None
        if not self.path.exists():
            return
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                self._entries.append(row)

    def record(
        self,
        provider: str,
        purpose: str,
        modality: str,
        byte_count: int = 0,
        app: str = "",
        timestamp: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> dict[str, Any]:
        """Record one outbound flow and return the stored entry."""
        modality_norm = (modality or "other").strip().lower()
        if modality_norm not in MODALITIES:
            modality_norm = "other"
        entry = {
            "timestamp": timestamp or _now_iso(),
            "provider": str(provider or "unknown"),
            "vendor": provider_vendor(provider) or "unknown",
            "local": is_local_provider(provider, base_url),
            "purpose": redact_text(str(purpose or "")),
            "modality": modality_norm,
            "bytes": max(0, int(byte_count or 0)),
            "app": str(app or ""),
        }
        with self._lock:
            self._entries.append(entry)
            if self.path is not None:
                self._append_line(entry)
        return dict(entry)

    def _append_line(self, entry: dict[str, Any]) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        if self.path.exists() and self.path.stat().st_size + len(line.encode()) > self.max_bytes:
            rotated = self.path.with_suffix(self.path.suffix + ".1")
            os.replace(self.path, rotated)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    def entries(self, limit: Optional[int] = None) -> list[dict[str, Any]]:
        rows = [dict(e) for e in self._entries]
        return rows[-limit:] if limit else rows

    def tail(self, n: int = 20) -> list[dict[str, Any]]:
        return self.entries(limit=max(0, n))

    def summary(self) -> dict[str, Any]:
        """Aggregate counts/bytes by provider, modality and purpose."""
        by_provider: dict[str, dict[str, Any]] = {}
        by_modality: dict[str, dict[str, int]] = {}
        by_purpose: dict[str, dict[str, int]] = {}
        total_bytes = cloud_bytes = local_bytes = 0
        for e in self._entries:
            b = int(e.get("bytes") or 0)
            total_bytes += b
            if e.get("local"):
                local_bytes += b
            else:
                cloud_bytes += b
            prov = by_provider.setdefault(
                str(e.get("provider") or "unknown"),
                {"events": 0, "bytes": 0, "local": bool(e.get("local"))},
            )
            prov["events"] += 1
            prov["bytes"] += b
            for bucket, key in ((by_modality, e.get("modality")), (by_purpose, e.get("purpose"))):
                row = bucket.setdefault(str(key or "other"), {"events": 0, "bytes": 0})
                row["events"] += 1
                row["bytes"] += b
        return {
            "total_events": len(self._entries),
            "total_bytes": total_bytes,
            "cloud_bytes": cloud_bytes,
            "local_bytes": local_bytes,
            "by_provider": by_provider,
            "by_modality": by_modality,
            "by_purpose": by_purpose,
            "last_timestamp": self._entries[-1]["timestamp"] if self._entries else None,
        }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            if self.path is not None and self.path.exists():
                self.path.write_text("", encoding="utf-8")


# --------------------------------------------------------------------------
# Privacy centre
# --------------------------------------------------------------------------

def _norm_app(value: str) -> str:
    """Normalise an exe name / app label / window title for consent matching."""
    s = (value or "").strip().lower().replace("\\", "/")
    s = s.rsplit("/", 1)[-1]
    if s.endswith(".exe"):
        s = s[:-4]
    return " ".join(s.split())


@dataclass
class PrivacyCenter:
    """User privacy settings plus the gates that enforce them."""

    local_only: bool = False
    should_redact: bool = True
    capture_allow: list[str] = field(default_factory=list)
    capture_deny: list[str] = field(default_factory=list)
    capture_ask: list[str] = field(default_factory=list)
    default_capture: str = "ask"  # allow | deny | ask
    ledger: DataFlowLedger = field(default_factory=DataFlowLedger)

    def __post_init__(self) -> None:
        self.capture_allow = [_norm_app(a) for a in self.capture_allow if _norm_app(a)]
        self.capture_deny = [_norm_app(a) for a in self.capture_deny if _norm_app(a)]
        self.capture_ask = [_norm_app(a) for a in self.capture_ask if _norm_app(a)]
        if self.default_capture not in ("allow", "deny", "ask"):
            raise ValueError("default_capture must be 'allow', 'deny' or 'ask'")

    # -- local-only gate ---------------------------------------------------
    def is_cloud_provider_allowed(
        self, provider_spec: Any, base_url: Optional[str] = None
    ) -> bool:
        """Whether this provider may be used under the current settings.

        With ``local_only`` off, everything is allowed.  With it on, only
        known-local / loopback providers pass; cloud and unknown providers
        are refused.
        """
        if not self.local_only:
            return True
        return is_local_provider(provider_spec, base_url)

    def assert_provider_allowed(
        self, provider_spec: Any, base_url: Optional[str] = None
    ) -> None:
        if not self.is_cloud_provider_allowed(provider_spec, base_url):
            raise PrivacyError(
                f"Local-only mode blocks cloud provider {provider_spec!r}; "
                "switch to a local model (Ollama / LM Studio) or turn local-only off."
            )

    # -- capture consent ---------------------------------------------------
    @staticmethod
    def _matches(patterns: Iterable[str], candidates: list[str]) -> bool:
        for pat in patterns:
            for cand in candidates:
                if not cand:
                    continue
                if "*" in pat or "?" in pat:
                    # Globs match anywhere, so "bank*" catches a window
                    # titled "My Bank - login", not just a leading match.
                    if fnmatch.fnmatch(cand, pat) or fnmatch.fnmatch(cand, f"*{pat}*"):
                        return True
                elif pat == cand or pat in cand or cand in pat:
                    return True
        return False

    def capture_decision(
        self, app: str = "", exe: str = "", title: str = ""
    ) -> str:
        """``allow`` / ``deny`` / ``ask`` for capturing this app.  Deny wins."""
        candidates = [_norm_app(v) for v in (app, exe, title) if v]
        if self._matches(self.capture_deny, candidates):
            return "deny"
        if self._matches(self.capture_allow, candidates):
            return "allow"
        if self._matches(self.capture_ask, candidates):
            return "ask"
        return self.default_capture

    def can_capture(self, app: str = "", exe: str = "", title: str = "") -> bool:
        return self.capture_decision(app, exe, title) == "allow"

    def set_capture_consent(self, app: str, decision: str) -> None:
        if decision not in ("allow", "deny", "ask"):
            raise ValueError("decision must be 'allow', 'deny' or 'ask'")
        norm = _norm_app(app)
        if not norm:
            raise ValueError("app must not be empty")
        for lst in (self.capture_allow, self.capture_deny, self.capture_ask):
            while norm in lst:
                lst.remove(norm)
        {"allow": self.capture_allow, "deny": self.capture_deny,
         "ask": self.capture_ask}[decision].append(norm)

    def remove_capture_consent(self, app: str) -> bool:
        norm = _norm_app(app)
        removed = False
        for lst in (self.capture_allow, self.capture_deny, self.capture_ask):
            while norm in lst:
                lst.remove(norm)
                removed = True
        return removed

    # -- redaction ---------------------------------------------------------
    def redact(self, text: str) -> str:
        """Redact unless the user explicitly turned redaction off."""
        return redact_text(text) if self.should_redact else (text or "")

    def scrub(self, value: Any) -> Any:
        """Recursively redact strings / secret-named keys in a structure."""
        return _scrub_value(value) if self.should_redact else value

    # -- data flow ---------------------------------------------------------
    def record_data_flow(
        self,
        provider: str,
        purpose: str,
        modality: str,
        byte_count: int = 0,
        app: str = "",
        base_url: Optional[str] = None,
    ) -> dict[str, Any]:
        """Gate + record one outbound flow.  Raises in local-only violations."""
        self.assert_provider_allowed(provider, base_url)
        return self.ledger.record(provider, purpose, modality, byte_count, app,
                                  base_url=base_url)

    def summary(self) -> dict[str, Any]:
        return self.ledger.summary()

    def dashboard_model(self) -> dict[str, Any]:
        """Plain dict a settings/privacy UI can render directly."""
        summary = self.ledger.summary()
        cloud = sorted(
            name for name, row in summary["by_provider"].items() if not row["local"]
        )
        warnings: list[str] = []
        if self.local_only and cloud:
            warnings.append(
                "Cloud providers appear in the ledger from before local-only was enabled: "
                + ", ".join(cloud)
            )
        if not self.should_redact:
            warnings.append("Redaction is off; secrets/PII may be logged or sent verbatim.")
        if self.default_capture == "allow":
            warnings.append("Screen capture defaults to allow for apps without a rule.")
        return {
            "local_only": self.local_only,
            "should_redact": self.should_redact,
            "capture": {
                "allow": list(self.capture_allow),
                "deny": list(self.capture_deny),
                "ask": list(self.capture_ask),
                "default": self.default_capture,
            },
            "data_flow": summary,
            "cloud_providers_used": cloud,
            "warnings": warnings,
        }

    # -- persistence -------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "local_only": self.local_only,
            "should_redact": self.should_redact,
            "capture_allow": list(self.capture_allow),
            "capture_deny": list(self.capture_deny),
            "capture_ask": list(self.capture_ask),
            "default_capture": self.default_capture,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], ledger: Optional[DataFlowLedger] = None) -> "PrivacyCenter":
        return cls(
            local_only=bool(data.get("local_only", False)),
            should_redact=bool(data.get("should_redact", True)),
            capture_allow=list(data.get("capture_allow") or []),
            capture_deny=list(data.get("capture_deny") or []),
            capture_ask=list(data.get("capture_ask") or []),
            default_capture=str(data.get("default_capture") or "ask"),
            ledger=ledger or DataFlowLedger(),
        )

    def save(self, path: Path | str) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return p

    @classmethod
    def load(cls, path: Path | str, ledger: Optional[DataFlowLedger] = None) -> "PrivacyCenter":
        p = Path(path)
        if not p.exists():
            return cls(ledger=ledger or DataFlowLedger())
        return cls.from_dict(json.loads(p.read_text(encoding="utf-8")), ledger=ledger)
