"""First-run wizard state machine (UI-agnostic).

The Qt layer renders whatever step :class:`FirstRunWizard` is on; this
module owns the step order, per-step validation, injectable hardware
probes, JSON persistence, and the summary dict that maps the user's
choices onto ``AppConfig`` field names (see ``zero_app/config.py``).

Steps: welcome -> mic -> screen -> model -> privacy -> hotkey -> done.

Privacy defaults are conservative: telemetry, update checks, and crash
reports all default to **off** and are only enabled by an explicit choice.
The model step supports a local-only mode that refuses non-loopback
endpoints, so "nothing leaves this machine" is enforceable, not a label.

Pure standard library; probes are injected by the caller.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union
from urllib.parse import urlparse


class Step(str, Enum):
    WELCOME = "welcome"
    MIC = "mic"
    SCREEN = "screen"
    MODEL = "model"
    PRIVACY = "privacy"
    HOTKEY = "hotkey"
    DONE = "done"


STEP_ORDER: tuple[Step, ...] = (
    Step.WELCOME,
    Step.MIC,
    Step.SCREEN,
    Step.MODEL,
    Step.PRIVACY,
    Step.HOTKEY,
    Step.DONE,
)

# Steps the user may skip without satisfying validation.
SKIPPABLE_STEPS = frozenset({Step.MIC, Step.HOTKEY})


class StepStatus(str, Enum):
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    detail: str = ""


Probe = Callable[[], ProbeResult]


def _unconfigured_probe(name: str) -> Probe:
    def probe() -> ProbeResult:
        return ProbeResult(False, f"{name} probe not configured; confirm manually or skip")

    return probe


@dataclass
class WizardProbes:
    """Injectable hardware/permission probes (real ones live in the UI layer)."""

    mic: Probe = field(default_factory=lambda: _unconfigured_probe("microphone"))
    screen: Probe = field(default_factory=lambda: _unconfigured_probe("screen capture"))


PROVIDER_MODES = ("cloud", "local-only", "demo")

DEFAULT_CHOICES: dict[str, Any] = {
    # mic step
    "mic_enabled": True,
    "mic_confirmed": False,  # user says "my mic works" when no probe ran
    # screen step
    "screen_capture_enabled": True,
    "screen_consent": False,
    # model step
    "provider_mode": "cloud",  # cloud | local-only | demo
    "provider": "gemini:gemini-3.1-flash-lite",
    "local_base_url": "http://127.0.0.1:11434/v1",
    "local_model": "qwen2.5vl:7b",
    # privacy step (all opt-ins default OFF)
    "privacy_acknowledged": False,
    "telemetry_opt_in": False,
    "update_check_opt_in": False,
    "crash_report_opt_in": False,
    # hotkey step
    "talk_hotkey": "Ctrl+Space",
    "autostart": False,
}

_MODIFIERS = {"ctrl", "control", "alt", "shift", "win", "meta", "super"}
_NAMED_KEYS = {
    "space", "enter", "return", "tab", "esc", "escape", "backspace", "delete",
    "insert", "home", "end", "pageup", "pagedown", "up", "down", "left",
    "right", "capslock", "numlock", "scrolllock", "pause", "printscreen",
} | {f"f{i}" for i in range(1, 25)}


def validate_hotkey(hotkey: str) -> Optional[str]:
    """Return an error message, or ``None`` when the hotkey is acceptable."""
    if not isinstance(hotkey, str) or not hotkey.strip():
        return "hotkey must not be empty"
    parts = [p.strip().lower() for p in hotkey.split("+") if p.strip()]
    if len(parts) < 2:
        return "hotkey needs at least one modifier (e.g. Ctrl+Space)"
    modifiers, key = parts[:-1], parts[-1]
    if any(m not in _MODIFIERS for m in modifiers):
        return f"unknown modifier in hotkey: {hotkey!r}"
    if len(set(modifiers)) != len(modifiers):
        return f"duplicate modifier in hotkey: {hotkey!r}"
    if key in _MODIFIERS:
        return "hotkey must end with a non-modifier key"
    if not (key in _NAMED_KEYS or re.fullmatch(r"[a-z0-9]", key)):
        return f"unknown key in hotkey: {hotkey!r}"
    return None


def is_loopback_url(url: str) -> bool:
    """True for http(s) URLs whose host is loopback (127.0.0.0/8, ::1, localhost)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return host == "localhost" or host == "::1" or host.startswith("127.")


