# Zero Desktop AI — Free OpenAI Skydive Alternative for Windows 11

[![Website](https://img.shields.io/badge/Live%20Site-askzero.vercel.app-38bdf8?style=flat-square)](https://askzero.vercel.app)
[![GitHub](https://img.shields.io/badge/GitHub-%40tasirm-6366f1?style=flat-square&logo=github)](https://github.com/tasirm/zero)
[![Version](https://img.shields.io/badge/Version-v1.4.0-34d399?style=flat-square)](https://github.com/tasirm/zero)
[![Platform](https://img.shields.io/badge/Platform-Windows%2011%20%2F%2010-0078D4?style=flat-square)](#quick-start)
[![Cost](https://img.shields.io/badge/Cost-%240%20Free%20Tier-34d399?style=flat-square)](#key-features)

**Zero v1.4.0** is a fast, open-source autonomous **AI voice & screen desktop agent for Windows 11 & 10** — built as a **$0 free-tier alternative to OpenAI Skydive** and a Windows-first alternative to **DeskDive**.

Crafted by **Tasir** ([@tasirm](https://github.com/tasirm)) · Live site: **[https://askzero.vercel.app](https://askzero.vercel.app)**

> *Standalone native Python engine with a warm compiled C# UIAutomationClient daemon — supports Gemini 3.1 Flash-Lite (`~0.8 s` Vision), Gemini Live WebSocket, NVIDIA Nemotron, OpenRouter, Ollama, LM Studio, and any custom OpenAI-compatible LLM or ASR API.*

---

## Real Measured Benchmarks (`v1.4.0`, Windows 11 PC)

| Stage / Command | Latency | Notes |
| --- | ---: | --- |
| **Close Chrome (`WM_CLOSE`)** | **`1.7–3.4 ms`** | 0-API local window control |
| **Open new tab (`Ctrl+T`)** | **`85 ms`** | 0-API local routing (`new_tab`) |
| **Bare URL / domain (`facebook.com`)** | **`~50–100 ms`** | 0-API local launch (`open_url` / `search_domain`) |
| **Minimize / maximize `<app>`** | **`<15 ms`** | 0-API `SW_MINIMIZE` / `SW_MAXIMIZE` (hyphen/space fuzzy) |
| **Minimize all + Desktop icon open** | **`715 ms`** | C# `SysListView32` scan (`84 ms` / 45 icons) + double-click |
| **Warm C# BFS UIA scan** | **`334 ms` (`49 el`)** | `13.3×` throughput vs Python COM (`2 el`) |
| **Local `aim()` click-snap** | **`18–74 µs`** | Replaces extra zoom-crop HTTP round-trips |
| **Warm offline WinRT OCR (`BMP`)** | **`51 ms`** | Prewarmed on startup · `0.0 ms` when UIA covers window |
| **Local SQLite FTS5 RAG query** | **`1.6 ms`** | Offline notes/PDF search with citation cards |
| **Gemini 3.1 Flash-Lite Vision (`896px q=55`)** | **`~807 ms`** | `4.9×` faster than `gemini-3.5-flash-lite` (`3.98 s`) |
| **Gemini Live WebSocket (`native-audio`)** | **`496 ms` setup / `645 ms` 1st chunk** | Persistent bidi WS with `outputAudioTranscription` |
| **Coordinate round-trip accuracy** | **`0.36 px` mean / `1.14 px` max** | Multi-monitor + mixed-DPI verified |

---

## Key Features

- **$0 Free-Tier Multi-Key Pools & Custom Local APIs** — Rotate encrypted keys across **Google Gemini** (`gemini-3.1-flash-lite` default + `thinkingLevel: "MINIMAL"`), **NVIDIA Nemotron (NIM)**, and **OpenRouter** with automatic `429` failover — or connect **Ollama**, **LM Studio**, **vLLM**, or any **custom OpenAI-compatible LLM / Whisper-compatible ASR URL** (for any language).
- **Warm C# BFS UIA Daemon + Local `aim()` Click-Snap** — Compiled .NET `UIAutomationClient` with `CacheRequest` scans browser tabs/toolbars first (BFS) and enumerates Desktop icons in **`84 ms`**. `aim()` snaps clicks to exact control centers in **`18–74 µs`** (with `ctypes` `WindowFromPoint` hit-testing in `86 µs`).
- **Desktop Minimize-All & Zero-API Instant Actions** — `"open Zero from desktop"` minimizes all apps cleanly (`Shell.Application().MinimizeAll()`), locates the exact Desktop icon (`SysListView32` + OCR fallback), and double-clicks it. Also supports bare URLs (`facebook.com`), `"search github.com for fastapi"`, `"minimize anti-gravity"`, `"close chrome"`, `"show me numbers"` numbered badges, Hinglish browser tab control, dialog buttons (`yes`/`ok`/`cancel`), and Explorer shortcuts.
- **6-Layer Screen Perception & Browser Precision** — Loopback Chromium **CDP DOM bridge** (with 30s closed-port negative cache), C# BFS UIA, Desktop icons, Taskbar, pure-Pillow **icon NCC matcher** (`6/6`), and prewarmed offline **`Windows.Media.Ocr` (`BMP`)**. Press **`Ctrl+Shift+M`** for the interactive Screen Map overlay or ask `"what is on my screen"`.
- **Offline Desktop RAG (SQLite FTS5)** — Say `"index folder <path>"` and `"search my notes for ..."` to query local docs/notes in **`1.6 ms`** with citation cards — zero cloud uploads.
- **Safety & Privacy Guardrails** — Intent negation parser, SHA-256 duplicate-action ledger, `SecureFocus` password-field typing block, local Gmail compose recipient verifier, `WDA_EXCLUDEFROMCAPTURE` HUD, password-manager blackout, OCR secret/Luhn/JWT/PII redaction, and `<screen_data trust="untrusted">` isolation.
- **Hinglish & Indian English Voice + Gemini Live** — Adaptive VAD (`0.42 s` cutoff), streaming partial captions, fixed **Gemini Live WebSocket** (`outputAudioTranscription` + `sessionResumption` + `contextWindowCompression` + `NON_BLOCKING` tools), local `windows-local`/Whisper ASR, and Edge Neural TTS.
- **MCP Server Included** — Connect Zero safely to Claude Code, Cursor, or Codex via stdio JSON-RPC (`python -m zero_app.zero_mcp`, including `zero_rag_search`; legacy alias `zero_app.igris_mcp` preserved).

---

## Trust, Workflows & Platform (Unreleased)

- **Unified Policy Engine** — One risk-tiered allow/confirm/deny decision API for voice, MCP, phone remote, routines and plugins. Sensitive actions (send/delete/pay/upload/run/agree) confirm **even in autonomous mode**; ordinary actions stay instant. Every decision lands in a secret-scrubbed audit timeline (`~/.zero-ai/audit.jsonl`).
- **Teach Mode 2.0** — Record a workflow once as semantic steps (app + role + element + intent, not just coordinates), replay it with ambiguity detection instead of guessing, and share it as a `.zero-skill` package with SHA-256 integrity and optional HMAC signing. **Find it in the app:** right-click the Zero tray icon → **Teach Mode…**, or Settings → **Teach Mode** tab, or just say/type *“teach mode kholo”*. There you can teach a skill (name + one command per line), preview what Zero understood, run it, and export/import `.zero-skill` files — **Import…** accepts many files at once or a whole `.zip` skill pack (duplicates are skipped and reported, never silently overwritten), and you can drag files onto the tab.
- **MCP Client + App Skills** — Zero can now *consume* MCP servers (GitHub/Gmail/Calendar/Notion templates included, opt-in, no bundled credentials) and route English/Hinglish requests to app skills, combining APIs with screen control. Write-like MCP tools are policy-gated.
- **Privacy Centre** — Local-only hard gate (cloud providers blocked), per-app capture consent, PII/secret redaction on by default, and a data-flow ledger showing which provider received each screenshot/audio/text (metadata only). Inspect it with `python -m zero_app.cli privacy`.
- **Memory Vault** — Approved preferences, searchable task history, and per-app notes you can inspect, export, or forget: `python -m zero_app.cli memory inspect|search|forget|export`.
- **Grounding v2** — Multi-signal element ranking (text/role/state/source/proximity), Hinglish label synonyms, scene dedup, indexed lookup, click verification with recovery, and adaptive capture ROI. Run `scripts/bench_grounding_v2.py` for accuracy@1, ambiguity/wrong-click rates, and p50/p95 latency — not just raw speed.
- **Distribution** — Fixed EXE release workflow, Inno Setup installer, Winget templates, opt-in update checks, first-run wizard, and opt-in redacted crash diagnostics. See `packaging/README.md` (code signing needs the maintainer's certificate).

## Live Guide & Control (Unreleased)

Borrowed from Skydive/Nūs/Freefall/DeskDive/Skyfall/Claude Duet, adapted to
Zero's local-first, Hinglish, policy-gated design:

- **Barge-in** — while Zero works, say *"ruko"* (stop), *"nahi, X karo"*
  (redirect), *"uske baad X"* (queue), *"pause karo"* / *"resume"*.
- **Guide mode** — *"where is the unmute button?"* / *"unmute button kahan
  hai"*: Zero points and circles it, never clicks; say *"next"* to walk
  steps, *"click it"* when you're ready.
- **Dry-run anything** — *"dry run: open chrome and click send"* or
  *"pehle dikhao …"*: planned steps with risk/policy per step, ghost
  previews, nothing executed.
- **Touch-to-pause** — grab the mouse or press a key and Zero pauses
  instantly; confirmation cards can't be self-approved by the agent.
- **Per-app permissions** — Allow once / Always / Just show me / Deny per
  app; **standing rules** learn "always allow this in this app" from
  approvals (never for pay/delete/send/run/upload). Manage both in
  Settings → Safety & Privacy.
- **Live desktop feed** — tray → **Live Feed**, the popover **Live**
  button, or *"live on"*. Off by default. Keyframe mode sends only
  changed frames/regions to your configured model (adaptive fps, frame
  budget, auto-stop, blocked-app pause, local-only gate, red LIVE badge);
  realtime mode streams over Gemini Live. Screenshot APIs can't ingest
  true video tokens like Skydive, so keyframes are the honest equivalent
  for BYOK models. Tune it in Settings → Safety & Privacy.

## Quick Start

```powershell
# 1. Clone the repository
git clone https://github.com/tasirm/zero.git
cd zero

# 2. Install Python dependencies (virtual environment recommended)
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 3. Launch Zero (or double-click launch.bat)
.\launch.bat
```

### Prerequisites
- Windows 11 or Windows 10 (64-bit)
- Python 3.11+
- Zero external binaries required — runs natively with optional free API keys (or local Ollama/LM Studio/Whisper endpoints):
  - [Google AI Studio (Gemini 3.1 Flash-Lite)](https://aistudio.google.com/apikey)
  - [NVIDIA Build (Nemotron NIM)](https://build.nvidia.com)
  - [OpenRouter Free](https://openrouter.ai/keys)

---

## MCP Configuration (Claude Code / Cursor / Codex)

```json
{
  "mcpServers": {
    "zero": {
      "command": "C:\\path\\to\\zero\\.venv\\Scripts\\python.exe",
      "args": ["-m", "zero_app.zero_mcp"]
    }
  }
}
```

---

## Running Tests & Benchmarks

```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts\bench_grounding.py
.\.venv\Scripts\python.exe scripts\bench_speed.py
.\.venv\Scripts\python.exe scripts\bench_compare.py
.\.venv\Scripts\python.exe scripts\bench_grounding_v2.py
.\.venv\Scripts\python.exe -m zero_app.cli privacy
```

---

## Author
- **Creator:** Tasir — GitHub [@tasirm](https://github.com/tasirm)
- **Website:** [https://askzero.vercel.app](https://askzero.vercel.app)
- **Architecture:** Standalone native Python + warm C# UIAutomationClient multi-provider AI engine.
