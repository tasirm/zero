# Changelog

## Unreleased — STT echo fix, 0-API search/double-click, OpenRouter → Groq

### Fixed
- **Gemini STT hallucination loop**: the STT prompt no longer contains
  concrete example commands (Gemini echoed them on silence, e.g. opening
  Edge unprompted). Added prompt-echo/repeated-phrase transcript guard and
  a 3s duplicate-command debounce. Tip: set a wake word when using
  always-listening in a room with other people talking.
- **"Open YouTube and search X" / "search X on google"** are now 0-API
  local intents (direct search URL), as is standalone
  **"double click (on) <item>"** (desktop icon scan).
- **Key failover**: a 429 on Gemini key #1 now walks healthy Gemini keys
  #2/#3 within one total timeout budget before any cross-vendor fallback;
  removed the same-vendor hedged secondary that competed for the same keys.
- **App launch verification**: iTunes + generic exe-stem matching, polls
  up to 6s for cold starts, and history only says `ok`/`verified` when the
  window actually arrived (`launched_unverified` otherwise).

### Changed
- **OpenRouter removed entirely** (unreliable free queue/timeouts) and
  replaced with **Groq** free tier: Llama 4 Scout 17B vision +
  Llama 3.3 70B text, OpenAI-compatible, encrypted multi-key pool in
  Settings → API Keys (free key at console.groq.com, no card).
  Existing configs with `openrouter:*` auto-migrate to the Groq vision
  preset; saved OpenRouter pool keys are dropped on first load.

## Unreleased — MIT license + SignPath code signing prep

### Added
- `LICENSE` (MIT, Copyright (c) 2026 Tasir) — Zero is now formally
  open source.
- `CODE_SIGNING_POLICY.md` and `docs/signpath-setup.md`: free code
  signing via SignPath Foundation (manual approval per release,
  GitHub Actions trusted build). Current releases (v1.5.1) remain
  unsigned until SignPath approval; SmartScreen may warn.
- Winget locale manifest license set to MIT.

## Unreleased — README + website refresh

### Changed
- README now documents Teach Mode total count + import autosave, ghost
  preview markers, Settings left-side 840×720 default with remembered
  size, a plain-English speed summary (zero-API local actions, 41×
  grounding, 80–99% live-feed frame reduction, 479 Linux tests), and
  honest unsigned-build / pending-LICENSE status. The askzero.vercel.app
  site was rebuilt with the same current features and benchmarks.

## Unreleased — Settings window resize fix + smaller default

### Fixed
- **Settings no longer opens full-height**: default size is 840×720
  (height capped at ~85% of the available screen), left side and
  vertically centred, with desktop visible above and below. Your
  chosen size/position is remembered for next time.
- **Resizing actually works**: every Settings tab now scrolls, so tab
  content minimum heights can no longer force the window tall or
  block shrinking; edge/corner drags use consistent client
  coordinates, an app-level mouse filter (child widgets can't eat
  edge drags), mouse grab during the drag, and a native size grip.

## Unreleased — Settings/Teach UX: minimise, hide-on-tap, multi-point, resize

### Changed
- **Main window minimises when Settings opens** and returns afterwards
  (only if it was visible — tray-only usage is never resurrected).
- **Settings disappears while tapping mapped points** (single tap,
  scroll spot, and multi-point) so you can tap freely anywhere; it
  reappears with the same tab/form state after the tap, on Esc cancel,
  and even if recording fails.
- **Multi-point mapping**: **🎯 Multi-point** keeps the overlay up —
  tap many spots in one session, each becomes a numbered mapped step
  with a visible marker. Enter, the Done button, or Esc finishes and
  **keeps** the points (rename/reorder/delete afterwards). The
  not-maximized prompt appears once per window.
- **Settings resizes easily from all sides**: generous 10px grab bands
  on every edge and corner with proper cursors and minimum-size
  clamping; left-side opening placement is unchanged, and resizing or
  tap-hide/show no longer snaps the window back.

