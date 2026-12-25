"""Multi-provider REST vision clients for Zero Desktop AI.

Supports:
- Google Gemini (generateContent with inline base64 JPEG)
- NVIDIA Nemotron / NIM (OpenAI-compatible /chat/completions)
- OpenRouter (OpenAI-compatible /chat/completions)
- OpenAI / DeepSeek (OpenAI-compatible /chat/completions)
- Ollama Local (/api/chat)

Uses KeyPool rotation and HTTP 429 cooldown failover cleanly.
"""

from __future__ import annotations

import base64
from typing import Any, Callable

import httpx

from .config import AppConfig, NVIDIA_NIM_BASE_URL, split_provider
from .credentials import get_keys, key_pool, scrub_secret


def extract_gemini_text(payload: dict[str, Any]) -> str:
    cands = payload.get("candidates") or []
    if not cands:
        return ""
    parts = ((cands[0].get("content") or {}).get("parts")) or []
    return "\n".join(str(p.get("text", "")) for p in parts if p.get("text")).strip()


def extract_openai_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    content = msg.get("content", "")
    if isinstance(content, list):
        return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict)).strip()
    return str(content or "").strip()


def call_vision_provider(
    client: httpx.Client,
    provider_spec: str,
    system_prompt: str,
    user_prompt: str,
    img_jpeg: bytes,
    cfg: AppConfig,
    is_cancelled: Callable[[], bool],
    max_tokens: int = 512,
) -> tuple[str, str, int]:
    """Call a single provider across its encrypted key pool.

    Returns (raw_text, error_message, last_http_status).
    """
    vendor, model = split_provider(provider_spec)
    img_b64 = base64.b64encode(img_jpeg).decode("ascii") if img_jpeg else ""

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
        model_name = model or "gemini-3.5-flash-lite"
        keys = get_keys("gemini", mode=cfg.key_rotation_mode)
        if not keys:
            return "", "No Gemini API key configured. Add one in Settings → API Keys.", 401
        parts: list[dict[str, Any]] = [{"text": system_prompt + "\n\n" + user_prompt}]
        if img_b64:
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": img_b64}})
        last_err, last_status = "", 0
        for key_id, _, secret in keys:
            if is_cancelled():
                return "", "cancelled", 0
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            try:
                r = client.post(
                    url,
                    params={"key": secret},
                    json={
                        "contents": [{"parts": parts}],
                        "generationConfig": {
                            "temperature": 0.1,
                            "maxOutputTokens": max_tokens,
                            "responseMimeType": "application/json",
                        },
                    },
                    timeout=25.0,
                )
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
                last_err = f"Gemini HTTP {r.status_code}: {r.text[:160]}"
            except Exception as exc:
                last_err = scrub_secret(f"Gemini error: {exc}")
        return "", last_err or "All Gemini keys failed", last_status

    if vendor in ("nvidia", "openrouter", "openai", "deepseek"):
        base_map = {
            "nvidia": NVIDIA_NIM_BASE_URL,
            "openrouter": "https://openrouter.ai/api/v1",
            "openai": "https://api.openai.com/v1",
            "deepseek": "https://api.deepseek.com/v1",
        }
        keys = get_keys(vendor, mode=cfg.key_rotation_mode)
        if not keys:
            return "", f"No {vendor} API key configured. Add one in Settings → API Keys.", 401
        content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        if img_b64:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}})
        url = f"{base_map[vendor]}/chat/completions"
        last_err, last_status = "", 0
        for key_id, _, secret in keys:
            if is_cancelled():
                return "", "cancelled", 0
            headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
            if vendor == "openrouter":
                headers["HTTP-Referer"] = "https://askzero.vercel.app"
                headers["X-Title"] = "Zero Desktop AI"
            try:
                r = client.post(
                    url,
                    headers=headers,
                    json={
                        "model": model,
                        "temperature": 0.1,
                        "max_tokens": max_tokens,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": content},
                        ],
                    },
                    timeout=28.0,
                )
                last_status = r.status_code
                if r.status_code == 200:
                    if key_id != "env":
                        key_pool.record_success(vendor, key_id)
                    return extract_openai_text(r.json()), "", 200
                if r.status_code == 429:
                    if key_id != "env":
                        key_pool.record_rate_limit(vendor, key_id, cooldown_s=90)
                    last_err = f"HTTP 429 rate limit on {vendor} key"
                    continue
                if r.status_code in (401, 403):
                    if key_id != "env":
                        key_pool.record_invalid(vendor, key_id)
                    last_err = f"HTTP {r.status_code} invalid {vendor} key"
                    continue
                last_err = f"{vendor} HTTP {r.status_code}: {r.text[:160]}"
            except Exception as exc:
                last_err = scrub_secret(f"{vendor} error: {exc}")
        return "", last_err or f"All {vendor} keys failed", last_status

    return "", f"Unsupported provider: {provider_spec}", 0
