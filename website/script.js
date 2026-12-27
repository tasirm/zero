// Interactive Hero Desktop Simulator
const simArrow = document.getElementById("simArrow");
const simRing = document.getElementById("simRing");
const simCursor = document.getElementById("simCursor");
const simCaptionText = document.getElementById("simCaptionText");
const simLatency = document.getElementById("simLatency");
const simAnswerText = document.getElementById("simAnswerText");
const simNotepadText = document.getElementById("simNotepadText");

const SCENARIOS = {
  "guide-edge": {
    cursor: ["52%", "85%"],
    arrow: "M 300 130 Q 345 190 315 268",
    ring: [315, 296],
    glow: "edge",
    answer: 'Click "Microsoft Edge" right here on your taskbar to open it.',
    caption: 'Guide → Microsoft Edge',
    lat: "42 ms · 0 API",
    showArrow: true,
    note: "Ready for voice dictation...",
  },
  "write-note": {
    cursor: ["22%", "48%"],
    arrow: "M 300 130 Q 190 130 130 156",
    ring: [130, 156],
    glow: "",
    answer: "Focused Notepad (never types into Zero itself) and wrote your text.",
    caption: 'Wrote "hello world" in Notepad',
    lat: "18 ms · 0 API",
    showArrow: false,
    note: "hello world! — typed by Zero",
  },
  "guide-calc": {
    cursor: ["62%", "85%"],
    arrow: "M 300 130 Q 395 195 390 268",
    ring: [390, 296],
    glow: "calc",
    answer: 'Click "Calculator" right here on your taskbar to open it.',
    caption: "Guide → Calculator",
    lat: "38 ms · 0 API",
    showArrow: true,
    note: "Ready for voice dictation...",
  },
  "volume": {
    cursor: ["48%", "44%"],
    arrow: "",
    ring: [0, 0],
    glow: "",
    answer: "Master system volume adjusted to 50% locally via Win32 media keys.",
    caption: "Volume set to ~50%",
    lat: "9 ms · 0 API",
    showArrow: false,
    note: "System volume: 50%",
  },
  "ocr": {
    cursor: ["36%", "46%"],
    arrow: "M 420 120 Q 300 110 210 148",
    ring: [155, 152],
    glow: "",
    answer: "Extracted visible screen text (password managers blacked out) and copied to clipboard.",
    caption: "OCR via gemini-3.1-flash-lite",
    lat: "807 ms · Free pool",
    showArrow: true,
    note: "Copied: Error E402 — retry ready.",
  },
};

function runScenario(key) {
  const s = SCENARIOS[key];
  if (!s) return;
  document.querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c.dataset.cmd === key));
  document.querySelectorAll(".tb-btn").forEach((b) => b.classList.toggle("glow", b.dataset.tb === s.glow));
  simCursor.style.left = s.cursor[0];
  simCursor.style.top = s.cursor[1];
  simAnswerText.textContent = s.answer;
  simCaptionText.textContent = s.caption;
  simLatency.textContent = s.lat;
  simNotepadText.textContent = s.note;
  if (s.showArrow && s.arrow) {
    simArrow.setAttribute("d", s.arrow);
    simArrow.style.opacity = "1";
    simRing.setAttribute("cx", s.ring[0]);
    simRing.setAttribute("cy", s.ring[1]);
    simRing.style.opacity = "1";
  } else {
    simArrow.style.opacity = "0";
    simRing.style.opacity = "0";
  }
}

document.querySelectorAll(".chip").forEach((btn) => {
  btn.addEventListener("click", () => runScenario(btn.dataset.cmd));
});
setTimeout(() => runScenario("guide-edge"), 400);

// Speed Modes Switcher
const SPEED_DATA = {
  eco: { fps: "0.5 fps", res: "960 px", qual: "62%", best: "Battery & quota saver" },
  balanced: { fps: "1.5 fps", res: "1280 px", qual: "74%", best: "Daily driver" },
  turbo: { fps: "3.5 fps", res: "1600 px", qual: "82%", best: "Max responsiveness" },
};
document.querySelectorAll(".speed-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    const d = SPEED_DATA[tab.dataset.speed];
    document.querySelectorAll(".speed-tab").forEach((t) => t.classList.toggle("active", t === tab));
    document.getElementById("spFps").textContent = d.fps;
    document.getElementById("spRes").textContent = d.res;
    document.getElementById("spQual").textContent = d.qual;
    document.getElementById("spBest").textContent = d.best;
  });
});

