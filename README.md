# Zero Desktop AI — Free OpenAI Skydive Alternative for Windows 11

[![Website](https://img.shields.io/badge/Live%20Site-askzero.vercel.app-38bdf8?style=flat-square)](https://askzero.vercel.app)
[![GitHub](https://img.shields.io/badge/GitHub-%40tasirm-6366f1?style=flat-square&logo=github)](https://github.com/tasirm)
[![Platform](https://img.shields.io/badge/Platform-Windows%2011%20%2F%2010-0078D4?style=flat-square)](#quick-start)
[![Cost](https://img.shields.io/badge/Cost-%240%20Free%20Tier-34d399?style=flat-square)](#multi-key-free-pools)
[![Tests](https://img.shields.io/badge/Tests-Passing-34d399?style=flat-square)](#running-tests)

**Zero** is a fast, open-source autonomous **AI voice & screen desktop agent for Windows 11 & 10** — built as a **$0 free-tier alternative to OpenAI Skydive** and a Windows-first alternative to **DeskDive**.

Crafted by **Tasir** ([@tasirm](https://github.com/tasirm)) · Live site: **[https://askzero.vercel.app](https://askzero.vercel.app)**

> *100% standalone native Python multi-provider engine — Gemini, NVIDIA Nemotron, OpenRouter, and Ollama.*

---

## Key Features

- **$0 Free-Tier Multi-Key Pools & Cross-Provider Failover** — Rotate encrypted API keys across **Google Gemini**, **NVIDIA Nemotron (NIM)**, and **OpenRouter** with automatic `429` cooldown failover, round-robin balancing, and seamless mid-task fallback to your secondary provider.
- **Unified Multi-Layer Screen Perception** — Fuses **content-prioritized Windows UI Automation** (depth 12, finds folders/files inside File Explorer ahead of window chrome), **Desktop icon scanning**, **taskbar detection**, **Explorer directory awareness**, and a **persistent offline `Windows.Media.Ocr` worker** (~8× faster than spawning PowerShell).
- **Pixel-Level Visual Grounding** — Set-of-Mark (`#N`) bounding boxes with label collision avoidance, `0..1000` normalized ruler grid, **2-pass `3×` zoom-crop refinement**, active popup/context-menu scanning, perceptual MAD before/after verification with **Explorer/Desktop-safe `click → double` retry**, and exact `(sx, sy)` pixel telemetry + per-stage latency tooltips in History.
- **Interactive `Map` Overlay & Follow-Up Memory** — Press **`Ctrl+Shift+M`** (or click **`Map`** / say `"inspect screen"`) across single or multi-monitor setups to inspect every UIA/Desktop/Taskbar/OCR box and copy its pixel assertion. Say `"where is Projects"` → **`"open it"`** (auto-expires after 60s or window switch) for instant 0-API action. Zero-API Explorer shortcuts: `"open terminal here"`, `"open in VS Code"`, `"copy folder path"`.
- **Semantic Screen Inventory (0-API)** — Ask `"what is on my screen"`, `"list files"`, or `"list options"` for a clean breakdown of visible files/folders/drives, tabs/menus, buttons, Desktop icons, taskbar apps, and OCR text.
- **Hinglish & Indian English Voice + Adaptive VAD** — Continuous local VAD with rolling ambient noise-floor calibration, `0.70s` silence cutoff, local silence trimming, warm keep-alive TLS pool (only when Gemini STT is enabled), and Edge Neural TTS voices.
- **Security & Privacy by Design** — `WDA_EXCLUDEFROMCAPTURE` hides Zero's HUD, password managers are blacked out, **offline OCR automatically masks visible API keys** (`AIza...`, `sk-...`, `nvapi-...`, `ghp_...`) before cloud upload, screen text is isolated inside `<screen_data trust="untrusted">` delimiters against prompt injection, and the optional Phone Remote uses one-time token → `HttpOnly SameSite=Strict` cookie exchange + rate limiting.
- **MCP Server Included** — Connect Zero safely to Claude Code, Cursor, or Codex via stdio JSON-RPC (`python -m zero_app.zero_mcp`, or legacy alias `zero_app.igris_mcp`).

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

### Prerequisites
- Windows 11 or Windows 10 (64-bit)
- Python 3.11+
- Zero external binaries required — runs natively with optional free API keys:
  - [Google AI Studio (Gemini Flash-Lite)](https://aistudio.google.com/apikey)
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

## Running Tests & Pixel-Accuracy Benchmark

```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts\bench_grounding.py
```

---

## Author
- **Creator:** Tasir — GitHub [@tasirm](https://github.com/tasirm)
- **Website:** [https://askzero.vercel.app](https://askzero.vercel.app)
- **Architecture:** 100% standalone native multi-provider AI engine (no external runtime required).
