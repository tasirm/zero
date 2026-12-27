"""Pure-logic tests for distribution: updater, first-run wizard, diagnostics.

No network, no Qt, no Windows APIs: fetchers and probes are injected.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from zero_app.crash_diagnostics import create_bundle, redact_text, scrub_config, tail_text
from zero_app.first_run import (
    FirstRunWizard,
    ProbeResult,
    Step,
    StepStatus,
    WizardProbes,
    is_loopback_url,
    validate_hotkey,
)
from zero_app.updater import (
    UpdateChecker,
    UpdateInfo,
    is_newer,
    parse_release,
    parse_version,
    select_latest,
    verify_sha256,
)

# ---------------------------------------------------------------------------
# Semver
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("v1.4.0", "1.4.0"),
        ("1.4", "1.4.0"),
        ("2", "2.0.0"),
        ("v1.5.0-beta.1", "1.5.0-beta.1"),
        ("1.5.0+build.42", "1.5.0"),
        ("  v0.1.2  ", "0.1.2"),
    ],
)
def test_parse_version(text, expected):
    assert str(parse_version(text)) == expected


@pytest.mark.parametrize("text", ["", "latest", "v1.x.0", "1.2.3.4", "v-1.0.0", "1.0.0-"])
def test_parse_version_rejects_garbage(text):
    with pytest.raises(ValueError):
        parse_version(text)


def test_version_ordering():
    ordered = [
        "0.9.9",
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
        "1.0.0",
        "1.0.1",
        "1.2.0",
        "2.0.0",
    ]
    versions = [parse_version(v) for v in ordered]
    assert versions == sorted(reversed(versions))
    assert parse_version("1.0.0") == parse_version("v1.0.0+ci")
    assert is_newer("v1.5.0", "1.4.9")
    assert not is_newer("1.4.0", "1.4.0")
    assert not is_newer("1.4.0-beta.1", "1.4.0")


# ---------------------------------------------------------------------------
# Updater
# ---------------------------------------------------------------------------


def _release(tag, prerelease=False, assets=None, draft=False):
    return {
        "tag_name": tag,
        "name": f"Zero {tag}",
        "html_url": f"https://github.com/tasirm/zero/releases/tag/{tag}",
        "prerelease": prerelease,
        "draft": draft,
        "published_at": "2026-01-01T00:00:00Z",
        "body": "notes",
        "assets": assets
        if assets is not None
        else [
            {
                "name": f"Zero-{tag.lstrip('v')}-setup.exe",
                "browser_download_url": f"https://example.invalid/{tag}/setup.exe",
                "size": 12345,
            },
            {
                "name": f"Zero-{tag.lstrip('v')}-setup.exe.sha256",
                "browser_download_url": f"https://example.invalid/{tag}/setup.exe.sha256",
                "size": 80,
            },
        ],
    }


def test_parse_release_picks_installer_and_checksum():
    info = parse_release(_release("v1.5.0"))
    assert info is not None
    assert info.version == "1.5.0"
    assert info.asset_name == "Zero-1.5.0-setup.exe"
    assert info.download_url.endswith("/setup.exe")
    assert info.checksum_url.endswith(".sha256")
    assert info.asset_size == 12345
    assert parse_release(_release("nightly")) is None
    assert parse_release(_release("v9.9.9", draft=True)) is None


def test_select_latest_respects_channel():
    releases = [_release("v1.4.0"), _release("v1.5.0-beta.1", prerelease=True), _release("v1.4.1")]
    assert select_latest(releases, "stable").version == "1.4.1"
    assert select_latest(releases, "prerelease").version == "1.5.0-beta.1"
    with pytest.raises(ValueError):
        select_latest(releases, "nightly")


def test_checker_is_opt_in_and_never_fetches_when_off():
    calls = []

    def fetcher(url, headers):
        calls.append(url)
        return _release("v2.0.0")

    checker = UpdateChecker("1.4.0", fetcher=fetcher)  # opt_in defaults False
    assert checker.check() is None
    assert calls == []


def test_checker_finds_update_and_sends_headers():
    seen = {}

    def fetcher(url, headers):
        seen["url"], seen["headers"] = url, headers
        return json.dumps(_release("v1.5.0")).encode()

    checker = UpdateChecker("1.4.0", opt_in=True, fetcher=fetcher)
    info = checker.check()
    assert isinstance(info, UpdateInfo)
    assert info.version == "1.5.0"
    assert seen["url"].endswith("/repos/tasirm/zero/releases/latest")
    assert "Zero-Desktop-AI/1.4.0" in seen["headers"]["User-Agent"]


def test_checker_no_update_when_current_is_newest():
    checker = UpdateChecker("1.5.0", opt_in=True, fetcher=lambda u, h: _release("v1.5.0"))
    assert checker.check() is None
    assert checker.last_error is None


def test_checker_prerelease_channel_uses_list_endpoint():
    def fetcher(url, headers):
        assert url.endswith("/releases?per_page=20")
        return [_release("v1.4.0"), _release("v1.5.0-beta.1", prerelease=True)]

    checker = UpdateChecker("1.4.0", channel="prerelease", opt_in=True, fetcher=fetcher)
    assert checker.check().version == "1.5.0-beta.1"


def test_checker_failure_returns_none_and_records_error():
    def fetcher(url, headers):
        raise OSError("network down")

    checker = UpdateChecker("1.4.0", opt_in=True, fetcher=fetcher)
    assert checker.check() is None
    assert "network down" in checker.last_error


def test_checker_cache_avoids_refetch_until_interval(tmp_path):
    calls = []
    now = [1_000_000.0]

    def fetcher(url, headers):
        calls.append(url)
        return _release("v1.5.0")

    checker = UpdateChecker(
        "1.4.0",
        opt_in=True,
        fetcher=fetcher,
        cache_path=tmp_path / "update-cache.json",
        check_interval_s=3600,
        clock=lambda: now[0],
    )
    assert checker.check().version == "1.5.0"
    assert checker.check().version == "1.5.0"  # served from cache
    assert len(calls) == 1
    now[0] += 3601  # cache expires
    assert checker.check().version == "1.5.0"
    assert len(calls) == 2
    assert checker.check(force=True).version == "1.5.0"
    assert len(calls) == 3


def test_checker_cache_remembers_no_update(tmp_path):
    calls = []

    def fetcher(url, headers):
        calls.append(url)
        return _release("v1.4.0")

    checker = UpdateChecker(
        "1.4.0", opt_in=True, fetcher=fetcher, cache_path=tmp_path / "c.json", clock=lambda: 5.0
    )
    assert checker.check() is None
    assert checker.check() is None
    assert len(calls) == 1


def test_install_requires_explicit_confirmation():
    checker = UpdateChecker("1.4.0", opt_in=True)
    info = parse_release(_release("v1.5.0"))
    installed = []
    assert checker.approve_install(info, confirm=None, installer=installed.append) is False
    assert checker.approve_install(info, confirm=lambda i: False, installer=installed.append) is False
    assert installed == []
    assert checker.approve_install(info, confirm=lambda i: True, installer=installed.append) is True
    assert installed == [info]


def test_verify_sha256(tmp_path):
    target = tmp_path / "Zero-setup.exe"
    target.write_bytes(b"fake installer bytes")
    digest = hashlib.sha256(b"fake installer bytes").hexdigest()
    assert verify_sha256(target, digest)
    assert verify_sha256(target, f"{digest}  Zero-setup.exe")
    assert not verify_sha256(target, "0" * 64)
    assert not verify_sha256(target, "not-a-digest")


def test_checker_rejects_bad_inputs():
    with pytest.raises(ValueError):
        UpdateChecker("not-a-version")
    with pytest.raises(ValueError):
        UpdateChecker("1.0.0", channel="beta")
    with pytest.raises(ValueError):
        UpdateChecker("1.0.0", repo="no-slash")


# ---------------------------------------------------------------------------
# First-run wizard
# ---------------------------------------------------------------------------


def _happy_wizard(**kwargs):
    probes = WizardProbes(
        mic=lambda: ProbeResult(True, "mic ok"),
        screen=lambda: ProbeResult(True, "capture ok"),
    )
    wizard = FirstRunWizard(probes=probes, **kwargs)
    wizard.update_choices({"screen_consent": True, "privacy_acknowledged": True})
    return wizard


def test_wizard_happy_path_completes():
    wizard = _happy_wizard()
    assert wizard.current_step is Step.WELCOME
    assert wizard.advance()  # welcome -> mic
    wizard.run_probe(Step.MIC)
    assert wizard.advance()  # mic -> screen
    wizard.run_probe(Step.SCREEN)
    assert wizard.advance()  # screen -> model
    assert wizard.advance()  # model (cloud default) -> privacy
    assert wizard.advance()  # privacy -> hotkey
    assert wizard.advance()  # hotkey -> done
    assert wizard.current_step is Step.DONE
    assert wizard.advance()  # completes
    assert wizard.completed
    assert wizard.progress == 1.0
    summary = wizard.config_summary()
    assert summary["provider"] == "gemini:gemini-3.1-flash-lite"
    assert summary["onboarding_done"] is True
    assert summary["talk_hotkey"] == "Ctrl+Space"
    # Opt-ins default OFF.
    assert summary["first_run"]["telemetry_opt_in"] is False
    assert summary["first_run"]["update_check_opt_in"] is False
    assert summary["first_run"]["crash_report_opt_in"] is False


def test_wizard_mic_requires_probe_confirmation_or_skip():
    wizard = FirstRunWizard()  # default probes are unconfigured
    wizard.advance()
    assert wizard.current_step is Step.MIC
    assert not wizard.advance()
    assert wizard.statuses[Step.MIC] is StepStatus.FAILED
    assert wizard.errors[Step.MIC]
    wizard.set_choice("mic_confirmed", True)
    assert wizard.advance()


def test_wizard_mic_can_be_disabled_or_skipped():
    wizard = FirstRunWizard()
    wizard.advance()
    wizard.set_choice("mic_enabled", False)
    assert wizard.advance()
    assert wizard.statuses[Step.MIC] is StepStatus.SKIPPED
    assert wizard.config_summary()["stt_backend"] == "off"

    wizard2 = FirstRunWizard()
    wizard2.advance()
    assert wizard2.skip()
    assert wizard2.statuses[Step.MIC] is StepStatus.SKIPPED
    assert not wizard2.skip()  # screen is not skippable


def test_wizard_screen_requires_consent():
    wizard = _happy_wizard()
    wizard.set_choice("screen_consent", False)
    wizard.advance()
    wizard.run_probe(Step.MIC)
    wizard.advance()
    assert wizard.current_step is Step.SCREEN
    assert not wizard.advance()
    wizard.set_choice("screen_capture_enabled", False)
    assert wizard.advance()
    assert wizard.config_summary()["capture_scope"] == "app"


def test_wizard_local_only_enforces_loopback():
    wizard = _happy_wizard()
    wizard.update_choices(
        {"provider_mode": "local-only", "local_base_url": "https://api.example.com/v1"}
    )
    assert wizard.validate_step(Step.MODEL)
    wizard.set_choice("local_base_url", "http://127.0.0.1:11434/v1")
    assert wizard.validate_step(Step.MODEL) == []
    summary = wizard.config_summary()
    assert summary["provider"].startswith("ollama:")
    assert summary["custom_llm_base_url"] == "http://127.0.0.1:11434/v1"
    assert summary["first_run"]["provider_mode"] == "local-only"


def test_wizard_cloud_and_demo_modes():
    wizard = _happy_wizard()
    wizard.set_choice("provider", "ollama:qwen2.5vl:7b")
    assert wizard.validate_step(Step.MODEL)  # local spec in cloud mode
    wizard.set_choice("provider_mode", "demo")
    assert wizard.validate_step(Step.MODEL) == []
    assert wizard.config_summary()["provider"] == "fake:demo"
    wizard.set_choice("provider_mode", "carrier-pigeon")
    assert wizard.validate_step(Step.MODEL)


def test_wizard_privacy_and_hotkey_validation():
    wizard = _happy_wizard()
    wizard.set_choice("privacy_acknowledged", False)
    assert wizard.validate_step(Step.PRIVACY)
    wizard.set_choice("talk_hotkey", "Space")
    assert wizard.validate_step(Step.HOTKEY)
    wizard.set_choice("talk_hotkey", "Ctrl+Alt+Z")
    assert wizard.validate_step(Step.HOTKEY) == []


@pytest.mark.parametrize(
    "hotkey,ok",
    [
        ("Ctrl+Space", True),
        ("ctrl+shift+f9", True),
        ("Alt+1", True),
        ("Space", False),
        ("Ctrl+Ctrl+Space", False),
        ("Ctrl+Shift", False),
        ("Banana+Space", False),
        ("", False),
    ],
)
def test_validate_hotkey(hotkey, ok):
    assert (validate_hotkey(hotkey) is None) is ok


@pytest.mark.parametrize(
    "url,ok",
    [
        ("http://127.0.0.1:11434/v1", True),
        ("http://localhost:1234/v1", True),
        ("http://[::1]:8080/v1", True),
        ("https://api.openai.com/v1", False),
        ("http://192.168.1.10:11434/v1", False),
        ("not a url", False),
        ("", False),
    ],
)
def test_is_loopback_url(url, ok):
    assert is_loopback_url(url) is ok


def test_wizard_back_and_unknown_choice():
    wizard = _happy_wizard()
    assert not wizard.back()
    wizard.advance()
    assert wizard.back()
    assert wizard.current_step is Step.WELCOME
    with pytest.raises(KeyError):
        wizard.set_choice("launch_missiles", True)


def test_wizard_persistence_round_trip(tmp_path):
    state = tmp_path / "first-run.json"
    wizard = _happy_wizard(state_path=state)
    wizard.advance()
    wizard.run_probe(Step.MIC)
    wizard.advance()
    assert state.exists()
    resumed = FirstRunWizard.load_or_new(state)
    assert resumed.current_step is Step.SCREEN
    assert resumed.statuses[Step.MIC] is StepStatus.PASSED
    assert resumed.choices["screen_consent"] is True
    assert resumed.probe_results[Step.MIC].ok

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{nope", encoding="utf-8")
    fresh = FirstRunWizard.load_or_new(corrupt)
    assert fresh.current_step is Step.WELCOME
    assert not fresh.completed


def test_wizard_cannot_complete_early():
    wizard = _happy_wizard()
    assert not wizard.complete()  # still on welcome
    wizard.current_step = Step.DONE
    assert not wizard.complete()  # steps unfinished
    assert wizard.errors[Step.DONE]


# ---------------------------------------------------------------------------
# Crash diagnostics
# ---------------------------------------------------------------------------


def test_redact_text_covers_emails_paths_and_tokens():
    text = (
        "user tasir@example.com at C:\\Users\\tasir\\Documents\\notes.txt "
        "and /home/tasir/.zero-ai/config.json "
        "Authorization: Bearer abc123.def456 "
        "api_key=sk-1234567890abcdefghij "
        "google AIzaSyA1234567890abcdefghijklmnopqrstu "
        "gh ghp_1234567890abcdefghijklmnopqrstuv "
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart "
        "url https://user:hunter2@example.com/x?api_key=sekrit&ok=1"
    )
    out = redact_text(text)
    for secret in (
        "tasir@example.com",
        "tasir\\Documents",
        "/home/tasir",
        "abc123.def456",
        "sk-1234567890abcdefghij",
        "AIzaSyA1234567890abcdefghijklmnopqrstu",
        "ghp_1234567890abcdefghijklmnopqrstuv",
        "eyJhbGciOiJIUzI1NiJ9",
        "hunter2",
        "sekrit",
    ):
        assert secret not in out, secret
    assert "[redacted]" in out
    assert "ok=1" in out


def test_scrub_config_drops_secrets_and_counts_collections():
    config = {
        "provider": "gemini:gemini-3.1-flash-lite",
        "gemini_api_key": "sk-should-not-appear-123456",
        "custom_llm_base_url": "http://user:pass@127.0.0.1:1234/v1?key=sekrit",
        "blocked_apps": ["bank.exe", "vault.exe"],
        "macros": [{"name": "email mum", "steps": ["..."]}],
        "strictly_free_mode": True,
        "frame_max_width": 1280,
        "wake_word": "hey zero, mail tasir@example.com",
    }
    scrubbed = scrub_config(config)
    blob = json.dumps(scrubbed)
    assert "sk-should-not-appear" not in blob
    assert "tasir@example.com" not in blob
    assert "sekrit" not in blob and "pass@" not in blob
    assert scrubbed["gemini_api_key"] == "[redacted]"
    assert scrubbed["custom_llm_base_url"] == "http://127.0.0.1:1234"
    assert scrubbed["blocked_apps"] == {"count": 2}
    assert scrubbed["macros"] == {"count": 1}
    assert scrubbed["provider"] == "gemini:gemini-3.1-flash-lite"
    assert scrubbed["strictly_free_mode"] is True
    assert scrub_config(None) == {}


def test_tail_text_bounds_and_scrubs(tmp_path):
    log = tmp_path / "history.jsonl"
    log.write_text("\n".join(f"line {i} tasir@example.com" for i in range(500)), encoding="utf-8")
    tail = tail_text(log, max_lines=5)
    assert len(tail.splitlines()) == 5
    assert "line 499" in tail
    assert "tasir@example.com" not in tail
    assert tail_text(tmp_path / "missing.log") == ""


def test_bundle_requires_opt_in(tmp_path):
    dest = tmp_path / "bundle.zip"
    assert create_bundle(dest, opt_in=False, config={"provider": "x:y"}) is None
    assert not dest.exists()


def test_bundle_contents_are_scrubbed(tmp_path):
    history = tmp_path / "history.jsonl"
    history.write_text('{"cmd": "email tasir@example.com", "key": "sk-1234567890abcdefghij"}\n', encoding="utf-8")
    crash = tmp_path / "crash.log"
    crash.write_text("Traceback in C:\\Users\\tasir\\zero\\app.py\n", encoding="utf-8")
    dest = tmp_path / "out" / "zero-diagnostics.zip"
    result = create_bundle(
        dest,
        opt_in=True,
        config={"provider": "gemini:gemini-3.1-flash-lite", "api_token": "sekrit-value"},
        history_path=history,
        crash_log_path=crash,
        app_version="1.5.0",
    )
    assert result == dest and dest.exists()
    with zipfile.ZipFile(dest) as bundle:
        names = set(bundle.namelist())
        assert names == {"README.txt", "manifest.json", "config-summary.json", "history-tail.txt", "crash-tail.txt"}
        manifest = json.loads(bundle.read("manifest.json"))
        assert manifest["app_version"] == "1.5.0"
        assert manifest["python_version"]
        assert manifest["os"]
        everything = "\n".join(bundle.read(name).decode() for name in names)
    for secret in ("tasir@example.com", "sk-1234567890abcdefghij", "sekrit-value", "Users\\tasir"):
        assert secret not in everything, secret


def test_bundle_tolerates_missing_files(tmp_path):
    dest = tmp_path / "bundle.zip"
    result = create_bundle(
        dest,
        opt_in=True,
        history_path=tmp_path / "no-history.jsonl",
        crash_log_path=tmp_path / "no-crash.log",
    )
    assert result == dest
    with zipfile.ZipFile(dest) as bundle:
        assert bundle.read("history-tail.txt") == b""
        assert json.loads(bundle.read("config-summary.json")) == {}
