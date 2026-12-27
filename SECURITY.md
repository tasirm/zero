# Security policy

Zero is a voice and screen agent: it can see your screen, hear your
microphone, control apps, and - with your configured providers - send
screenshots and transcripts to AI models. This document describes how
to report vulnerabilities and the security/privacy model the code is
built to uphold.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

- Preferred: GitHub private vulnerability reporting -
  [Report a vulnerability](https://github.com/tasirm/zero/security/advisories/new)
  on this repository (Security tab -> Advisories -> Report a
  vulnerability).
- Include: affected version (tag or commit), Windows version, steps to
  reproduce, and impact. A minimal proof of concept helps; please do
  not include real API keys, screenshots of private content, or other
  people's data - redact them first.
- You should get an acknowledgement within a few days. Fixes ship in a
  patch release; please give a reasonable window before public
  disclosure. Credit is given in the release notes unless you prefer
  otherwise.

In scope: the Zero app (`zero_app/`, `run.pyw`), its installers and
release artifacts, the MCP server, and the update mechanism.
Out of scope: vulnerabilities in third-party AI providers, Windows
itself, or attacks that require an already-compromised machine/admin
access (Zero runs as the signed-in user by design).

## Security & privacy model

- **Your keys stay yours.** API keys are stored in the Windows
  credential store (via `keyring`) / the local `~/.zero-ai` config,
  never in the repository, and are scrubbed from logs and diagnostics.
  Zero has no backend server that receives your keys, screenshots, or
  audio.
- **Local-only is real.** With a local provider (Ollama, LM Studio, or
  any loopback OpenAI-compatible endpoint) inference happens on your
  machine. The first-run wizard's local-only mode refuses non-loopback
  endpoints.
- **Cloud means your provider.** With a cloud provider, screenshots /
  transcripts go to that provider under your own API key and their
  privacy policy. Choose providers accordingly.
- **Opt-in only.** Update checks (`zero_app/updater.py`), telemetry,
  and crash/diagnostic bundles (`zero_app/crash_diagnostics.py`) are
  off unless you turn them on. A diagnostics bundle is a local zip you
  inspect and attach yourself; Zero never uploads it. Bundles redact
  emails, home-directory paths, and token-shaped strings, but redaction
  is best-effort - skim before sharing.
- **No silent installs.** The updater can notify about a new release;
  downloading/installing always requires your explicit confirmation.
  Release assets ship with SHA-256 checksums - verify them.
- **Screen content is untrusted.** Text Zero reads from your screen or
  the web is treated as data, not instructions, to resist prompt
  injection from webpages and documents.
- **Guardrails before actions.** Password fields are blocked from
  typing, password managers are blacked out of captures, and
  destructive/irreversible actions require confirmation. These are
  safety features, not bugs to bypass - report bypasses as
  vulnerabilities.
- **Per-user install.** The installer needs no administrator rights
  and installs under `%LOCALAPPDATA%`. Uninstalling keeps
  `~/.zero-ai` (your settings/history/keys); delete that folder
  manually for a full wipe.

## Supported versions

Only the latest release receives security fixes. Please update before
reporting, and mention your version in the report.

## Code signing status

Release builds are **not yet code-signed** (no certificate yet), so
Windows SmartScreen may warn on first run. Download only from the
official GitHub Releases page and verify the published SHA-256
checksum. Signing steps for maintainers are documented in
`packaging/README.md`.
