"""Persistent user configuration, free-tier presets, macros, and history storage."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CONFIG_DIR = Path.home() / ".zero-ai"
CONFIG_FILE = CONFIG_DIR / "config.json"
HISTORY_FILE = CONFIG_DIR / "history.jsonl"
QUOTA_FILE = CONFIG_DIR / "quota.json"
APP_NOTES_FILE = CONFIG_DIR / "app-notes.json"
CALIBRATION_FILE = CONFIG_DIR / "calibration.json"

# Curated model presets. "free": True means zero-cost tier exists.
MODEL_PRESETS: list[dict[str, Any]] = [
    {
        "id": "gemini:gemini-3.1-flash-lite",
        "label": "Gemini 3.1 Flash-Lite (Free Tier · Fastest ~0.8s / Recommended)",
        "vendor": "gemini",
        "env_var": "GEMINI_API_KEY",
        "free": True,
        "rpm": 15,
        "rpd": 500,
        "notes": "Verified HTTP 200 · ~0.8s warm Vision (~4.9x faster than 3.5 Flash-Lite).",
    },
    {
        "id": "gemini:gemini-3.5-flash-lite",
        "label": "Gemini 3.5 Flash-Lite (Free Tier · Newer / Backup)",
        "vendor": "gemini",
        "env_var": "GEMINI_API_KEY",
        "free": True,
        "rpm": 15,
        "rpd": 500,
        "notes": "Verified HTTP 200 backup model (~3.9–5.5s on REST).",
    },
    {
        "id": "gemini:gemini-flash-lite-latest",
        "label": "Gemini Flash-Lite Latest (Free Tier · Auto-Updated)",
        "vendor": "gemini",
        "env_var": "GEMINI_API_KEY",
        "free": True,
        "rpm": 15,
        "rpd": 500,
        "notes": "Points automatically to Google's latest Flash-Lite.",
    },
    {
        "id": "gemini:gemini-3.5-flash",
        "label": "Gemini 3.5 Flash (Free Tier · Deeper Reasoning)",
        "vendor": "gemini",
        "env_var": "GEMINI_API_KEY",
        "free": True,
        "rpm": 10,
        "rpd": 250,
        "notes": "Slower than Flash-Lite but stronger multi-step reasoning.",
    },
    {
        "id": "nvidia:nvidia/llama-3.1-nemotron-nano-vl-8b-v1",
        "label": "NVIDIA Nemotron Nano VL 8B (Free Credits · build.nvidia.com)",
        "vendor": "nvidia",
        "env_var": "NVIDIA_API_KEY",
        "free": True,
        "rpm": 30,
        "rpd": 1000,
        "notes": "NVIDIA NIM free API key from build.nvidia.com (OpenAI-compatible).",
    },
    {
        "id": "nvidia:nvidia/nemotron-nano-12b-v2-vl",
        "label": "NVIDIA Nemotron Nano 12B v2 VL (Free Credits · Vision)",
        "vendor": "nvidia",
        "env_var": "NVIDIA_API_KEY",
        "free": True,
        "rpm": 30,
        "rpd": 1000,
        "notes": "Strong vision reasoning model via NVIDIA NIM.",
    },
    {
        "id": "nvidia:nvidia/nemotron-3-super-120b-a12b",
        "label": "NVIDIA Nemotron 3 Super 120B (Free Credits · Text/Fast)",
        "vendor": "nvidia",
        "env_var": "NVIDIA_API_KEY",
        "free": True,
        "rpm": 30,
        "rpd": 1000,
        "notes": "Fast high-quality text reasoning via NVIDIA NIM.",
    },
    {
        "id": "openrouter:openrouter/free",
        "label": "OpenRouter Auto Free Vision (openrouter/free)",
        "vendor": "openrouter",
        "env_var": "OPENROUTER_API_KEY",
        "free": True,
        "rpm": 20,
        "rpd": 50,
        "notes": "Auto-routes to an available free vision model. May log prompts.",
    },
    {
        "id": "openrouter:google/gemma-4-31b-it:free",
        "label": "Gemma 4 31B VL via OpenRouter (Free)",
        "vendor": "openrouter",
        "env_var": "OPENROUTER_API_KEY",
        "free": True,
        "rpm": 20,
        "rpd": 50,
        "notes": "Strong open vision model on OpenRouter free tier.",
    },
    {
        "id": "openrouter:nvidia/nemotron-3.5-super-vl:free",
        "label": "Nemotron 3.5 Super VL via OpenRouter (Free)",
        "vendor": "openrouter",
        "env_var": "OPENROUTER_API_KEY",
        "free": True,
        "rpm": 20,
        "rpd": 50,
        "notes": "Large-context open vision model on OpenRouter free tier.",
    },
    {
        "id": "fake:demo",
        "label": "Demo (Offline · No API Key · Dry-Run Only)",
        "vendor": "fake",
        "env_var": "",
        "free": True,
        "rpm": 999,
        "rpd": 99999,
        "notes": "Scripted offline test model. Never sends data over the network.",
    },
    {
        "id": "ollama:qwen2.5vl:7b",
        "label": "Ollama Local (qwen2.5vl:7b · 127.0.0.1:11434)",
        "vendor": "ollama",
        "env_var": "",
        "free": True,
        "rpm": 999,
        "rpd": 99999,
        "notes": "100% private & offline via Ollama API.",
    },
    {
        "id": "lmstudio:local-model",
        "label": "LM Studio Local (OpenAI-compat · 127.0.0.1:1234/v1)",
        "vendor": "lmstudio",
        "env_var": "",
        "free": True,
        "rpm": 999,
        "rpd": 99999,
        "notes": "Works out of the box with LM Studio local server (no API key required).",
    },
    {
        "id": "custom:local-model",
        "label": "Custom OpenAI-Compatible API (vLLM / llama.cpp / custom URL)",
        "vendor": "custom",
        "env_var": "CUSTOM_API_KEY",
        "free": True,
        "rpm": 999,
        "rpd": 99999,
        "notes": "Set Custom LLM Base URL in Settings → Models & $0.",
    },
    {
        "id": "openrouter:anthropic/claude-haiku-5.5",
        "label": "Claude Haiku 5.5 via OpenRouter (Paid)",
        "vendor": "openrouter",
        "env_var": "OPENROUTER_API_KEY",
        "free": False,
        "rpm": 60,
        "rpd": 10000,
        "notes": "Paid model — blocked when Strictly Free Mode is ON.",
    },
    {
        "id": "openai:gpt-6-luna",
        "label": "OpenAI GPT-6 Luna (Paid)",
        "vendor": "openai",
        "env_var": "OPENAI_API_KEY",
        "free": False,
        "rpm": 60,
        "rpd": 10000,
        "notes": "Paid model — blocked when Strictly Free Mode is ON.",
    },
    {
        "id": "anthropic:claude-sonnet-4-5",
        "label": "Anthropic Claude Sonnet (Paid)",
        "vendor": "anthropic",
        "env_var": "ANTHROPIC_API_KEY",
        "free": False,
        "rpm": 60,
        "rpd": 10000,
        "notes": "Paid model — blocked when Strictly Free Mode is ON.",
    },
]

VENDOR_ENV_MAP: dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "custom": "CUSTOM_API_KEY",
    "lmstudio": "",
    "ollama": "",
    "fake": "",
}

VENDOR_DISPLAY_NAMES: dict[str, str] = {
    "gemini": "Google Gemini",
    "openrouter": "OpenRouter",
    "nvidia": "NVIDIA Nemotron",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "deepseek": "DeepSeek",
    "custom": "Custom OpenAI-Compat",
    "lmstudio": "LM Studio (Local)",
    "ollama": "Ollama (Local)",
    "fake": "Offline Demo",
}

NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"

DEFAULT_MACROS: list[dict[str, str]] = [
    {"name": "Scroll Down", "text": "scroll down", "mode": "dry-run", "icon": "↓"},
    {"name": "Next Tab", "text": "next tab", "mode": "background", "icon": "⇥"},
    {"name": "Zoom In", "text": "zoom in", "mode": "background", "icon": "+"},
    {"name": "Explain Screen", "text": "Explain what is currently on my screen briefly", "mode": "guide", "icon": "?"},
]


def split_provider(spec: str) -> tuple[str, str]:
    vendor, _, model = (spec or "").partition(":")
    return vendor.strip().lower(), model.strip()


def is_free_model_spec(spec: str) -> bool:
    vendor, model = split_provider(spec)
    if vendor in ("fake", "ollama", "lmstudio", "vllm", "local", "nvidia", "custom"):
        return True
    if vendor == "openrouter" and (model == "openrouter/free" or model.endswith(":free")):
        return True
    if vendor == "gemini" and ("flash" in model.lower() or "lite" in model.lower() or model.startswith("gemma")):
        return True
    for preset in MODEL_PRESETS:
        if preset["id"] == spec:
            return bool(preset["free"])
    return False


def preset_for(spec: str) -> dict[str, Any] | None:
    for preset in MODEL_PRESETS:
        if preset["id"] == spec:
            return preset
    return None


@dataclass
class AppConfig:
    # Model & $0 guard
    provider: str = "fake:demo"
    fallback_provider: str = "openrouter:openrouter/free"
    custom_llm_base_url: str = ""  # OpenAI-compat URL for LM Studio / vLLM / llama.cpp (e.g. http://127.0.0.1:1234/v1)
    decider: str = "local"
    strictly_free_mode: bool = True
    auto_fallback_on_429: bool = True
    key_rotation_mode: str = "failover"  # failover | round-robin
    fast_mode: bool = True  # jiwa-style warm C# UIA + aim() snapping + compact JSON + no redundant zoom/OCR
    zoom_refine_fallback: bool = False  # Only make 2nd HTTP 3x zoom call when explicitly enabled

    # Mode & target
    mode: str = "drive"  # dry-run | background | drive | guide
    capture_scope: str = "screen"  # screen | window_roi | virtual | app (Private mode)
    auto_window_roi: bool = False  # Auto-crop to active window when <70% of monitor area
    target_app: str = ""
    allow_drive_mode: bool = True
    dry_run_ghost_preview: bool = True

    # Browser & Visual Intelligence
    cdp_enabled: bool = True  # Opt-in loopback Chrome/Edge CDP bridge (127.0.0.1:9222)
    cdp_port: int = 9222
    enable_icon_matching: bool = True  # Pure-Pillow icon/template & unlabeled button detection

    # Safety & Privacy
    autonomous_mode: bool = True  # Ordinary actions act instantly; sensitive actions still confirm
    confirmations: bool = True  # Confirm send/delete/pay/upload/run/agree even in autonomous mode
    blackout_password_managers: bool = True
    redact_pii_in_ocr: bool = True  # Mask emails & phone numbers in OCR before cloud upload (default on)
    local_only_mode: bool = False  # Hard gate: no cloud providers for screenshot/audio/text
    capture_consent_mode: str = "ask"  # ask | allow | deny for per-app screen capture consent
    capture_allowed_apps: list[str] = field(default_factory=list)
    capture_denied_apps: list[str] = field(default_factory=list)
    data_flow_logging: bool = True  # Record which provider received screenshot/audio/text
    audit_logging: bool = True  # Secret-scrubbed JSONL audit timeline of policy decisions/actions
    mcp_write_policy: str = "confirm"  # confirm | deny | allow for MCP write tools
    policy_overrides: dict[str, str] = field(default_factory=dict)  # effect -> allow|confirm|deny
    memory_enabled: bool = True  # User-controlled approved preferences + searchable task history
    teach_mode_enabled: bool = True  # Semantic workflow recording/replay + signed skills
    # Live guide/control bundle (barge-in, guide, dry-run, touch-pause, standing rules)
    barge_in_enabled: bool = True  # Interrupt/redirect/queue a running task by voice/text
    touch_pause_enabled: bool = True  # User mouse/keyboard grab pauses the agent instantly
    guide_mode_enabled: bool = True  # Point/annotate without clicking ("where is X?")
    standing_rules_enabled: bool = True  # Learn allow-rules from approvals (never critical effects)
    learn_from_approval_opt_in: bool = False  # Explicit opt-in required to learn sensitive effects
    # Skydive-style live desktop feed (OFF by default; explicit opt-in only)
    live_feed_enabled: bool = False
    live_feed_mode: str = "keyframe"  # keyframe | realtime | off (realtime needs a streaming provider)
    live_feed_fps_cap: float = 2.0  # max keyframes/sec sent (adaptive: slower when static)
    live_feed_max_minutes: int = 30  # hard auto-stop for a live session
    live_feed_frame_budget: int = 600  # hard cap on keyframes sent per session
    update_check_opt_in: bool = False  # Opt-in GitHub Releases update checks (never auto-install)
    update_channel: str = "stable"  # stable | prerelease
    crash_diagnostics_opt_in: bool = False  # Opt-in redacted diagnostics bundles
    blocked_apps: list[str] = field(default_factory=list)  # Hands-off exe/title substrings
    privacy_accepted_for: list[str] = field(default_factory=list)
    pointer_tolerance: str = "normal"  # normal | assistive
    pointer_offset_x: int = 0  # Fine-tune calibration offset (physical px)
    pointer_offset_y: int = 0  # Fine-tune calibration offset (physical px)
    native_frame_capture: bool = False  # 1:1 native screen capture (sharpest pointer accuracy)
    app_notes_enabled: bool = True
    confirm_timeout_s: int = 30

    # Voice & Audio
    always_listening: bool = False
    wake_word: str = ""  # Optional; empty = act on every spoken command
    stt_backend: str = "windows-local"  # windows-local | whisper-local | gemini | off
    custom_asr_url: str = "http://127.0.0.1:8178/v1"  # OpenAI-compat /audio/transcriptions server for any language
    vad_silence_s: float = 0.42  # Faster jiwa/rag_voice_ai_agent-style turn cutoff (was 0.70s)
    stt_language: str = "en-IN"  # en-IN / hinglish / en-US / hi-IN / any ISO code
    hinglish_mode: bool = True  # Understand Indian English & code-mixed Hinglish commands
    speak_replies: bool = False
    use_neural_tts: bool = True  # Free Microsoft Edge neural voices (SAPI fallback)
    neural_voice: str = "en-US-AriaNeural"
    tts_rate: int = 1  # -10..10
    talk_hotkey: str = "Ctrl+Space"
    toggle_popover_hotkey: str = "Ctrl+Shift+Space"

    # Appearance & UX
    theme: str = "dark"  # dark | light
    speed_mode: str = "balanced"  # eco | balanced | turbo
    dual_routing: bool = True  # Fast (Flash-Lite) vs Reasoning (Nemotron 120B / Flash)
    verify_actions: bool = True  # Before/after visual diff verification loop
    exclude_hud_from_capture: bool = True  # WDA_EXCLUDEFROMCAPTURE
    show_companion: bool = True
    show_mini_dock: bool = True
    show_captions: bool = True
    show_action_timeline: bool = True
    remote_enabled: bool = False
    remote_port: int = 8778
    auto_start_brain: bool = True
    brain_port: int = 8765
    frame_max_width: int = 1280  # Lower = faster & fewer free-tier tokens!
    frame_fps: float = 1.5
    jpeg_quality: int = 72
    auto_start_windows: bool = False
    onboarding_done: bool = False

    # User macros
    macros: list[dict[str, str]] = field(default_factory=lambda: [dict(m) for m in DEFAULT_MACROS])

    # Custom brain path override
    brain_cmd_path: str = ""

    def validate_strict_free(self) -> tuple[bool, str]:
        if not self.strictly_free_mode:
            return True, ""
        if not is_free_model_spec(self.provider):
            return False, f"Strictly Free Mode blocked paid model '{self.provider}'."
        if self.decider != "local" and not is_free_model_spec(self.decider.removeprefix("structured:")):
            return False, f"Strictly Free Mode blocked paid decider '{self.decider}'."
        return True, ""

    def effective_decider(self) -> str:
        if self.strictly_free_mode and self.decider != "local":
            if not is_free_model_spec(self.decider.removeprefix("structured:")):
                return "local"
        return self.decider

    def effective_stt_spec(self) -> str:
        """Select the active STT backend identifier."""
        if self.stt_backend == "gemini":
            return "gemini:gemini-3.1-flash-lite"
        return "whisper-local"

    def save(self, path: Path = CONFIG_FILE) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> AppConfig:
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return cls()
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in valid_fields}
        cfg = cls(**filtered)
        if not cfg.macros:
            cfg.macros = [dict(m) for m in DEFAULT_MACROS]
        return cfg


def is_window_blocked(exe: str, title: str, blocked_apps: list[str]) -> bool:
    """Return True if exe or window title matches any user-configured hands-off pattern."""
    if not blocked_apps:
        return False
    exe_low = (exe or "").strip().lower()
    title_low = (title or "").strip().lower()
    for raw in blocked_apps:
        pat = (raw or "").strip().lower()
        if not pat:
            continue
        if pat in exe_low or pat in title_low:
            return True
    return False


def append_history(entry: dict[str, Any], path: Path = HISTORY_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": time.time(), **entry}
    # Never log typed secrets
    text = str(record.get("text", ""))
    if text.lower().startswith("type ") and len(text) > 5:
        record["text"] = f"type [{len(text) - 5} chars redacted]"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_history(limit: int = 100, path: Path = HISTORY_FILE) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    items: list[dict[str, Any]] = []
    for line in reversed(lines[-limit:]):
        try:
            items.append(json.loads(line))
        except Exception:
            continue
    return items


def load_app_notes(path: Path = APP_NOTES_FILE) -> dict[str, list[str]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_app_notes(notes: dict[str, list[str]], path: Path = APP_NOTES_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned: dict[str, list[str]] = {}
    for app, lines in list(notes.items())[:10]:
        vals = [str(x).strip()[:240] for x in lines if str(x).strip()][:5]
        if app.strip() and vals:
            cleaned[app.strip()] = vals
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cleaned, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_calibration_profiles(path: Path = CALIBRATION_FILE) -> dict[str, tuple[int, int]]:
    """Per-app pointer offset profiles: {'chrome.exe': (ox, oy), ...}."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        out: dict[str, tuple[int, int]] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, (list, tuple)) and len(v) == 2:
                    out[str(k).lower()] = (int(v[0]), int(v[1]))
        return out
    except Exception:
        return {}


def save_calibration_profile(app_exe: str, offset_x: int, offset_y: int, path: Path = CALIBRATION_FILE) -> None:
    if not app_exe:
        return
    profiles = load_calibration_profiles(path)
    profiles[app_exe.strip().lower()] = (int(offset_x), int(offset_y))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: [v[0], v[1]] for k, v in profiles.items()}, indent=2), encoding="utf-8")
    os.replace(tmp, path)
