"""Multi-provider REST vision clients for Zero Desktop AI.

Supports:
- Google Gemini (generateContent + native desktop tool-calling)
- NVIDIA Nemotron / NIM (OpenAI-compatible /chat/completions)
- Groq (OpenAI-compatible /chat/completions, free tier, vision)
- OpenAI / DeepSeek (OpenAI-compatible /chat/completions)
- Ollama Local (/api/chat)
- LM Studio Local (http://127.0.0.1:1234/v1/chat/completions)
- Custom OpenAI-Compatible API (vLLM / llama.cpp / custom base URL, optional API key)

Uses KeyPool rotation and HTTP 429 cooldown failover cleanly.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Callable, Optional

import httpx

from .config import GROQ_BASE_URL, AppConfig, NVIDIA_NIM_BASE_URL, split_provider
from .credentials import get_keys, key_pool, scrub_secret

# Native structured desktop tool declaration (jiwa-style single-turn batching + target snapping + effect safety)
DESKTOP_TOOL_ACTIONS = [
    "click", "double", "right_click", "move", "scroll", "drag",
    "type", "press", "open", "point", "highlight", "circle", "arrow", "answer", "wait", "done",
]
DESKTOP_TOOL_EFFECTS = ["none", "send", "delete", "pay", "run", "upload", "agree"]

DESKTOP_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["steps"],
    "properties": {
        "say": {"type": "string", "description": "Optional short reply to the user."},
        "done": {"type": "boolean", "description": "True when the user's request is complete."},
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": 5,
            "items": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": DESKTOP_TOOL_ACTIONS},
                    "x": {"type": "integer", "minimum": 0, "maximum": 1000},
                    "y": {"type": "integer", "minimum": 0, "maximum": 1000},
                    "x2": {"type": "integer", "minimum": 0, "maximum": 1000},
                    "y2": {"type": "integer", "minimum": 0, "maximum": 1000},
                    "dx": {"type": "integer"},
                    "dy": {"type": "integer"},
                    "target": {"type": "string", "description": "Exact visible label of the control to click (enables local 0-API snapping!)."},
                    "text": {"type": "string", "description": "Text to type, hotkey combo, app/drive to open, or answer text."},
                    "effect": {"type": "string", "enum": DESKTOP_TOOL_EFFECTS},
                },
            },
        },
    },
}


def extract_gemini_text(payload: dict[str, Any]) -> str:
    cands = payload.get("candidates") or []
    if not cands:
        return ""
    parts = ((cands[0].get("content") or {}).get("parts")) or []
    for p in parts:
        fc = p.get("functionCall")
        if isinstance(fc, dict) and fc.get("name") == "desktop":
            return json.dumps(fc.get("args") or {})
    return "\n".join(str(p.get("text", "")) for p in parts if p.get("text")).strip()


def extract_openai_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    tcs = msg.get("tool_calls") or []
    for tc in tcs:
        fn = (tc or {}).get("function") or {}
        if fn.get("name") == "desktop" and fn.get("arguments"):
            return str(fn["arguments"])
    content = msg.get("content", "")
    if isinstance(content, list):
        return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict)).strip()
    return str(content or "").strip()


def _resolve_openai_base(vendor: str, cfg: AppConfig) -> Optional[str]:
    if vendor == "nvidia":
        return NVIDIA_NIM_BASE_URL
    if vendor == "groq":
        return GROQ_BASE_URL
    if vendor == "openai":
        return "https://api.openai.com/v1"
    if vendor == "deepseek":
        return "https://api.deepseek.com/v1"
    if vendor == "lmstudio":
        return (cfg.custom_llm_base_url or "http://127.0.0.1:1234/v1").rstrip("/")
    if vendor in ("custom", "vllm", "local"):
        base = (cfg.custom_llm_base_url or "").strip().rstrip("/")
        return base if base else None
    return None


_NO_THINKING_MODELS: set[str] = set()


def _gemini_thinking_config(model_name: str) -> Optional[dict[str, Any]]:
    """Return minimal-latency thinkingConfig for Gemini 2.5 (budget=0) or 3+ (level=MINIMAL)."""
    low = (model_name or "").lower()
    if low in _NO_THINKING_MODELS:
        return None
    if "gemini-3" in low:
        return {"thinkingLevel": "MINIMAL"}
    if "gemini-2.5" in low:
        return {"thinkingBudget": 0}
    return None


def call_vision_provider(
    client: httpx.Client,
    provider_spec: str,
    system_prompt: str,
    user_prompt: str,
    img_jpeg: bytes,
    cfg: AppConfig,
    is_cancelled: Callable[[], bool],
    max_tokens: int = 512,
    use_tools: bool = False,
    timeout_s: Optional[float] = None,
) -> tuple[str, str, int]:
    """Call a single provider across its encrypted key pool (optional native desktop tool-calling).

    Returns (raw_text_or_tool_json, error_message, last_http_status).
    """
    vendor, model = split_provider(provider_spec)
    # Privacy hard gate: local-only mode blocks every cloud provider, and a
    # "custom" endpoint only counts as local when it is on loopback/LAN-localhost.
    if getattr(cfg, "local_only_mode", False):
        _base = (cfg.custom_llm_base_url or "").lower()
        _custom_local = any(h in _base for h in ("127.0.0.1", "localhost", "[::1]"))
        _is_local = vendor in ("ollama", "lmstudio", "fake", "local") or (
            vendor in ("custom", "vllm") and _custom_local
        )
        if not _is_local:
            return "", (
                f"Local-only mode blocked cloud provider '{provider_spec}'. "
                "Switch to Ollama/LM Studio/a localhost custom endpoint or disable local-only mode."
            ), 0
    img_b64 = base64.b64encode(img_jpeg).decode("ascii") if img_jpeg else ""

    # Data-flow ledger: metadata only (provider/modality/bytes), never payloads.
    if getattr(cfg, "data_flow_logging", True):
        try:
            from .config import CONFIG_DIR
            from .privacy import DataFlowLedger

            DataFlowLedger(CONFIG_DIR / "data-flow.jsonl").record(
                provider_spec, "vision", "screenshot" if img_jpeg else "text",
                len(img_jpeg or b"") + len(user_prompt or ""),
                base_url=cfg.custom_llm_base_url or None,
            )
        except Exception:
            pass

    if vendor == "ollama":
        url = "http://127.0.0.1:11434/api/chat"
        user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
        if img_b64:
            user_msg["images"] = [img_b64]
        try:
            r = client.post(
                url,
                json={
                    "model": model or "qwen2.5vl:7b",
                    "stream": False,
                    "format": "json",
                    "messages": [{"role": "system", "content": system_prompt}, user_msg],
                },
                timeout=60.0,
            )
            if r.status_code != 200:
                return "", f"Ollama HTTP {r.status_code}: {r.text[:160]}", r.status_code
            return ((r.json().get("message") or {}).get("content")) or "", "", 200
        except Exception as exc:
            return "", scrub_secret(f"Ollama error: {exc}"), 0

    if vendor == "gemini":
        model_name = model or "gemini-3.1-flash-lite"
        keys = get_keys("gemini", mode=cfg.key_rotation_mode)
        if not keys:
            return "", "No Gemini API key configured. Add one in Settings → API Keys.", 401
        parts: list[dict[str, Any]] = [{"text": user_prompt}]
        if img_b64:
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": img_b64}})
        last_err, last_status = "", 0
        think_cfg = _gemini_thinking_config(model_name)
        # timeout_s is a TOTAL budget across all keys, not per key — else
        # 3 keys x 6.5s blows past the engine hedge window and a healthy
        # key #2/#3 never gets reached before fallback fires.
        _deadline = time.monotonic() + timeout_s if timeout_s else None
        for key_id, _, secret in keys:
            if _deadline is not None and time.monotonic() >= _deadline:
                last_err = last_err or "Gemini budget exhausted across keys"
                break
            if is_cancelled():
                return "", "cancelled", 0
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            gen_cfg: dict[str, Any] = {
                "temperature": 0.1,
                "maxOutputTokens": max_tokens,
            }
            if think_cfg is not None:
                gen_cfg["thinkingConfig"] = think_cfg
            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"parts": parts}],
                "generationConfig": gen_cfg,
            }
            if use_tools:
                body["tools"] = [{"functionDeclarations": [{
                    "name": "desktop",
                    "description": "Execute 1-5 ordered desktop actions. Always supply 'target' label when clicking a named control.",
                    "parameters": DESKTOP_TOOL_SCHEMA,
                }]}]
                body["toolConfig"] = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["desktop"]}}
            else:
                body["generationConfig"]["responseMimeType"] = "application/json"
            try:
                _t = max(1.0, _deadline - time.monotonic()) if _deadline else 25.0
                r = client.post(url, params={"key": secret}, json=body, timeout=_t)
                last_status = r.status_code
                if r.status_code == 200:
                    if key_id != "env":
                        key_pool.record_success("gemini", key_id)
                    return extract_gemini_text(r.json()), "", 200
                if r.status_code == 429:
                    if key_id != "env":
                        key_pool.record_rate_limit("gemini", key_id, cooldown_s=90)
                    last_err = "HTTP 429 rate limit on Gemini key"
                    continue
                if r.status_code in (401, 403):
                    if key_id != "env":
                        key_pool.record_invalid("gemini", key_id)
                    last_err = f"HTTP {r.status_code} invalid Gemini key"
                    continue
                if r.status_code == 400:
                    err_low = (r.text or "").lower()
                    if think_cfg is not None and "thinking" in err_low:
                        _NO_THINKING_MODELS.add(model_name.lower())
                        return call_vision_provider(
                            client, provider_spec, system_prompt, user_prompt, img_jpeg,
                            cfg, is_cancelled, max_tokens=max_tokens, use_tools=use_tools,
                        )
                    if use_tools:
                        # Retry cleanly without toolConfig on older models that reject function calling
                        return call_vision_provider(
                            client, provider_spec, system_prompt, user_prompt, img_jpeg,
                            cfg, is_cancelled, max_tokens=max_tokens, use_tools=False,
                        )
                last_err = f"Gemini HTTP {r.status_code}: {r.text[:160]}"
            except Exception as exc:
                last_err = scrub_secret(f"Gemini error: {exc}")
        return "", last_err or "All Gemini keys failed", last_status

    base = _resolve_openai_base(vendor, cfg)
    if base is not None:
        is_local = vendor in ("lmstudio", "custom", "vllm", "local")
        keys = get_keys(vendor, mode=cfg.key_rotation_mode)
        if not keys and is_local:
            keys = [("local", "local", "not-needed")]
        if not keys:
            return "", f"No {vendor} API key configured. Add one in Settings → API Keys.", 401
        content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        if img_b64:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}})
        url = f"{base}/chat/completions"
        last_err, last_status = "", 0
        _deadline = time.monotonic() + timeout_s if timeout_s else None
        for key_id, _, secret in keys:
            if is_cancelled():
                return "", "cancelled", 0
            if _deadline is not None and time.monotonic() >= _deadline:
                last_err = last_err or f"{vendor} budget exhausted across keys"
                break
            headers = {"Content-Type": "application/json"}
            if secret and secret != "not-needed":
                headers["Authorization"] = f"Bearer {secret}"
            body: dict[str, Any] = {
                "model": model or "local-model",
                "temperature": 0.1,
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
            }
            if use_tools and not is_local:
                body["tools"] = [{
                    "type": "function",
                    "function": {
                        "name": "desktop",
                        "description": "Execute 1-5 ordered desktop actions. Always supply 'target' label when clicking a named control.",
                        "parameters": DESKTOP_TOOL_SCHEMA,
                    },
                }]
                body["tool_choice"] = {"type": "function", "function": {"name": "desktop"}}
            try:
                req_timeout = (max(1.0, _deadline - time.monotonic()) if _deadline
                               else (45.0 if is_local else 28.0))
                r = client.post(url, headers=headers, json=body, timeout=req_timeout)
                last_status = r.status_code
                if r.status_code == 200:
                    if key_id not in ("env", "local"):
                        key_pool.record_success(vendor, key_id)
                    return extract_openai_text(r.json()), "", 200
                if r.status_code == 429:
                    if key_id not in ("env", "local"):
                        key_pool.record_rate_limit(vendor, key_id, cooldown_s=90)
                    last_err = f"HTTP 429 rate limit on {vendor} key"
                    continue
                if r.status_code in (401, 403):
                    if key_id not in ("env", "local"):
                        key_pool.record_invalid(vendor, key_id)
                    last_err = f"HTTP {r.status_code} invalid {vendor} key"
                    continue
                if r.status_code in (400, 422) and use_tools:
                    return call_vision_provider(
                        client, provider_spec, system_prompt, user_prompt, img_jpeg,
                        cfg, is_cancelled, max_tokens=max_tokens, use_tools=False,
                    )
                last_err = f"{vendor} HTTP {r.status_code}: {r.text[:160]}"
            except Exception as exc:
                last_err = scrub_secret(f"{vendor} error: {exc}")
        return "", last_err or f"All {vendor} keys failed", last_status

    if vendor in ("custom", "vllm", "local"):
        return "", "Set Custom LLM Base URL in Settings → Models & $0 (e.g. http://127.0.0.1:1234/v1).", 0
    return "", f"Unsupported provider: {provider_spec}", 0


def stream_openai_text(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    on_delta: Callable[[str], None],
    is_cancelled: Callable[[], bool],
    max_tokens: int = 400,
) -> tuple[str, str]:
    """SSE token streaming for OpenAI-compatible endpoints (jiwa chat-stream.js pattern)."""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key and api_key != "not-needed":
        headers["Authorization"] = f"Bearer {api_key}"
    full: list[str] = []
    try:
        with client.stream(
            "POST", url, headers=headers,
            json={"model": model, "stream": True, "max_tokens": max_tokens, "messages": messages},
            timeout=30.0,
        ) as resp:
            if resp.status_code != 200:
                return "", f"Stream HTTP {resp.status_code}"
            for line in resp.iter_lines():
                if is_cancelled():
                    return "".join(full), "cancelled"
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                    delta = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                    if delta:
                        full.append(delta)
                        on_delta(delta)
                except Exception:
                    continue
        return "".join(full), ""
    except Exception as exc:
        return "".join(full), scrub_secret(f"Stream error: {exc}")
