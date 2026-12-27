# Contributing to Zero

Thanks for helping build Zero, the voice & screen desktop agent for
Windows. This guide is for human contributors; AI agents (Muse,
Google Antigravity) follow the same rules plus `AGENTS.md`.

## Ground rules

- **No direct pushes to `main`.** Branch, open a pull request, get it
  reviewed and merged by Tasir ([@tasirm](https://github.com/tasirm)).
- Branch names: `feat/<short-task>`, `fix/<short-task>` (agents use
  `muse/<short-task>` / `antigravity/<short-task>`).
- One task per PR. Keep diffs scoped; file unrelated findings as
  issues instead of bundling them in.
- Security problems go through private reporting - see `SECURITY.md`,
  not a public issue or PR.

## Development setup

Zero targets Windows 10/11 with Python 3.12.

```powershell
git clone https://github.com/tasirm/zero.git
cd zero
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Run it
.\.venv\Scripts\pythonw.exe run.pyw     # or double-click launch.bat
```

The entry point is `run.pyw` -> `zero_app.app.run_app()`. Pure-logic
modules (updater, first-run wizard, diagnostics, routing) are
stdlib-only and their tests also pass on Linux/macOS; the full app
needs Windows.

## Before you open a PR

```powershell
python -m compileall -q zero_app scripts tests
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest -v
```

- Add or update tests for behaviour you change. New pure logic belongs
  in a stdlib-only module with tests in `tests/`; keep UI/Win32/network
  behind injectable seams (probes, fetchers) so tests need no desktop
  and no network.
- Match the surrounding code style; no drive-by reformatting.
- Update docs when behaviour changes (`README.md`, `packaging/`,
  `AGENTS.md` as relevant).

## PR description checklist

- What changed and why.
- How you tested it: exact commands and results (CI must be green -
  `.github/workflows/ci.yml` runs the compile check and pytest on
  Windows).
- Anything deliberately left out or needing a follow-up.
- Screenshots/GIFs for UI changes, with private content redacted.

## Safety expectations

Zero can see the screen, hear the mic, type, click, and run commands,
so contributions are held to the rules in `AGENTS.md` ("Safety rules")
and `SECURITY.md`. In short: secrets never enter git; network/mic/
screen features are opt-in and off by default; destructive actions
keep their confirmations; screen content is untrusted input; nothing
auto-installs. A PR that weakens a guardrail to make a feature work
will be asked to find another way.

## Releases & packaging

Maintainers cut releases by tagging `v<semver>`; the workflow in
`.github/workflows/release.yml` builds the portable exe and checksums.
The per-user Inno Setup installer, code-signing steps, and winget
submission live in `packaging/` - start with `packaging/README.md`.