// Multi-Key Pool Simulator
const poolItems = Array.from(document.querySelectorAll(".pool-item"));
const poolLog = document.getElementById("poolLog");
let rotMode = "failover";
let activeIdx = 0;
const used = [12, 0, 0, 0];
const cooled = [false, false, false, false];
const names = ["Gemini · Personal", "Gemini · Work", "NVIDIA Nemotron", "Groq Llama 4 Scout"];

function renderPool() {
  poolItems.forEach((el, i) => {
    el.classList.toggle("active", i === activeIdx && !cooled[i]);
    el.classList.toggle("cooldown", cooled[i]);
    el.querySelector(".pk-stat").textContent = cooled[i]
      ? "429 Cooldown · 90s"
      : `${i === activeIdx ? "Active" : "Ready"} · ${used[i]} used`;
  });
}

function nextHealthy(start) {
  for (let offset = 0; offset < 4; offset++) {
    const idx = (start + offset) % 4;
    if (!cooled[idx]) return idx;
  }
  return -1;
}

document.querySelectorAll(".seg-btn").forEach((b) => {
  b.addEventListener("click", () => {
    rotMode = b.dataset.rot;
    document.querySelectorAll(".seg-btn").forEach((x) => x.classList.toggle("active", x === b));
    poolLog.innerHTML = `Rotation mode switched to <strong>${rotMode}</strong>.`;
  });
});

document.getElementById("simReqBtn").addEventListener("click", () => {
  const idx = rotMode === "round-robin" ? nextHealthy((activeIdx + 1) % 4) : nextHealthy(activeIdx);
  if (idx === -1) {
    poolLog.textContent = "All keys cooled down — click Reset to clear cooldowns.";
    return;
  }
  activeIdx = idx;
  used[idx] += 1;
  renderPool();
  poolLog.innerHTML = `✓ Routed request to <strong>${names[idx]}</strong> (${rotMode}).`;
});

document.getElementById("sim429Btn").addEventListener("click", () => {
  cooled[activeIdx] = true;
  const old = names[activeIdx];
  const nxt = nextHealthy(activeIdx + 1);
  if (nxt === -1) {
    renderPool();
    poolLog.innerHTML = `⚠ <strong>${old}</strong> hit 429. All pool keys cooling down.`;
    return;
  }
  activeIdx = nxt;
  renderPool();
  poolLog.innerHTML = `↻ <strong>${old}</strong> hit 429 → auto-rotated to <strong>${names[nxt]}</strong>!`;
});

document.getElementById("simResetBtn").addEventListener("click", () => {
  for (let i = 0; i < 4; i++) { cooled[i] = false; used[i] = i === 0 ? 12 : 0; }
  activeIdx = 0;
  renderPool();
  poolLog.textContent = "Pool reset — all 4 encrypted keys healthy.";
});

// Code Tabs + Copy
const SNIPPETS = {
  launch: `git clone https://github.com/tasirm/zero.git
cd zero
python -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
.\\launch.bat`,
  mcp: `{
  "mcpServers": {
    "zero": {
      "command": "C:\\\\path\\\\to\\\\zero\\\\.venv\\\\Scripts\\\\python.exe",
      "args": ["-m", "zero_app.zero_mcp"]
    }
  }
}`,
  test: `.\\.venv\\Scripts\\python.exe -m pytest -v
.\\.venv\\Scripts\\python.exe scripts\\bench_grounding.py
.\\.venv\\Scripts\\python.exe scripts\\bench_speed.py
.\\.venv\\Scripts\\python.exe scripts\\bench_compare.py`,
};
const codeBlock = document.getElementById("codeBlock");
document.querySelectorAll(".ctab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".ctab").forEach((t) => t.classList.toggle("active", t === tab));
    codeBlock.textContent = SNIPPETS[tab.dataset.code];
  });
});
document.getElementById("copyCodeBtn").addEventListener("click", async (e) => {
  await navigator.clipboard.writeText(codeBlock.textContent);
  e.target.textContent = "Copied!";
  setTimeout(() => (e.target.textContent = "Copy"), 1500);
});