@dataclass
class FirstRunWizard:
    """State machine for the first-run wizard; persists to JSON if given a path."""

    state_path: Optional[Union[str, Path]] = None
    probes: WizardProbes = field(default_factory=WizardProbes)
    choices: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_CHOICES))
    current_step: Step = Step.WELCOME
    statuses: dict[Step, StepStatus] = field(
        default_factory=lambda: {step: StepStatus.PENDING for step in STEP_ORDER}
    )
    errors: dict[Step, list[str]] = field(default_factory=dict)
    probe_results: dict[Step, ProbeResult] = field(default_factory=dict)
    completed: bool = False

    # -- choices -----------------------------------------------------------
    def set_choice(self, key: str, value: Any) -> None:
        if key not in DEFAULT_CHOICES:
            raise KeyError(f"unknown wizard choice: {key!r}")
        self.choices[key] = value

    def update_choices(self, values: Mapping[str, Any]) -> None:
        for key, value in values.items():
            self.set_choice(key, value)

    # -- probes ------------------------------------------------------------
    def run_probe(self, step: Step) -> ProbeResult:
        """Run the injected probe for ``step`` (mic/screen) and remember it."""
        if step is Step.MIC:
            result = self.probes.mic()
        elif step is Step.SCREEN:
            result = self.probes.screen()
        else:
            raise ValueError(f"step {step.value!r} has no probe")
        if not isinstance(result, ProbeResult):  # tolerate plain bools
            result = ProbeResult(bool(result))
        self.probe_results[step] = result
        return result

    # -- validation --------------------------------------------------------
    def validate_step(self, step: Step) -> list[str]:
        """Return validation errors for a step (empty list means it passes)."""
        c = self.choices
        if step is Step.WELCOME:
            return []
        if step is Step.MIC:
            if not c["mic_enabled"]:
                return []  # voice off is a valid choice
            probe = self.probe_results.get(Step.MIC)
            if probe is not None and probe.ok:
                return []
            if c["mic_confirmed"]:
                return []
            detail = f" ({probe.detail})" if probe and probe.detail else ""
            return [f"microphone not verified{detail}; test it, confirm manually, disable voice, or skip"]
        if step is Step.SCREEN:
            if not c["screen_capture_enabled"]:
                return []
            if not c["screen_consent"]:
                return ["screen capture needs explicit consent (or disable screen capture)"]
            probe = self.probe_results.get(Step.SCREEN)
            if probe is not None and not probe.ok:
                return [f"screen capture probe failed: {probe.detail or 'permission denied'}"]
            return []
        if step is Step.MODEL:
            mode = c["provider_mode"]
            if mode not in PROVIDER_MODES:
                return [f"provider_mode must be one of {PROVIDER_MODES}, got {mode!r}"]
            if mode == "demo":
                return []
            if mode == "cloud":
                provider = str(c["provider"] or "")
                if ":" not in provider or provider.split(":", 1)[0] in ("ollama", "lmstudio", "custom", "fake"):
                    return ["cloud mode needs a cloud provider spec like 'gemini:<model>'"]
                return []
            # local-only: enforce loopback so nothing can leave the machine
            if not is_loopback_url(str(c["local_base_url"] or "")):
                return ["local-only mode requires a loopback URL (e.g. http://127.0.0.1:11434/v1)"]
            if not str(c["local_model"] or "").strip():
                return ["local-only mode needs a local model name"]
            return []
        if step is Step.PRIVACY:
            if not c["privacy_acknowledged"]:
                return ["privacy summary must be acknowledged to continue"]
            return []
        if step is Step.HOTKEY:
            error = validate_hotkey(str(c["talk_hotkey"] or ""))
            return [error] if error else []
        if step is Step.DONE:
            unfinished = [
                s.value
                for s in STEP_ORDER[:-1]
                if self.statuses[s] not in (StepStatus.PASSED, StepStatus.SKIPPED)
            ]
            return [f"unfinished steps: {', '.join(unfinished)}"] if unfinished else []
        return [f"unknown step: {step!r}"]

    # -- navigation --------------------------------------------------------
    def advance(self) -> bool:
        """Validate the current step; on success mark it and move forward."""
        step = self.current_step
        errors = self.validate_step(step)
        self.errors[step] = errors
        if errors:
            self.statuses[step] = StepStatus.FAILED
            self.save()
            return False
        if step is Step.DONE:
            return self.complete()
        # A disabled feature counts as skipped, not passed.
        if (step is Step.MIC and not self.choices["mic_enabled"]) or (
            step is Step.SCREEN and not self.choices["screen_capture_enabled"]
        ):
            self.statuses[step] = StepStatus.SKIPPED
        else:
            self.statuses[step] = StepStatus.PASSED
        index = STEP_ORDER.index(step)
        self.current_step = STEP_ORDER[min(index + 1, len(STEP_ORDER) - 1)]
        self.save()
        return True

    def back(self) -> bool:
        index = STEP_ORDER.index(self.current_step)
        if index == 0 or self.completed:
            return False
        self.current_step = STEP_ORDER[index - 1]
        self.save()
        return True

    def skip(self) -> bool:
        """Skip the current step if it is skippable (mic, hotkey)."""
        step = self.current_step
        if step not in SKIPPABLE_STEPS:
            return False
        self.statuses[step] = StepStatus.SKIPPED
        self.errors[step] = []
        index = STEP_ORDER.index(step)
        self.current_step = STEP_ORDER[min(index + 1, len(STEP_ORDER) - 1)]
        self.save()
        return True

    def complete(self) -> bool:
        """Finish the wizard; only valid on the done step with all steps settled."""
        if self.current_step is not Step.DONE:
            return False
        errors = self.validate_step(Step.DONE)
        self.errors[Step.DONE] = errors
        if errors:
            self.statuses[Step.DONE] = StepStatus.FAILED
            self.save()
            return False
        self.statuses[Step.DONE] = StepStatus.PASSED
        self.completed = True
        self.save()
        return True

    @property
    def progress(self) -> float:
        """Fraction of steps passed or skipped, 0.0-1.0."""
        settled = sum(
            1 for s in STEP_ORDER if self.statuses[s] in (StepStatus.PASSED, StepStatus.SKIPPED)
        )
        return settled / len(STEP_ORDER)

    # -- config summary ----------------------------------------------------
    def config_summary(self) -> dict[str, Any]:
        """Choices mapped onto AppConfig field names, plus first-run opt-ins.

        Top-level keys are real ``AppConfig`` fields so the caller can apply
        them directly; opt-ins that have no config field yet live under
        ``"first_run"`` for the caller to persist alongside.
        """
        c = self.choices
        mode = c["provider_mode"]
        if mode == "local-only":
            provider = f"ollama:{c['local_model']}"
            base_url = str(c["local_base_url"])
        elif mode == "demo":
            provider, base_url = "fake:demo", ""
        else:
            provider, base_url = str(c["provider"]), ""
        summary: dict[str, Any] = {
            "provider": provider,
            "custom_llm_base_url": base_url,
            "talk_hotkey": str(c["talk_hotkey"]),
            "auto_start_windows": bool(c["autostart"]),
            "onboarding_done": bool(self.completed),
            "first_run": {
                "provider_mode": mode,
                "mic_enabled": bool(c["mic_enabled"]),
                "screen_capture_enabled": bool(c["screen_capture_enabled"]),
                "screen_consent": bool(c["screen_consent"]),
                "telemetry_opt_in": bool(c["telemetry_opt_in"]),
                "update_check_opt_in": bool(c["update_check_opt_in"]),
                "crash_report_opt_in": bool(c["crash_report_opt_in"]),
            },
        }
        if not c["mic_enabled"]:
            summary["stt_backend"] = "off"
        if not c["screen_capture_enabled"]:
            summary["capture_scope"] = "app"
        return summary

    # -- persistence -------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "current_step": self.current_step.value,
            "completed": self.completed,
            "choices": dict(self.choices),
            "statuses": {step.value: status.value for step, status in self.statuses.items()},
            "probe_results": {
                step.value: {"ok": result.ok, "detail": result.detail}
                for step, result in self.probe_results.items()
            },
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        state_path: Optional[Union[str, Path]] = None,
        probes: Optional[WizardProbes] = None,
    ) -> "FirstRunWizard":
        wizard = cls(state_path=state_path, probes=probes or WizardProbes())
        choices = data.get("choices")
        if isinstance(choices, Mapping):
            wizard.choices.update({k: v for k, v in choices.items() if k in DEFAULT_CHOICES})
        try:
            wizard.current_step = Step(str(data.get("current_step", Step.WELCOME.value)))
        except ValueError:
            wizard.current_step = Step.WELCOME
        statuses = data.get("statuses")
        if isinstance(statuses, Mapping):
            for key, value in statuses.items():
                try:
                    wizard.statuses[Step(str(key))] = StepStatus(str(value))
                except ValueError:
                    continue
        probe_results = data.get("probe_results")
        if isinstance(probe_results, Mapping):
            for key, value in probe_results.items():
                if isinstance(value, Mapping):
                    try:
                        wizard.probe_results[Step(str(key))] = ProbeResult(
                            bool(value.get("ok")), str(value.get("detail", ""))
                        )
                    except ValueError:
                        continue
        wizard.completed = bool(data.get("completed"))
        return wizard

    def save(self) -> None:
        if not self.state_path:
            return
        path = Path(self.state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @classmethod
    def load_or_new(
        cls,
        state_path: Union[str, Path],
        probes: Optional[WizardProbes] = None,
    ) -> "FirstRunWizard":
        """Resume a persisted wizard, or start fresh if missing/corrupt."""
        try:
            data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls(state_path=state_path, probes=probes or WizardProbes())
        if not isinstance(data, dict):
            return cls(state_path=state_path, probes=probes or WizardProbes())
        return cls.from_dict(data, state_path=state_path, probes=probes)
