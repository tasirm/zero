# winget submission for Tasir.Zero

Templates for publishing Zero to the Windows Package Manager
(`winget install Tasir.Zero`). The three YAML files in this folder are
**templates**: every `__PLACEHOLDER__` must be replaced with the values
from a real, published GitHub Release before submitting. Never submit
them as-is.

## Prerequisites

- A published GitHub Release `v<version>` on `tasirm/zero` containing
  `Zero-<version>-setup.exe` (built by `packaging/build_installer.ps1`)
  and its `.sha256` file. The installer URL must stay stable and public.
- Ideally a code-signed installer (see "Code signing / SmartScreen"
  below). winget accepts unsigned installers, but users get a
  SmartScreen warning, and each new unsigned binary starts with zero
  reputation.

## Fill in the templates

For a release `1.5.0` (example):

1. `__VERSION__` -> `1.5.0` in all three files.
2. `__RELEASE_DATE_YYYY-MM-DD__` -> the release date, e.g. `2026-01-15`.
3. `__SHA256_OF_INSTALLER__` -> the SHA-256 from
   `Zero-1.5.0-setup.exe.sha256`, uppercase hex, no filename.
4. `__LICENSE__` -> the repository's actual license identifier once a
   license is chosen (e.g. `MIT`). Do not invent one.

## Validate locally

```powershell
winget validate --manifest packaging\winget
winget install --manifest packaging\winget   # test install on a clean VM/user
winget uninstall Tasir.Zero                  # confirm clean removal
```

`winget validate` catches schema errors; the test install catches wrong
hashes, wrong silent switches, and a mismatched `ProductCode` (the
`{AppId}_is1` uninstall key from `packaging/zero.iss`).

## Submit to winget-pkgs

The community repository is
[microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs).
Manifests live at `manifests/t/Tasir/Zero/<version>/`.

Easiest path - [wingetcreate](https://github.com/microsoft/winget-create):

```powershell
winget install Microsoft.WingetCreate
wingetcreate update Tasir.Zero --version 1.5.0 `
  --urls https://github.com/tasirm/zero/releases/download/v1.5.0/Zero-1.5.0-setup.exe
# first submission instead: wingetcreate new <installer-url>
```

`wingetcreate` downloads the installer, computes the hash, and opens
the pull request for you. Manual path: fork `microsoft/winget-pkgs`,
copy the three filled-in YAML files to
`manifests/t/Tasir/Zero/<version>/`, and open a PR. Automated
validation installs the package in a sandbox; a human moderator may
review the first submission. Every later release needs a new version
folder / PR - automate it in the release workflow once signing exists.

## Code signing / SmartScreen

- **Unsigned** builds trigger "Windows protected your PC" (SmartScreen)
  on first run; users must click *More info -> Run anyway*. winget
  installs also surface this. This is the current state: no certificate
  is available yet, so releases are unsigned.
- An **OV (Organization Validation) code-signing certificate** signs
  the binaries, but SmartScreen reputation still has to be earned per
  certificate over downloads/time.
- An **EV (Extended Validation) certificate** (or Microsoft's Azure
  Trusted Signing, where eligible) gets SmartScreen reputation
  immediately.
- Sign **both** `dist\Zero.exe` (before Inno Setup packages it) and
  `Zero-<version>-setup.exe`, always with an RFC 3161 timestamp so
  signatures stay valid after the certificate expires. Exact `signtool`
  commands are in `packaging/README.md`.
- Never commit a certificate or its password to the repository. In CI,
  keep it in GitHub Actions secrets / a signing service, and rotate it
  if it is ever exposed. A leaked signing key means anyone can ship
  malware "signed by Zero".
