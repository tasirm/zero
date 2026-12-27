# Changelog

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
