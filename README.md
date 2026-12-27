# Zero Desktop AI — Free OpenAI Skydive Alternative for Windows 11

[![Website](https://img.shields.io/badge/Live%20Site-askzero.vercel.app-38bdf8?style=flat-square)](https://askzero.vercel.app)
[![GitHub](https://img.shields.io/badge/GitHub-%40tasirm-6366f1?style=flat-square&logo=github)](https://github.com/tasirm/zero)
[![Version](https://img.shields.io/badge/Version-v1.4.0-34d399?style=flat-square)](https://github.com/tasirm/zero)
[![Platform](https://img.shields.io/badge/Platform-Windows%2011%20%2F%2010-0078D4?style=flat-square)](#quick-start)
[![Cost](https://img.shields.io/badge/Cost-%240%20Free%20Tier-34d399?style=flat-square)](#key-features)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](LICENSE)

**Zero** is a fast, local-first autonomous **AI voice & screen desktop agent for Windows 11 & 10** — a **$0 free-tier alternative to OpenAI Skydive**, and a Windows-first alternative to DeskDive and Nūs. Talk to your computer in **English or Hinglish**, watch Zero click/type/navigate, interrupt it mid-task, ask it to *show* you where something is instead of clicking, teach it workflows once and replay them, and keep full control with a unified policy engine, per-app permissions, and a privacy centre.

Crafted by **Tasir** ([@tasirm](https://github.com/tasirm)) · Live site: **[https://askzero.vercel.app](https://askzero.vercel.app)**

> *Standalone native Python engine with a warm compiled C# UIAutomationClient daemon — supports Gemini 3.1 Flash-Lite (`~0.8 s` vision), Gemini Live WebSocket, Groq (Llama 4 Scout vision), NVIDIA Nemotron, Ollama, LM Studio, and any custom OpenAI-compatible LLM or ASR API. Bring your own keys or run fully local — no subscription, no usage hours.*

---

## Why Zero?

|  | OpenAI Skydive | Nūs | **Zero** |
| --- | --- | --- | --- |
| Price | ChatGPT Pro from $100/mo, ~5 hrs/week base tier | Free, open source | **Free, BYOK / local models, no hour metering** |
| Platform | macOS 26+ / Windows | Windows / Mac beta | **Windows 11/10 first** |
| Screen processing | OpenAI cloud, live video stream | Your chosen provider | **Local-first; cloud only if you configure it; local-only hard gate** |
| Languages | English-first | English-first | **English + Hinglish voice routing** |
| Teach workflows | — | Routines | **Teach Mode 2.0 semantic skills, signed `.zero-skill` packs, multi-import** |
| Safety model | Pauses before sensitive steps | Hands off until enabled | **Unified policy engine, per-app permissions, standing rules, audit timeline, undo journal** |
| Live perception | True video-token stream | Screenshot on ask | **Change-gated keyframe live feed + Gemini Live realtime streaming** |

---

## Key Features

### Talk, interrupt, steer
- **Barge-in** — while Zero works, say *"ruko"* (stop), *"nahi, X karo"* (redirect), *"uske baad X"* (queue), *"pause karo"* / *"resume"*. Stale steps are aborted safely; speculative pre-capture during speech makes redirects fast. Esc×2 stops everything.
- **Guide mode** — *"where is the unmute button?"* / *"unmute button kahan hai"*: Zero points, circles and annotates **without clicking**. Ambiguous targets become numbered choices instead of a guess; say *"next"* to walk steps, *"click it"* when you're ready.
- **Dry-run anything** — *"dry run: open chrome and click send"* or *"pehle dikhao …"*: planned steps with target/confidence/risk/policy per step and ghost-click previews. Nothing executes.
- **Touch-to-pause** — grab the mouse or press a key and Zero pauses instantly (it never pauses itself). Confirmation cards can't be self-approved by the agent.

### Teach Mode 2.0
- Teach a workflow once as **semantic steps** (app + role + element + intent, not just coordinates), replay it with ambiguity detection, and share it as a `.zero-skill` package with SHA-256 integrity and optional HMAC signing.
- **Find it in the app:** right-click the Zero tray icon → **Teach Mode…**, or Settings → **Teach Mode** tab, or say/type *"teach mode kholo"*.
- Teach with one command per line (English/Hinglish), preview what Zero understood, Preview Replay, then Run through the normal policy/confirmation path.
- **Mapped skills (tap exact points):** maximize the target window and set **zoom to 100%**, name the spot (e.g. "Send button"), press **🎯 Tap Point** and tap the exact place on screen — Zero saves the exact coordinates plus their relative position in the window. Add **Type / Key / Wait** steps between taps, reorder or delete steps, then Save. On replay Zero brings the recorded app forward, **maximizes it, resets browser zoom to 100% (Ctrl+0)**, and clicks the mapped points (normalized scaling if resolution/DPI changed; it stops instead of clicking blindly if the window can't be found/maximized). Exact-coordinate caveat: mapped points assume the same maximized layout at 100% zoom — if the app's UI moves, re-map that step. Semantic and mapped steps can mix in one skill. **🎯 Multi-point** taps many spots in one session (numbered markers; Enter/Done/Esc finishes and keeps the points). Settings hides itself while you tap and returns after; Zero's main window minimises while Settings is open. Settings itself opens on the **left side at 840×720** (never full-height), **resizes from any edge or corner**, and **remembers your chosen size/position**.
- **Import many skills at once:** multi-select `.zero-skill` files, import a whole `.zip` skill pack, or drag-and-drop onto the tab. Duplicates are skipped and reported — never silently overwritten; one bad file never blocks the rest. Imported skills **save automatically** (they're there next launch), and the list header always shows **"Your taught skills (N total)"**. Preview Replay shows **ghost markers** for mapped points without clicking anything.

### Live desktop feed
- Tray → **Live Feed**, the popover **Live** button, or say *"live on"*. **Off by default**, explicit opt-in, red LIVE badge while running.
- **Keyframe mode (any vision model):** continuous capture with tile-grid frame differencing, perceptual hash and changed-region extraction — only meaningful keyframes/ROIs reach the model. Measured **99% fewer frames** on a static desktop, 80–95% during activity, ~1 ms/frame decision latency (`scripts/bench_live_feed.py`).
- **Realtime mode:** streams change-gated keyframes over the Gemini Live websocket, with provider capability detection and honest fallback. Screenshot APIs can't ingest true video tokens like Skydive, so keyframes are the BYOK equivalent.
- **Privacy/cost gates:** local-only mode refuses cloud feed, blocked/private apps auto-pause it, password-manager blackout applies, max-duration + frame-budget auto-stop, data-flow ledger entry per emitted frame. Local capture/diffing is free; cloud keyframes draw on your provider quota — caps keep that bounded.

### Trust, privacy & control
- **Unified policy engine** — one risk-tiered allow/confirm/deny decision for voice, MCP, phone remote, routines and plugins. Sensitive actions (send/delete/pay/upload/run/agree) confirm **even in autonomous mode**; ordinary actions stay instant. Every decision lands in a secret-scrubbed audit timeline with a checkpoint/undo journal.
- **Per-app permissions** — Allow once / Always allow / Just show me / Deny per app, layered on capture consent (deny wins), inspectable/revocable in Settings → Safety & Privacy.
- **Standing rules** — confirmations can teach *"always allow 'close' in Chrome"*; never learned for pay/delete/send/run/upload/agree/passwords. Audit-logged and revocable.
- **Privacy Centre** — local-only hard gate (cloud providers blocked), per-app capture consent, PII/secret redaction on by default, data-flow ledger (metadata only). Inspect: `python -m zero_app.cli privacy`.
- **Memory Vault** — approved preferences, searchable task history, per-app notes you can inspect/export/forget: `python -m zero_app.cli memory inspect|search|forget|export`.
- **Guardrails** — intent-negation parser (*"don't send that"*), duplicate-action ledger, `SecureFocus` password-field block, Gmail recipient verifier, capture-excluded HUD, untrusted-screen isolation.

### Speed & vision
- **Grounding v2** — multi-signal element ranking (text/role/state/source/proximity), Hinglish label synonyms (*"bhejo"* → Send), scene dedup, trigram indexed lookup, click verification with recovery, adaptive capture ROI. Benchmark: **99.0% accuracy@1, 0% wrong-click rate** on 300 synthetic scenes; 1,500-element lookup **58 ms → 1.4 ms p50 (41×)**. Run `scripts/bench_grounding_v2.py`.
- **6-layer screen perception** — loopback Chromium CDP DOM bridge, warm C# BFS UIA daemon, Desktop icons, Taskbar, Pillow icon matcher, prewarmed offline Windows OCR. `Ctrl+Shift+M` opens the interactive Screen Map.
- **Zero-API instant actions** — open apps/URLs, new tab, minimize/close, dialog buttons, Explorer shortcuts and more run locally in milliseconds with no model call.
- **Offline desktop RAG** — *"index folder <path>"*, *"search my notes for …"* — SQLite FTS5, ~1.6 ms queries, citation cards, zero cloud uploads.

### Models & integrations
- **$0 free-tier multi-key pools** — Gemini, Groq, NVIDIA Nemotron with encrypted keys and automatic 429 failover; or **Ollama / LM Studio / vLLM / any OpenAI-compatible endpoint** for fully local operation.
- **Hinglish & Indian English voice** — adaptive VAD, streaming partial captions, Gemini Live websocket, local Whisper/WinRT ASR, Edge neural TTS.
- **MCP server** — connect Claude Code, Cursor or Codex to Zero's desktop tools (`python -m zero_app.zero_mcp`); write tools are policy-gated with read-only/destructive annotations.
- **MCP client + app skills** — Zero consumes MCP servers (GitHub/Gmail/Calendar/Notion templates, opt-in, no bundled credentials) and routes English/Hinglish requests to app skills, combining APIs with screen control.
- **Phone remote, routines, macros, clipboard history, workspaces** — control Zero from your phone, schedule routines, one-click macro pills.

### Distribution
- Fixed EXE release workflow (builds `run.pyw`, versioned asset + SHA256 checksum), Inno Setup per-user installer, Winget templates, opt-in update checks, first-run wizard, opt-in redacted crash diagnostics. See `packaging/README.md`. **Honest status:** Zero is open source under the [MIT License](LICENSE). Release builds are currently **unsigned** (v1.5.1 included; Windows SmartScreen may warn — *More info → Run anyway*) while free code signing via SignPath Foundation is being set up; see the [Code Signing Policy](CODE_SIGNING_POLICY.md).

---

## Real Measured Benchmarks (`v1.4.0`, Windows 11 PC)

| Stage / Command | Latency | Notes |
| --- | ---: | --- |
| **Close Chrome (`WM_CLOSE`)** | **`1.7–3.4 ms`** | 0-API local window control |
| **Open new tab (`Ctrl+T`)** | **`85 ms`** | 0-API local routing (`new_tab`) |
| **Bare URL / domain (`facebook.com`)** | **`~50–100 ms`** | 0-API local launch (`open_url` / `search_domain`) |
| **Minimize / maximize `<app>`** | **`<15 ms`** | 0-API `SW_MINIMIZE` / `SW_MAXIMIZE` (hyphen/space fuzzy) |
| **Warm C# BFS UIA scan** | **`334 ms` (`49 el`)** | `13.3×` throughput vs Python COM |
| **Local `aim()` click-snap** | **`18–74 µs`** | Replaces extra zoom-crop HTTP round-trips |
| **Warm offline WinRT OCR (`BMP`)** | **`51 ms`** | Prewarmed on startup |
| **Local SQLite FTS5 RAG query** | **`1.6 ms`** | Offline notes/PDF search with citation cards |
| **Gemini 3.1 Flash-Lite Vision (`896px q=55`)** | **`~807 ms`** | `4.9×` faster than `gemini-3.5-flash-lite` (`3.98 s`) |
| **Grounding v2 accuracy@1** | **`99.0%`** | 300 synthetic scenes, 0% wrong-click, 100% ambiguity detection |
| **Grounding v2 lookup (1,500 elements)** | **`1.42 ms` p50** | Indexed, 41× faster than linear scan |
| **Live feed frame reduction** | **`80–99%`** | Change-gated keyframes vs naive fps, ~1 ms/frame decision |

**In short:** everyday actions (open/close/minimize/new tab/URL) are **zero-API local actions** — milliseconds, no model call, no quota. When vision is needed, Grounding v2 finds the target in **~1.4 ms** at **99.0% accuracy@1 with a 0% wrong-click rate** in synthetic benchmarks, and the live feed sends **80–99% fewer frames** than naive streaming. The test suite currently runs **479 passing tests** on Linux (pure-logic/UI-offscreen; 8 pre-existing Windows/environment-specific failures there — Windows CI is the source of truth).

---

## Voice Command Cheat Sheet

| Say | Zero does |
| --- | --- |
| *"open chrome"*, *"facebook.com"*, *"minimize chrome"* | Instant local actions, 0 API |
| *"ruko"* / *"nahi, X karo"* / *"uske baad X"* | Stop / redirect / queue mid-task |
| *"where is the search box?"* / *"search box kahan hai"* | Guide mode: points, doesn't click |
| *"dry run: …"* / *"pehle dikhao …"* | Plans and previews, executes nothing |
| *"teach mode kholo"* | Opens the Teach Mode tab |
| *"live on"* / *"live off"* | Starts/stops the live desktop feed |
| *"what is on my screen"* | Describes the current screen |
| *"search my notes for …"* | Offline RAG over your indexed folders |
| Esc ×2 | Stop everything immediately |

---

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

### Build the Windows EXE + installer

```powershell
.\packaging\build_installer.ps1 -Version 1.5.0
# -> dist\Zero.exe (+ Zero-1.5.0-setup.exe when Inno Setup is installed)
```

### Prerequisites
- Windows 11 or Windows 10 (64-bit)
- Python 3.11+
- No external binaries required — runs natively with optional free API keys (or local Ollama/LM Studio/Whisper endpoints):
  - [Google AI Studio (Gemini 3.1 Flash-Lite)](https://aistudio.google.com/apikey)
  - [NVIDIA Build (Nemotron NIM)](https://build.nvidia.com)
  - [Groq (free, no card)](https://console.groq.com/keys)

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

## CLI

```powershell
python -m zero_app.cli privacy          # privacy centre + data-flow ledger
python -m zero_app.cli memory inspect   # memory vault: inspect/search/forget/export
python -m zero_app.cli skills route "github issues dikhao"
python -m zero_app.cli teach list       # taught skills
python -m zero_app.cli audit            # policy audit timeline
```

---

## Running Tests & Benchmarks

```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts\bench_grounding.py
.\.venv\Scripts\python.exe scripts\bench_grounding_v2.py
.\.venv\Scripts\python.exe scripts\bench_live_feed.py
.\.venv\Scripts\python.exe scripts\bench_speed.py
.\.venv\Scripts\python.exe scripts\bench_compare.py
```

---

## Contributing & Safety

Zero is developed by Tasir with AI coding agents (Muse + Google Antigravity) sharing this repository — see `AGENTS.md` for the branch/PR contract, `CONTRIBUTING.md` for humans, and `SECURITY.md` for the safety model and reporting. Destructive actions always confirm; screen content is treated as untrusted input; screenshots/audio leave the machine only for a provider you configured.

## Author
- **Creator:** Tasir — GitHub [@tasirm](https://github.com/tasirm)
- **Website:** [https://askzero.vercel.app](https://askzero.vercel.app)
- **Architecture:** Standalone native Python + warm C# UIAutomationClient multi-provider AI engine.

## License

Zero is open source under the [MIT License](LICENSE).

## Code Signing

Release signing follows the [Code Signing Policy](CODE_SIGNING_POLICY.md).
Free code signing provided by SignPath.io, certificate by SignPath Foundation
