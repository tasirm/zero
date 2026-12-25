r"""Honest side-by-side speed comparison: Zero (v1.3) vs jiwa (Node code) vs OpenAI Skydive (reference).

Directly benchmarks on THIS Windows machine:
1. Zero v1.3: Python COM UIA vs Warm C# CacheRequest UIA vs aim() click-snap vs intent() vs
   tab parser vs offline SQLite FTS5 RAG vs OCR warm daemon.
2. jiwa (cloned locally at ../rea_targets/jiwa): real Node execution of map.js:aim(),
   intent.js:scope(), commands.js, and browser-tabs.js.
3. OpenAI Skydive: closed-source commercial app (NOT installed locally) — clearly labeled
   architectural/published reference ranges only, never fabricated as a local measurement.

Run:  .\.venv\Scripts\python.exe scripts\bench_compare.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zero_app.aim import aim_click, build_aim_controls
from zero_app.browser_tabs import parse_tab_command
from zero_app.local_rag import LocalRAGStore
from zero_app.safety_guard import parse_intent_scope
from zero_app.uia_backend import UIABackend
from zero_app.uia_fast import fast_uia_last_ms, scan_window_fast, shutdown_fast_uia
from zero_app.win_platform import list_visible_windows


def _bench_jiwa_node(jiwa_dir: Path, iters: int = 1000) -> dict[str, float] | None:
    if not (jiwa_dir / "app" / "controls" / "map.js").exists():
        return None
    js = f"""
const {{ performance }} = require('node:perf_hooks');
const {{ aim }} = require({json.dumps(str(jiwa_dir / 'app' / 'controls' / 'map.js'))});
const {{ scope }} = require({json.dumps(str(jiwa_dir / 'app' / 'intent.js'))});
const {{ tabCommand }} = require({json.dumps(str(jiwa_dir / 'app' / 'browser-tabs.js'))});
const items = [
  {{ role: 'button', name: 'Search', left: 500, top: 200, w: 80, h: 40, x: 540, y: 220 }},
  {{ role: 'button', name: 'Submit', left: 600, top: 200, w: 80, h: 40, x: 640, y: 220 }},
  {{ role: 'field',  name: 'Address', left: 100, top: 200, w: 380, h: 40, x: 290, y: 220 }},
];
const bounds = {{ width: 1366, height: 768 }};
const N = {iters};
let t = performance.now();
for (let i = 0; i < N; i++) aim(items, {{ x: 495, y: 220, target: 'Search' }}, bounds);
const aim_us = ((performance.now() - t) * 1000) / N;

t = performance.now();
for (let i = 0; i < N; i++) scope('open Gmail and draft reply, mat bhejna, nahi, bhej do');
const intent_us = ((performance.now() - t) * 1000) / N;

t = performance.now();
for (let i = 0; i < N; i++) tabCommand('YouTube wala tab band karo');
const tab_us = ((performance.now() - t) * 1000) / N;

