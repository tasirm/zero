"""Mapped-skill replay executor.

Runs a TeachWorkflow containing mapped (tapped-coordinate) steps safely:
before any mapped click, the recorded app window must be found, brought to
the foreground and fully maximized (when it was maximized at record time);
if the window cannot be found, replay stops instead of clicking blindly.
Coordinates resolve through normalized scaling (teach_mode.scale_mapped_point)
so resolution/DPI/monitor changes still land on the same relative spot.

All side effects are injected (drive, window provider, policy/confirm
callbacks, semantic-step runner) so the logic is unit-testable off Windows.
Semantic (non-mapped) steps are handed to ``run_semantic`` — in the app that
is submit_task, i.e. the normal routing/policy path. Mapped clicks/types go
through the same DriveInput the engine uses, gated by ``policy_check``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from .teach_mode import SemanticStep, TeachWorkflow, scale_mapped_point

__all__ = ["MappedReplayResult", "MappedReplayExecutor", "SENSITIVE_LABELS"]

SENSITIVE_LABELS = ("send", "delete", "pay", "buy", "purchase", "upload",
                    "agree", "confirm payment", "place order", "submit")


@dataclass
class MappedReplayResult:
    ok: bool
    completed: int = 0
    message: str = ""
    warnings: list[str] = field(default_factory=list)
    points: list[tuple[int, int]] = field(default_factory=list)


class MappedReplayExecutor:
    """Execute mapped/mixed workflows with maximize + policy gates.

    window_provider(app, title) -> dict|None with keys:
        hwnd, rect, title, app, maximized
    ensure_maximized(window) -> dict|None: focus+maximize, return fresh
        window dict (or None on failure).
    policy_check(step) -> "allow" | "confirm" | "deny"
    confirm(step) -> bool (only called when policy says confirm and the
        step was not pre-approved)
    """

    def __init__(
        self,
        drive: Any,
        window_provider: Callable[[str, str], Optional[Mapping[str, Any]]],
        ensure_maximized: Callable[[Mapping[str, Any]], Optional[Mapping[str, Any]]],
        policy_check: Optional[Callable[[SemanticStep], str]] = None,
        confirm: Optional[Callable[[SemanticStep], bool]] = None,
        run_semantic: Optional[Callable[[str], None]] = None,
        sleep: Callable[[float], None] = time.sleep,
        preapproved: bool = False,
        step_delay_s: float = 0.35,
    ) -> None:
        self.drive = drive
        self.window_provider = window_provider
        self.ensure_maximized = ensure_maximized
        self.policy_check = policy_check or (lambda step: "allow")
        self.confirm = confirm or (lambda step: False)
        self.run_semantic = run_semantic
        self.sleep = sleep
        self.preapproved = preapproved
        self.step_delay_s = step_delay_s

    def _gate(self, step: SemanticStep) -> Optional[str]:
        """Return an error message if the step must not run."""
        decision = self.policy_check(step)
        if decision == "deny":
            return f"blocked by policy: {step.intent}"
        if decision == "confirm" and not self.preapproved:
            if not self.confirm(step):
                return f"not confirmed: {step.intent}"
        return None

    def run(self, workflow: TeachWorkflow) -> MappedReplayResult:
        result = MappedReplayResult(ok=True)
        current_window: Optional[Mapping[str, Any]] = None
        current_key = ""
        for step in workflow.steps:
            if step.mapped is not None:
                mp = step.mapped
                key = f"{mp.app}|{mp.window_title}"
                if key != current_key or current_window is None:
                    window = self.window_provider(mp.app, mp.window_title)
                    if window is None:
                        result.ok = False
                        result.message = (
                            f"Stopped: could not find the "
                            f"{mp.app or mp.window_title or 'recorded'} window "
                            f"for step '{step.element_text or step.intent}'. "
                            "Open/maximize that app and run again — "
                            "Zero will not click blindly.")
                        return result
                    if mp.maximized and not window.get("maximized"):
                        fresh = self.ensure_maximized(window)
                        if fresh is None:
                            result.ok = False
                            result.message = (
                                f"Stopped: could not maximize the "
                                f"{mp.app or 'recorded'} window. Maximize it "
                                "manually and run again.")
                            return result
                        window = fresh
                    # Mapped points assume recorded zoom (100%): reset
                    # browser zoom with Ctrl+0 before clicking. Known
                    # non-browser zoom mismatch that we cannot reset
                    # stops replay instead of clicking at wrong scale.
                    known_zoom = window.get("zoom_percent")
                    is_browser = any(b in (mp.app or "").lower() for b in
                                     ("chrome", "msedge", "edge", "firefox",
                                      "brave", "opera", "vivaldi"))
                    if is_browser and mp.zoom_percent == 100:
                        self.drive.press("ctrl+0")
                        if self.step_delay_s:
                            self.sleep(self.step_delay_s)
                    elif known_zoom is not None and int(known_zoom) != mp.zoom_percent:
                        result.ok = False
                        result.message = (
                            f"Stopped: window zoom is {int(known_zoom)}% but "
                            f"this skill was mapped at {mp.zoom_percent}%. "
                            f"Set zoom to {mp.zoom_percent}% and run again.")
                        return result
                    current_window, current_key = window, key
                rect = current_window.get("rect") or mp.window_rect
                if tuple(int(v) for v in rect) != mp.window_rect:
                    result.warnings.append(
                        f"window size differs from recording for "
                        f"'{step.element_text}'; using normalized scaling")
                err = self._gate(step)
                if err:
                    result.ok = False
                    result.message = f"Stopped: {err}"
                    return result
                point = scale_mapped_point(mp, rect)
                result.points.append(point)
                if step.action == "scroll_at":
                    dy = int(float(step.value or "-5"))
                    self.drive.scroll(point[0], point[1], dx=0, dy=dy)
                else:
                    self.drive.click(point[0], point[1])
            elif step.origin == "mapped" and step.action == "type":
                err = self._gate(step)
                if err:
                    result.ok = False
                    result.message = f"Stopped: {err}"
                    return result
                hwnd = int((current_window or {}).get("hwnd") or 0)
                try:
                    self.drive.type_text(step.value, check_hwnd=hwnd)
                except TypeError:
                    self.drive.type_text(step.value)
            elif step.origin == "mapped" and step.action == "press":
                err = self._gate(step)
                if err:
                    result.ok = False
                    result.message = f"Stopped: {err}"
                    return result
                self.drive.press(step.value)
            elif step.origin == "mapped" and step.action == "wait":
                try:
                    self.sleep(max(0.0, float(step.value or 0)))
                except ValueError:
                    pass
            else:
                if self.run_semantic is None:
                    result.ok = False
                    result.message = (
                        f"Stopped: semantic step '{step.intent}' has no "
                        "runner configured.")
                    return result
                self.run_semantic(step.intent)
                # Semantic steps may change the foreground app.
                current_window, current_key = None, ""
            result.completed += 1
            if self.step_delay_s:
                self.sleep(self.step_delay_s)
        result.message = (f"Completed {result.completed} steps"
                          + (f" ({len(result.warnings)} warning(s))"
                             if result.warnings else ""))
        return result
