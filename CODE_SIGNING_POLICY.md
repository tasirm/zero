# Code Signing Policy

Zero's Windows release binaries are intended to be code-signed through
[SignPath Foundation](https://signpath.org), which provides free code
signing for qualifying open-source projects.

Free code signing provided by SignPath.io, certificate by SignPath Foundation

> **Current status:** the v1.5.1 release is **unsigned** (Windows
> SmartScreen may warn: *More info → Run anyway*). Signed builds start
> once the SignPath Foundation application is approved and the signing
> step is enabled in the release workflow. This page will be updated
> when the first signed release ships.

## Roles

| Role | Person |
| --- | --- |
| Author | Tasir ([@tasirm](https://github.com/tasirm)) |
| Reviewer | Tasir ([@tasirm](https://github.com/tasirm)) |
| Approver | Tasir ([@tasirm](https://github.com/tasirm)) |

Zero is currently a single-maintainer project, so all three roles are
held by the maintainer. Contributions from others land through pull
requests reviewed by the maintainer before merge.

## How signing works

- **Only release binaries built by GitHub Actions are signed.** The
  exe is built from this repository's source on GitHub-hosted runners
  by `.github/workflows/release.yml`, uploaded as a workflow artifact,
  and submitted to SignPath through the GitHub trusted build system
  (`signpath/github-action-submit-signing-request`). Locally built
  binaries are never signed.
- **Every signing request requires manual approval** by the approver
  named above before SignPath signs the artifact. There is no
  automatic signing.
- **Multi-factor authentication (MFA)** is required for the
  maintainer's GitHub and SignPath accounts.
- The signed exe and its SHA-256 checksum are attached to the
  corresponding [GitHub Release](https://github.com/tasirm/zero/releases).
  The publisher name shown by Windows for SignPath Foundation-signed
  builds is "SignPath Foundation".

## Privacy

Zero is local-first. Telemetry, update checks, and crash diagnostics
are **opt-in and off by default**; screenshots and audio leave the
machine only for a provider the user explicitly configured. See
`SECURITY.md` for the full safety and privacy model.

## Terms

Signing is subject to the SignPath Foundation conditions for
open-source projects: <https://signpath.org/terms.html>
