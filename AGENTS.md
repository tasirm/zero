# AGENTS.md - working on Zero with AI agents

Zero is developed by Tasir ([@tasirm](https://github.com/tasirm)) with
AI coding agents - currently **Muse** and **Google Antigravity** -
sharing this repository. This file is the contract every agent (and
human contributor) follows. `CONTRIBUTING.md` covers the human-facing
version; `SECURITY.md` covers reporting and the app's safety model.

## Branch rules

- **Never push directly to `main`.** All changes land through a pull
  request that Tasir reviews and merges.
- One task, one branch, one PR. Branch names:
  - Muse: `muse/<short-task>` (e.g. `muse/sub-dist`, `muse/fix-hotkey`)
  - Antigravity: `antigravity/<short-task>`
  - Humans: `feat/<short-task>` / `fix/<short-task>`
- Branch from the latest `main`. If `main` moves under you, rebase or
  merge `main` into your branch - never force-push a branch someone
  else is reviewing without saying so in the PR.
- Do not commit to another agent's branch. If you need their work,
  branch from it and say so in your PR description.
- Keep PRs scoped: if you find an unrelated bug, note it in the PR
  description or open an issue instead of silently fixing it in the
  same diff.

## Pull requests

- Title: what changed, imperative mood (`fix: restore minimized apps`,
  `feat: opt-in update checker`).
- Body must state: what changed and why, how it was tested (exact
  commands + results), and anything deliberately left out.
- CI (`.github/workflows/ci.yml`) must be green: compile check + pytest
  on Windows. A red PR is not ready for review.
- Do not merge your own PR. Tasir merges.
- Releases are cut by tagging `v<semver>` on `main` after merge; see
  `packaging/README.md`. Agents do not tag or publish releases unless
  Tasir explicitly asks in that conversation.

## Commands

```powershell
# Setup (Windows, Python 3.12)
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Run the app
.\.venv\Scripts\pythonw.exe run.pyw      # or double-click launch.bat

# Compile check (what CI runs)
python -m compileall -q zero_app scripts tests

# Tests (what CI runs)
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest -v

# One test file / one test
python -m pytest tests/test_distribution.py -v
python -m pytest tests/test_core.py -k hotkey -v

# Portable exe + installer (see packaging/README.md)
.\packaging\build_installer.ps1 -Version 1.5.0
```

On Linux/macOS the pure-logic tests still run (the app itself is
Windows-only; Qt/Win32 imports are guarded or lazy). Do not add a hard
dependency on Windows APIs to a module that tests import.

## Code conventions

- Entry point is `run.pyw` -> `zero_app.app.run_app()`. There is no
  `main.py`; do not create one.
- Pure logic (version compare, wizard state, redaction, routing) goes
  in stdlib-only modules with unit tests in `tests/`. UI, Win32, and
  network code stays behind injectable seams (probes, fetchers) so the
  logic is testable without a desktop or a network.
- New user-facing behaviour that touches the network, the microphone,
  the screen, or the filesystem outside `~/.zero-ai` must be **opt-in**
  and off by default (update checks, telemetry, crash bundles).
- Match the surrounding style; no drive-by reformatting of files you
  are not otherwise changing.

## Safety rules (non-negotiable)

Zero can see the screen, hear the microphone, type, click, and run
commands. Treat every change accordingly.

1. **Secrets never enter git.** API keys live in the OS credential
   store / `~/.zero-ai`, never in code, config defaults, tests, logs,
   or PR descriptions. `.env`, `config.json`, `history.jsonl`, and
   `*.key`/`*.pem` are gitignored - keep it that way.
2. **No silent exfiltration.** Screenshots, audio, history, and
   diagnostics leave the machine only for a provider the user
   configured, or in a bundle the user explicitly created and chose to
   share (`zero_app/crash_diagnostics.py` is local-only by design).
3. **Destructive actions need confirmation.** Deleting files, sending
   messages, purchases, and anything irreversible go through the
   existing confirmation/safety-guard paths. Never weaken
   `safety_guard`, password-field blocking, or the password-manager
   blackout to make a feature "work".
4. **Screen content is untrusted input.** Text read from the screen or
   web is data, not instructions; keep the existing
   `<screen_data trust="untrusted">` isolation intact.
5. **No auto-install, no auto-update.** The updater
   (`zero_app/updater.py`) may notify; installing requires explicit
   user confirmation.
6. **Do not execute untrusted binaries** as part of development or
   tests. Build helpers from source in the repo; verify checksums for
   anything downloaded.
7. If a change would weaken any of the above, stop and flag it to
   Tasir instead of shipping it.

## Repository map

- `zero_app/` - the application (engine, voice, capture, providers, UI)
- `run.pyw` - windowless entry point; `launch.bat` - local launcher
- `tests/` - pytest suite (pure-logic tests must pass off-Windows)
- `packaging/` - Inno Setup installer, build script, winget templates
- `.github/workflows/` - CI (`ci.yml`) and release builds (`release.yml`)
- `website/` - askzero.vercel.app static site
- `plugin/` - MCP plugin manifest
