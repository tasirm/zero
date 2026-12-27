# Packaging & releasing Zero

How Zero gets from source to a downloadable Windows build.

| Artifact | Built by | For |
| --- | --- | --- |
| `Zero-<version>-windows-x64.exe` (+ `.sha256`) | `.github/workflows/release.yml` on a `v*` tag | Portable download, GitHub Release asset |
| `Zero-<version>-setup.exe` (+ `.sha256`) | `packaging/build_installer.ps1` + `packaging/zero.iss` | Per-user installer, winget |
| winget manifests | `packaging/winget/` templates | `winget install Tasir.Zero` |

The entrypoint is **`run.pyw`** (windowless). There is no `main.py`.
Versioning is semantic (`MAJOR.MINOR.PATCH[-prerelease]`); the git tag
(`v1.5.0`) is the source of truth for a release build, and the same
version string must be used for the installer, the release assets, and
the winget manifests.

## Portable exe (CI)

Push a tag:

```powershell
git tag v1.5.0
git push origin v1.5.0
```

The release workflow installs `requirements.txt`, builds `run.pyw` with
PyInstaller (`--onefile --windowed`, `assets/zero.ico`, `assets/`
bundled as data, all `zero_app` submodules collected, lazy third-party
imports named explicitly), stages `Zero-<version>-windows-x64.exe` with
a SHA-256 checksum file, uploads both as a workflow artifact, and
attaches both to the GitHub Release. A manual `workflow_dispatch` run
produces the artifact without publishing a release.

Keep the PyInstaller flag list in the workflow and in
`build_installer.ps1` in sync - they are the same build.

## Installer (local / release machine)

Prerequisites: Python 3.12 on PATH, and
[Inno Setup 6](https://jrsoftware.org/isinfo.php)
(`winget install JRSoftware.InnoSetup`).

```powershell
.\packaging\build_installer.ps1 -Version 1.5.0
```

This builds `dist\Zero.exe`, then compiles `packaging/zero.iss` into
`dist\Zero-1.5.0-setup.exe` plus its `.sha256`. Without Inno Setup the
script still produces the portable exe and says how to install Inno
Setup (`-RequireInstaller` makes that a hard failure;
`-SkipPyInstaller` re-packages an existing `dist\Zero.exe`).

The installer is **per-user**: no administrator rights, installs to
`%LOCALAPPDATA%\Programs\Zero`, Start Menu shortcut, optional Desktop
shortcut, optional autostart (Startup-folder shortcut, unchecked by
default), and a standard uninstaller. Uninstalling removes the app but
**keeps** `%USERPROFILE%\.zero-ai` (config, history, stored keys), so
upgrades and reinstalls do not lose user data. The Inno `AppId` GUID in
`zero.iss` must never change - it identifies upgrades and the winget
`ProductCode`.

`zero.iss` takes the version as `/DMyAppVersion=<semver>`; the
`0.0.0-dev` default in the script is a placeholder for local test
builds only, never for a published release.

## Code signing (not yet configured - no certificate)

**No code-signing certificate is available yet, so current builds are
unsigned** and Windows SmartScreen will warn on first run
("Windows protected your PC" -> *More info* -> *Run anyway*). Do not
claim builds are signed until this section is actually wired up.

Once a certificate exists (OV, EV, or Azure Trusted Signing - see
`packaging/winget/README.md` for the SmartScreen trade-offs), sign with
`signtool.exe` from the Windows SDK, with an RFC 3161 timestamp:

```powershell
# 1. Sign the portable exe BEFORE Inno Setup packages it.
signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 `
  /f path\to\certificate.pfx /p <password-from-secret-store> dist\Zero.exe

# 2. Build the installer (build_installer.ps1 -SkipPyInstaller), then sign it.
signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 `
  /f path\to\certificate.pfx /p <password-from-secret-store> dist\Zero-1.5.0-setup.exe

# 3. Verify both signatures and timestamps.
signtool verify /pa /v dist\Zero.exe
signtool verify /pa /v dist\Zero-1.5.0-setup.exe
```

Rules:

- Sign **after** the final byte change: any rebuild invalidates the
  signature, and the `.sha256` files must be regenerated afterwards.
- The certificate and its password never go in the repository. Locally
  they live outside the checkout; in CI they come from GitHub Actions
  secrets or a signing service, injected only into the signing step.
- Prefer a hardware-token / cloud-HSM certificate (required for EV and
  for new OV certificates) over an exportable `.pfx` file.
- Alternatively, configure Inno Setup's `SignTool` directive in
  `zero.iss` so ISCC signs the installer automatically - but the inner
  `Zero.exe` must still be signed first, by the step above.

## winget

See `packaging/winget/README.md`: fill the `__PLACEHOLDER__` values
from a published release, `winget validate`, test-install, then submit
to `microsoft/winget-pkgs` (or use `wingetcreate`).

## Update checks

`zero_app/updater.py` checks GitHub Releases only when the user opts
in, compares semantic versions, prefers the installer/exe asset, and
never installs without explicit confirmation. Publishing a release
with the versioned exe/installer and `.sha256` assets above is all the
updater needs; prerelease tags (e.g. `v1.6.0-beta.1`, marked
pre-release on GitHub) are only offered on the prerelease channel.