## Unreleased — Mapped skills (tap exact points, maximized + zoom 100%)

### Added
- **Mapped skills in Teach Mode**: name a spot, press **🎯 Tap Point** and
  tap the exact place on screen (transparent overlay, Esc cancels); Zero
  saves absolute coordinates plus normalized position, window rect/title,
  app, screen size, DPI scale, maximized flag and `zoom_percent=100`.
  Add Type/Key/Wait steps between taps; delete/reorder mapped steps;
  mixed semantic+mapped skills; old `.zero-skill` files still import.
- **Maximized + 100% zoom contract**: recording warns when the window is
  not fully maximized (maximize-first / record-anyway / cancel) and
  reminds you to set zoom 100%. Replay finds the recorded app, focuses
  and maximizes it, resets browser zoom with Ctrl+0, then clicks mapped
  points (normalized scaling across resolution/DPI/monitor changes).
  If the window is missing, cannot be maximized, or zoom is known wrong
  and cannot be reset, replay stops instead of clicking blindly.
  Sensitive mapped steps (send/delete/pay…) still confirm via policy;
  per-app deny/just-show-me permissions block mapped runs.
- Preview Replay shows ghost markers for mapped points without clicking.

## Unreleased — Teach Mode count, import autosave, left-side Settings

### Changed
- **Teach Mode shows the total**: the skills list header now reads
  "Your taught skills (N total)" and updates on save/import/delete;
  import/delete status messages include the new total.
- **Imported skills autosave — and say so**: single, multi, zip and
  drag-and-drop imports already persisted to `~/.zero-ai/skills`
  immediately; the status line now states "Saved automatically — N
  skills total; they'll be there next launch" so nobody hunts for a
  Save button. (Editing a skill in the form still needs Save Skill —
  edits are never silently autosaved.)
- **Settings opens on the left side of the screen**: flush to the left
  edge of the relevant screen's available geometry (taskbar respected,
  multi-monitor aware), vertically centred, size clamped to fit.

## Unreleased — Live Guide & Control

### Added
- **Barge-in steering**: interrupt a running task by voice/text — stop
  ("ruko", "band karo"), redirect ("nahi, X karo"), queue ("uske baad X"),
  pause/resume. Redirect bumps a generation counter so stale steps abort;
  speculative pre-capture during speech recognition is reused.
- **Guide mode overlay**: "where is the unmute button?" / "unmute button
  kahan hai" points, circles and annotates the target **without clicking**
  (Grounding v2, ambiguity shown as choices); say "next"/"aage" to walk
  steps. The guided target is remembered, so "click it" still works.
- **Universal dry-run**: "dry run: <task>" / "pehle dikhao <task>" rehearses
  any task — planned actions with target, confidence, risk tier and policy
  decision per step, ghost-click previews, zero execution.
- **Touch-to-pause**: grabbing the mouse or pressing a key/click while Zero
  acts pauses the task instantly (say "resume"); Zero's own synthetic input
  is ignored so it never pauses itself. Confirmation cards ignore approvals
  for 700 ms after appearing, so the agent cannot self-approve.
- **Per-app permissions**: first Drive task in an app asks Allow once /
  Always allow / Just show me / Deny (Skyfall-style), layered on privacy
  capture consent; inspect/revoke in Settings → Safety & Privacy.
- **Standing rules**: tick "Always allow this in this app" on a confirmation
  to learn an allow-rule for that effect+app. Pay/delete/send/run/upload/
  agree/password-typing are **never** learned; sensitive effects need the
  explicit opt-in in Settings. Rules are audit-logged and revocable.