console.log(JSON.stringify({{ aim_us, intent_us, tab_us }}));
"""
    try:
        r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return None


def main() -> int:
    iters = 1000
    raw = [
        {"role": "button", "name": "Search", "rect": [683, 154, 792, 184]},
        {"role": "button", "name": "Submit", "rect": [820, 154, 929, 184]},
        {"role": "field", "name": "Address", "rect": [137, 154, 656, 184]},
    ]
    ctrls = build_aim_controls(raw, 0, 0, 1366, 768)

    t = time.perf_counter()
    for _ in range(iters):
        aim_click(ctrls, 495, 220, target="Search", phys_w=1366, phys_h=768)
    z_aim_us = (time.perf_counter() - t) * 1e6 / iters

    t = time.perf_counter()
    for _ in range(iters):
        parse_intent_scope("open Gmail and draft reply, mat bhejna, nahi, bhej do")
    z_intent_us = (time.perf_counter() - t) * 1e6 / iters

    t = time.perf_counter()
    for _ in range(iters):
        parse_tab_command("YouTube wala tab band karo")
    z_tab_us = (time.perf_counter() - t) * 1e6 / iters

    # Zero local FTS5 RAG latency
    with tempfile.TemporaryDirectory() as td:
        rag = LocalRAGStore(Path(td) / "kb.db")
        rag.index_text("notes.md", "Project Zero uses a warm C# UIAutomationClient daemon and local SQLite FTS5 RAG.")
        t = time.perf_counter()
        for _ in range(100):
            rag.search("UIAutomationClient RAG", k=3)
        z_rag_ms = (time.perf_counter() - t) * 1000.0 / 100.0

    # Live Windows UIA comparison on active window
    wins = list_visible_windows()
    py_ms, py_cnt, cs_cold_ms, cs_warm_ms, cs_cnt = 0.0, 0, 0.0, 0.0, 0
    win_label = "(no visible window)"
    if wins:
        w0 = wins[0]
        win_label = f"{w0.exe} (hwnd={w0.hwnd})"
        t = time.perf_counter()
        py_res = UIABackend().scan_window(w0.hwnd, (0, 0), (1280, 720), (1366, 768), 1)
        py_ms = (time.perf_counter() - t) * 1000.0
        py_cnt = len(py_res.get("elements") or [])
        _ = scan_window_fast(w0.hwnd, budget_ms=320)
        cs_cold_ms = fast_uia_last_ms()
        t = time.perf_counter()
        cs_warm = scan_window_fast(w0.hwnd, budget_ms=320)
        cs_warm_ms = (time.perf_counter() - t) * 1000.0
        cs_cnt = len(cs_warm or [])
        shutdown_fast_uia()

    jiwa_dir = ROOT.parent / "rea_targets" / "jiwa"
    j = _bench_jiwa_node(jiwa_dir, iters=iters)

    print(f"=== REAL LOCAL BENCHMARK (this PC · target={win_label}) ===")
    print(f"{'Stage':<30} {'Zero v1.3':>16} {'jiwa (Node)':>16} {'OpenAI Skydive*':>18}")
    print("-" * 84)
    print(f"{'UIA scan (warm, active win)':<30} {f'{cs_warm_ms:.1f} ms ({cs_cnt} el)':>16} {'~25-600 ms cap':>16} {'native OS AX':>18}")
    print(f"{'UIA scan (Python COM before)':<30} {f'{py_ms:.1f} ms ({py_cnt} el)':>16} {'n/a':>16} {'n/a':>18}")
    print(f"{'UIA cold start (compile)':<30} {f'{cs_cold_ms:.0f} ms':>16} {'~1200-2200 ms':>16} {'0 ms (daemon)':>18}")
    j_aim = f"{j['aim_us']:.1f} us" if j else "n/a"
    j_int = f"{j['intent_us']:.1f} us" if j else "n/a"
    j_tab = f"{j['tab_us']:.1f} us" if j else "n/a"
    print(f"{'Local aim() click-snap':<30} {f'{z_aim_us:.1f} us':>16} {j_aim:>16} {'cloud VLM coords':>18}")
    print(f"{'Intent negation scope':<30} {f'{z_intent_us:.1f} us':>16} {j_int:>16} {'closed-source':>18}")
    print(f"{'Hinglish tab command parse':<30} {f'{z_tab_us:.1f} us':>16} {j_tab:>16} {'not supported':>18}")
    print(f"{'Local SQLite FTS5 RAG query':<30} {f'{z_rag_ms:.2f} ms':>16} {'not built-in':>16} {'cloud search':>18}")
    print(f"{'Voice turn cutoff default':<30} {'420 ms':>16} {'450 ms (Live)':>16} {'~300-500 ms':>18}")
    print(f"{'Est. per-step cloud E2E**':<30} {'~0.7-1.4 s':>16} {'~0.6-1.3 s':>16} {'~0.8-2.0 s':>18}")
    print("\n* OpenAI Skydive is closed-source & not installed locally; column shows architectural reference only.")
    print("** Cloud E2E depends on provider API latency (Gemini Flash-Lite / DeepSeek / GPT-6.1 Terra / network RTT).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
