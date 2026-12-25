# Zero Desktop AI — Free OpenAI Skydive Alternative for Windows 11

[![Website](https://img.shields.io/badge/Live%20Site-askzero.vercel.app-38bdf8?style=flat-square)](https://askzero.vercel.app)
[![GitHub](https://img.shields.io/badge/GitHub-%40tasirm-6366f1?style=flat-square&logo=github)](https://github.com/tasirm)
[![Platform](https://img.shields.io/badge/Platform-Windows%2011%20%2F%2010-0078D4?style=flat-square)](#quick-start)
[![Cost](https://img.shields.io/badge/Cost-%240%20Free%20Tier-34d399?style=flat-square)](#multi-key-free-pools)
[![Tests](https://img.shields.io/badge/Tests-27%2F27%20Passing-34d399?style=flat-square)](#running-tests)

**Looking for a free OpenAI Skydive alternative for Windows?**  
**Zero** is a fast, open-source autonomous **AI voice & screen desktop agent for Windows 11 & 10** — built as a **$0 free-tier alternative to OpenAI Skydive** and a Windows-first alternative to **DeskDive**.

Crafted by **Tasir** ([@tasirm](https://github.com/tasirm)) · Live site: **[https://askzero.vercel.app](https://askzero.vercel.app)**

> *Powered by the open-source [Freefall](https://github.com/walidboulanouar/freefall) brain engine (MIT).*

---

## Why Zero? (Zero vs OpenAI Skydive vs DeskDive)

| Feature | **Zero (@tasirm)** | **OpenAI Skydive** | **DeskDive** |
|---|---|---|---|
| **Monthly Cost** | **$0** (free-tier + zero-API) | $100 – $500/mo (Pro/Business) | $0 software + API / Ollama |
| **Model Choice** | Gemini, NVIDIA Nemotron, OpenRouter, Ollama | OpenAI only (GPT-6.1 Terra) | DeepSeek, Gemini Live, Ollama |
| **Multi-Key Rotation Pool** | **Yes** (Failover + Round-Robin on `429`) | No | No |
| **Hinglish & Indian English** | **Yes** (`en-IN` + instant Hinglish commands) | English-focused | No |
| **HUD Hidden From AI Capture** | **Yes** (`WDA_EXCLUDEFROMCAPTURE`) | Yes | Yes |
| **Zero-API Windows Actions** | **Full suite** (UIA clicker, apps, media, tiling, files) | No | Minimal |
| **Precision Pointer Calibration** | **0–1 px UIA accuracy**, live Test Crosshair, X/Y offset | Built-in | Standard |
| **Built-in MCP Server** | **Yes** (`freefall_win.igris_mcp`) | No | Yes (`deskdive mcp`) |
| **Platforms** | Windows 11 / 10 | macOS & Windows | Linux, macOS, Windows |

---

## Key Features

- **\$0 Free-Tier Multi-Key Pools** — Rotate encrypted API keys across **Google Gemini**, **NVIDIA Nemotron (NIM)**, and **OpenRouter** with automatic `429` cooldown failover and round-robin load balancing. All keys stay encrypted in Windows Credential Manager.
- **Skydive-Style Precision Cursor & Guide Arrows** — Luminous halo, rounded precision pointer, breathing listening ring, curved glowing Bezier arrows straight to Windows 11 taskbar icons, and live reticle calibration (`0–1 px` UIA round-trip accuracy).
- **Hinglish & Indian English Voice Understanding** — Say `"bhai Edge kholo"`, `"volume kam karo"`, `"notepad mein hello world likho"`, `"edge kahan hai"`, `"screenshot le lo"`, `"ruk jao"` and Zero acts instantly with zero API cost.
- **Hands-Free Always Listening + Barge-In** — Continuous local VAD with 0.5s pre-buffer, `0.70s` silence cutoff, local silence trimming (**84% smaller audio uploads**), warm keep-alive TLS pool (**−495 ms**), and natural Edge Neural TTS voices.
- **Zero-API Instant Engine** — Universal UI Automation clicker, smart Windows Start Menu `.lnk` + typo app resolver, volume/media/brightness control, window tiling & workspaces, quick notes/timers, Downloads organizer with undo, and Screen OCR/translation.
- **Gemini Live Streaming** — Optional bidirectional WebSocket streaming session for ultra-low-latency screen reasoning.
- **Hard Local Privacy & Safety** — `WDA_EXCLUDEFROMCAPTURE` hides Zero's HUD from screenshots, password managers (1Password, Bitwarden, KeePassXC, Dashlane, LastPass, Proton Pass, Credential Manager) are blacked out before leaving your PC, `Esc × 2` kill switch, focus guard (never types into itself), and mouse takeover detection.
- **Phone Remote & Mini-Dock** — Park a translucent Mini-Dock at your screen edge or control Zero from your phone over token-protected Wi-Fi.
- **MCP Server Included** — Connect Zero safely to Claude Code, Cursor, or Codex via stdio JSON-RPC (`python -m freefall_win.igris_mcp`).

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
- [Freefall v0.3.1](https://github.com/walidboulanouar/freefall) installed at `C:\Program Files\Freefall` for the bundled brain engine (MIT)
- Optional free API keys:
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
      "args": ["-m", "freefall_win.igris_mcp"]
    }
  }
}
```

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
# 27 passed
```

---

## Frequently Asked Questions (FAQ)

**Is Zero really a free alternative to OpenAI Skydive?**  
Yes. Zero is free software and defaults to `Strictly Free Mode`, routing everyday actions through a local zero-API engine and visual tasks through free-tier Gemini Flash-Lite, NVIDIA Nemotron, and OpenRouter keys.

**Does Zero work on Windows 11 laptops with low RAM?**  
Yes. Zero was engineered and tested on an everyday Intel i5-5300U laptop with 8 GB RAM and integrated graphics.

**Does Zero understand Hinglish and Indian English?**  
Yes. Enable Hinglish mode (`en-IN`, on by default) to use natural Hindi+English voice commands alongside standard English.

---

## Author & Credits
- **Creator:** Tasir — GitHub [@tasirm](https://github.com/tasirm)
- **Website:** [https://askzero.vercel.app](https://askzero.vercel.app)
- **Upstream Engine:** Powered by the open-source [Freefall](https://github.com/walidboulanouar/freefall) brain engine (MIT License).