- **Live desktop feed (Skydive-style, opt-in, off by default)**: tray →
  Live Feed, popover Live button, or say "live on"/"live off". Keyframe
  mode sends only changed frames/regions (adaptive fps, frame budget,
  auto-stop, per-app pause, local-only hard gate, data-flow ledger, red
  LIVE badge). Realtime mode streams change-gated keyframes over the
  Gemini Live websocket. Honest limit: screenshot APIs cannot ingest true
  video tokens like Skydive — keyframe mode is the closest equivalent for
  BYOK models; only streaming providers (Gemini Live) get a live session.
  Benchmark: `scripts/bench_live_feed.py`.

## Unreleased — Trust, Workflows & Platform

### Added
- **Teach Mode multi-skill import**: Import… now accepts multiple
  `.zero-skill` files and/or `.zip` skill packs at once (drag-and-drop onto
  the Teach tab works too). Each package is integrity-verified; duplicates
  are skipped and reported, per-file failures never block the rest.
- **Teach Mode in-app UI**: Settings → **Teach Mode** tab (also tray →
  **Teach Mode…**, or say “teach mode kholo”) to create, preview, run,
  delete, export and import taught skills — previously CLI-only.
- **Unified policy engine** (`zero_app/policy.py`): risk tiers and one
  allow/confirm/deny decision API shared by voice, MCP, phone remote,
  routines and plugins; secret-scrubbed JSONL audit timeline;
  generalized checkpoint/undo journal.
- **Teach Mode 2.0** (`zero_app/teach_mode.py`): semantic workflow steps
  (app + role + element text + intent, coordinate fallback), replay
  planning with ambiguity detection, and `.zero-skill` packages with
  SHA-256 integrity and optional HMAC signing/verification.
- **MCP client + app skills** (`zero_app/mcp_client.py`, `zero_app/skills.py`):
  stdio JSON-RPC client with discovery cache and write-tool policy;
  GitHub/Gmail/Calendar/Notion skill definitions and an English+Hinglish
  router. No credentials are bundled; servers are opt-in templates.
- **Privacy centre** (`zero_app/privacy.py`): local-only hard gate for cloud
  providers, per-app capture consent, PII/secret redaction, and a
  data-flow ledger recording which provider received screenshot/audio/text
  (metadata only, never payloads).
- **Memory vault** (`zero_app/memory_vault.py`): approved preferences,
  searchable task history, per-app notes, forget/export/delete-all —
  all inspectable and user-controlled.
- **Platform CLI** (`python -m zero_app.cli`): `privacy`, `memory`,
  `skills`, `teach`, `mcp`, and `audit` commands.
- **Grounding v2** (`zero_app/grounding.py`): multi-signal element ranking
  (text/role/state/source/proximity), Hinglish label synonyms, ambiguity
  detection instead of guessing, scene dedup, indexed lookup, click
  verification/recovery, and adaptive capture ROI. Benchmark:
  `scripts/bench_grounding_v2.py` reports accuracy@1, ambiguity and
  wrong-click rates, and p50/p95 latency.
- **Distribution foundations**: fixed release workflow, Inno Setup
  installer script, Winget manifest templates, opt-in update checker,
  first-run wizard state machine, and opt-in redacted crash diagnostics.
  Code signing still requires the maintainer's certificate (see
  `packaging/README.md`).

### Changed
- Sensitive actions (send/delete/pay/upload/run/agree) now confirm even in
  autonomous mode; ordinary actions remain instant. Per-effect overrides
  are the explicit opt-out.
- PII redaction in OCR is on by default.
- MCP write tools are policy-gated and annotated
  (`readOnlyHint`/`destructiveHint`); sensitive MCP actions require
  client-side user confirmation (`confirmed=true` after approval) unless
  `mcp_write_policy=allow`.
- Phone-remote session tokens expire (12h), can be rotated, and responses
  carry `nosniff`/`no-referrer` headers.
- Provider HTTP clients ignore ambient proxy environment
  (`trust_env=False`) for speed and robustness.

## v1.4.0
- Gemini 3.1 Flash-Lite default, Gemini Live fixes, bare-URL and
  minimize/maximize bypasses, website and README refresh.
