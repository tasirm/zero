# SignPath Foundation setup (maintainer checklist)

Goal: free Authenticode signing for Zero's Windows exe via
[SignPath Foundation](https://signpath.org), so GitHub Release builds
stop looking like unknown-publisher downloads. Until this is approved
and enabled, releases stay unsigned (v1.5.1 included) and SmartScreen
may warn.

Already done in the repo:

- [x] `LICENSE` — MIT (OSI-approved, required by SignPath)
- [x] `CODE_SIGNING_POLICY.md` — roles, manual approval, attribution
- [x] README links the policy and carries the attribution line
- [x] A prior release exists (v1.5.1) in the form to be signed
- [x] Builds run fully automated on GitHub-hosted runners
      (`.github/workflows/release.yml`)

## 1. Accounts and MFA

- [ ] Enable MFA on the GitHub account `tasirm`
      (Settings → Password and authentication).
- [ ] Create a SignPath account and enable MFA there too.

## 2. Apply to SignPath Foundation

- [ ] Apply for the free open-source plan at <https://signpath.org>
      (see conditions: <https://signpath.org/terms.html>).
- [ ] Provide: repository `https://github.com/tasirm/zero`, license
      **MIT**, homepage <https://askzero.vercel.app>, a short
      description (local-first voice & screen desktop agent for
      Windows; English/Hinglish; policy-gated actions; opt-in
      telemetry off by default), and maintainer identity.
- [ ] Wait for review/approval. Acceptance is discretionary; answer
      any questions about what Zero does (it controls the desktop at
      the user's request — it is not a hacking/security-circumvention
      tool; destructive actions require confirmation).

## 3. Configure SignPath

- [ ] Install the **SignPath GitHub App** and grant it access to
      `tasirm/zero` (required for audit-log evaluation).
- [ ] In SignPath, add the predefined **GitHub.com** trusted build
      system to the organization and link it to the Zero project.
- [ ] Create the **project** (slug e.g. `zero`) and a **signing
      policy** (slug e.g. `release-signing`) with **manual approval**
      by Tasir for every request.
- [ ] Create an **artifact configuration** for the release exe. The
      workflow uploads the exe as a GitHub Actions artifact (a ZIP
      containing `Zero-<version>-windows-x64.exe`), so the root
      element is `<zip-file>` with the exe inside set to be signed
      (Authenticode). Note its slug (or use the project default).
- [ ] Create a dedicated CI user with **submitter** permission only,
      and generate its API token.

## 4. GitHub secrets and variables

Repo → Settings → Secrets and variables → Actions. Names only here —
never commit values, never paste them in chat:

| Kind | Name | Value |
| --- | --- | --- |
| Secret | `SIGNPATH_API_TOKEN` | API token of the submitter CI user |
| Variable | `SIGNPATH_ORGANIZATION_ID` | SignPath organization ID |
| Variable | `SIGNPATH_PROJECT_SLUG` | e.g. `zero` |
| Variable | `SIGNPATH_SIGNING_POLICY_SLUG` | e.g. `release-signing` |
| Variable | `SIGNPATH_ARTIFACT_CONFIGURATION_SLUG` | artifact config slug (optional if default) |

The signing steps are gated on `vars.SIGNPATH_ORGANIZATION_ID != ''`,
so unsigned builds keep working until these exist.

## 5. Apply the workflow change

Muse's GitHub App cannot push `.github/workflows/*`, so the updated
workflow is delivered as a ready-to-apply file
(`release-signpath.yml`). Tasir or Antigravity copies it over
`.github/workflows/release.yml` on a branch and opens a PR. The change
vs. the current workflow:

1. The staged exe is uploaded on its own as artifact
   `Zero-unsigned` (id `upload-unsigned`) before signing — SignPath
   requires the artifact to exist on GitHub first, uploaded with
   `actions/upload-artifact` v4+.
2. `signpath/github-action-submit-signing-request@v3` submits it with
   `wait-for-completion: true` and
   `output-artifact-directory: signed`. Inputs verified against
   <https://docs.signpath.io/trusted-build-systems/github>:
   `api-token`, `organization-id`, `project-slug`,
   `signing-policy-slug`, `artifact-configuration-slug`,
   `github-artifact-id`, `wait-for-completion`,
   `output-artifact-directory`.
3. The signed exe replaces the staged one, the SHA-256 is recomputed
   over the **signed** file, and only then is the release asset
   attached. When SignPath is not configured, the unsigned exe is
   attached exactly as today.
4. `permissions` gains `actions: read` (the action reads job details
   and downloads the artifact).

Snippet (the full file is in `release-signpath.yml`):

```yaml
      - name: Upload unsigned exe for signing
        id: upload-unsigned
        if: vars.SIGNPATH_ORGANIZATION_ID != ''
        uses: actions/upload-artifact@v7
        with:
          name: Zero-unsigned
          path: release/Zero-${{ steps.version.outputs.version }}-windows-x64.exe
          if-no-files-found: error

      - name: Sign exe with SignPath
        if: vars.SIGNPATH_ORGANIZATION_ID != ''
        uses: signpath/github-action-submit-signing-request@v3
        with:
          api-token: ${{ secrets.SIGNPATH_API_TOKEN }}
          organization-id: ${{ vars.SIGNPATH_ORGANIZATION_ID }}
          project-slug: ${{ vars.SIGNPATH_PROJECT_SLUG }}
          signing-policy-slug: ${{ vars.SIGNPATH_SIGNING_POLICY_SLUG }}
          artifact-configuration-slug: ${{ vars.SIGNPATH_ARTIFACT_CONFIGURATION_SLUG }}
          github-artifact-id: ${{ steps.upload-unsigned.outputs.artifact-id }}
          wait-for-completion: true
          output-artifact-directory: signed
          wait-for-completion-timeout-in-seconds: 3600
```

Note the longer wait timeout: manual approval means the workflow
pauses until Tasir approves the request in SignPath.

## 6. First signed release

- [ ] Merge the workflow PR, set the secrets/variables, tag the next
      release (e.g. `v1.5.2`).
- [ ] When the workflow reaches the signing step, approve the request
      in SignPath.
- [ ] Verify: download the release exe, check Properties → Digital
      Signatures shows **SignPath Foundation**, and the `.sha256`
      matches the signed file.
- [ ] Update `CODE_SIGNING_POLICY.md` status and the release notes;
      keep the attribution line: "Free code signing provided by
      SignPath.io, certificate by SignPath Foundation".
