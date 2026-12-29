"""Live desktop feed engine: keyframe selection, privacy gates, backpressure.

Skydive-style "watch my screen live" support, built honestly on what Zero
already has:

* ``capture.ScreenCapturer.grab()`` produces frame-like objects (``jpeg``,
  ``width``/``height``, ``target_exe``/``target_title``) — this module accepts
  those, PIL images, or raw/encoded bytes, and never captures anything itself.
* ``gemini_live.GeminiLiveSession`` already streams frames over a websocket,
  so a *realtime* provider exists; screenshot APIs are keyframe-only.
  :func:`capability_for` / :func:`resolve_mode` make that distinction explicit
  and report any fallback instead of silently pretending to stream.
* ``privacy.PrivacyCenter`` is the gate: local-only refuses cloud providers,
  per-app capture consent can pause the feed, and every emitted frame is
  recorded in the data-flow ledger (metadata only, never the payload).

Design rules
------------
* **Opt-in, off by default.** :class:`LiveFeedConfig` defaults to
  ``enabled=False``; the engine refuses to start while disabled.
* **Pure differencing core.** Perceptual hashes, tile-grid diffing and ROI
  extraction are PIL-only and unit-testable on any OS. No Qt, no Windows APIs,
  no network code in this module.
* **Never block capture.** Frames enter a bounded queue; when it is full the
  oldest frame is dropped (and counted), the capture thread never waits.
* **Visible state.** :attr:`LiveFeedEngine.indicator_text` is ``LIVE`` /
  ``PAUSED`` / ``OFF`` so the UI can always show whether the screen is being
  shared. Auto-stop on max duration, frame budget, or optional idle timeout.

Gemini Live integration note: ``GeminiLiveSession`` currently owns its frame
pump internally (``_frame_pump`` grabs from the capturer itself) and exposes
no public ``send_frame``. Wiring this engine to it therefore needs a small
parent-side change — either give the session a public ``send_frame(jpeg)``
and wrap it in :class:`SessionSinkAdapter`, or let the session keep pumping
and use this engine only for keyframe providers. This module deliberately
contains no fake websocket code.
"""

from __future__ import annotations

import io
import queue
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from PIL import Image, ImageChops

from .privacy import PrivacyCenter, PrivacyError, is_cloud_provider, provider_vendor

__all__ = [
    "Rect",
    "FrameSignature",
    "FrameDiff",
    "average_hash",
    "difference_hash",
    "hamming_distance",
    "coerce_image",
    "frame_signature",
    "diff_signatures",
    "diff_frames",
    "merge_rois",
    "LiveFeedConfig",
    "LiveFeedStats",
    "SelectorDecision",
    "KeyframeSelector",
    "ProviderCapability",
    "ModeResolution",
    "capability_for",
    "resolve_mode",
    "RealtimeSink",
    "KeyframeSink",
    "CallbackSink",
    "CollectingSink",
    "SessionSinkAdapter",
    "LiveFeedEvent",
    "LiveFeedEngine",
    "EVENT_KINDS",
]

EVENT_KINDS = frozenset({
    "started", "keyframe", "heartbeat", "paused_blocked_app", "resumed",
    "budget_exhausted", "max_duration", "stopped", "error",
})

_MODES = ("keyframe", "realtime", "off")
# Tile means are on a 0..255 scale; below this a tile is cursor-blink/clock noise.
_DEFAULT_TILE_THRESHOLD = 8.0
_SIGNATURE_SCALE = 8  # signature pixels per tile edge


# ---------------------------------------------------------------------------
# Geometry + differencing core (pure, PIL only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rect:
    """Axis-aligned rectangle in original frame pixel coordinates."""

    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    def union(self, other: "Rect") -> "Rect":
        x = min(self.x, other.x)
        y = min(self.y, other.y)
        return Rect(x, y, max(self.right, other.right) - x,
                    max(self.bottom, other.bottom) - y)


def coerce_image(source: Any, size: Optional[tuple[int, int]] = None) -> Image.Image:
    """Return a PIL image from a PIL image, encoded/raw bytes, or frame-like.

    * PIL ``Image`` -> itself
    * ``bytes`` + ``size=(w, h)`` -> raw RGB pixels of that size
    * ``bytes`` without size -> decoded as an encoded image (JPEG/PNG)
    * object with ``.jpeg`` / ``.image`` attributes (e.g. ``CapturedFrame``)
    """
    if isinstance(source, Image.Image):
        return source
    if isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
        if size is not None:
            return Image.frombytes("RGB", (int(size[0]), int(size[1])), raw)
        img = Image.open(io.BytesIO(raw))
        img.load()
        return img
    image = getattr(source, "image", None)
    if isinstance(image, Image.Image):
        return image
    jpeg = getattr(source, "jpeg", None)
    if jpeg:
        return coerce_image(bytes(jpeg))
    raise TypeError(f"cannot coerce {type(source).__name__} to an image")


def _flat_pixels(image: Image.Image) -> list[int]:
    """Return grayscale pixel values without triggering Pillow 14 getdata() deprecation."""
    getter = getattr(image, "get_flattened_data", None)
    if callable(getter):
        return list(getter())
    return list(image.getdata())


def average_hash(image: Any, hash_size: int = 8) -> int:
    """Average (aHash) perceptual hash as an int of ``hash_size**2`` bits."""
    gray = coerce_image(image).convert("L").resize(
        (hash_size, hash_size), Image.Resampling.BILINEAR)
    pixels = _flat_pixels(gray)
    mean = sum(pixels) / len(pixels)
    value = 0
    for px in pixels:
        value = (value << 1) | (1 if px >= mean else 0)
    return value


def difference_hash(image: Any, hash_size: int = 8) -> int:
    """Difference (dHash) perceptual hash: horizontal gradient signs."""
    gray = coerce_image(image).convert("L").resize(
        (hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = _flat_pixels(gray)
    stride = hash_size + 1
    value = 0
    for row in range(hash_size):
        base = row * stride
        for col in range(hash_size):
            value = (value << 1) | (1 if pixels[base + col] > pixels[base + col + 1] else 0)
    return value


def hamming_distance(a: int, b: int) -> int:
    return bin(int(a) ^ int(b)).count("1")


@dataclass(frozen=True)
class FrameSignature:
    """Compact grayscale signature of a frame, cheap to diff repeatedly."""

    gray: bytes            # (tile_cols*scale) x (tile_rows*scale) grayscale
    sig_width: int
    sig_height: int
    width: int             # original frame size
    height: int
    tile_cols: int
    tile_rows: int
    ahash: int = 0
    dhash: int = 0


def frame_signature(
    image: Any, tile_cols: int = 16, tile_rows: int = 9
) -> FrameSignature:
    img = coerce_image(image)
    sig_w, sig_h = tile_cols * _SIGNATURE_SCALE, tile_rows * _SIGNATURE_SCALE
    gray = img.convert("L").resize((sig_w, sig_h), Image.Resampling.BILINEAR)
    return FrameSignature(
        gray=gray.tobytes(), sig_width=sig_w, sig_height=sig_h,
        width=img.width, height=img.height,
        tile_cols=tile_cols, tile_rows=tile_rows,
        # Hashes from the small signature, not the full frame: same result
        # for change detection, a fraction of the cost.
        ahash=average_hash(gray), dhash=difference_hash(gray),
    )


@dataclass
class FrameDiff:
    """Result of diffing two frames. ``change_score`` is in [0, 1]."""

    change_score: float
    rois: list[Rect] = field(default_factory=list)
    changed_tiles: int = 0
    total_tiles: int = 0
    mean_abs_diff: float = 0.0   # 0..255, mean per-tile absolute difference
    hash_distance: int = 0       # dHash hamming distance, 0..64

    @property
    def changed_fraction(self) -> float:
        return self.changed_tiles / self.total_tiles if self.total_tiles else 0.0


def merge_rois(rects: list[Rect]) -> list[Rect]:
    """Merge overlapping or edge-adjacent rects until stable."""
    merged = [r for r in rects if r.w > 0 and r.h > 0]
    changed = True
    while changed:
        changed = False
        out: list[Rect] = []
        for rect in merged:
            for i, existing in enumerate(out):
                if (rect.x <= existing.right and existing.x <= rect.right
                        and rect.y <= existing.bottom and existing.y <= rect.bottom):
                    out[i] = existing.union(rect)
                    changed = True
                    break
            else:
                out.append(rect)
        merged = out
    return sorted(merged, key=lambda r: (r.y, r.x))


def diff_signatures(
    prev: FrameSignature,
    cur: FrameSignature,
    tile_threshold: float = _DEFAULT_TILE_THRESHOLD,
) -> FrameDiff:
    """Tile-grid diff of two signatures; ROIs are in ``cur`` frame pixels."""
    cols, rows = cur.tile_cols, cur.tile_rows
    total = cols * rows
    hash_dist = hamming_distance(prev.dhash, cur.dhash)
    if (prev.sig_width, prev.sig_height) != (cur.sig_width, cur.sig_height):
        # Geometry changed (resize / monitor switch): treat as full change.
        return FrameDiff(1.0, [Rect(0, 0, cur.width, cur.height)],
                         total, total, 255.0, hash_dist)
    a = Image.frombytes("L", (cur.sig_width, cur.sig_height), prev.gray)
    b = Image.frombytes("L", (cur.sig_width, cur.sig_height), cur.gray)
    # BOX-resizing the absolute difference to tile resolution gives the mean
    # absolute difference per tile, computed in C.
    tile_means = _flat_pixels(
        ImageChops.difference(a, b)
        .resize((cols, rows), Image.Resampling.BOX)
    )
    mean_abs = sum(tile_means) / total if total else 0.0
    tile_w = cur.width / cols
    tile_h = cur.height / rows
    rects: list[Rect] = []
    changed = 0
    for idx, mean in enumerate(tile_means):
        if mean > tile_threshold:
            changed += 1
            col, row = idx % cols, idx // cols
            x = int(round(col * tile_w))
            y = int(round(row * tile_h))
            rects.append(Rect(x, y,
                              int(round((col + 1) * tile_w)) - x,
                              int(round((row + 1) * tile_h)) - y))
    score = min(1.0, 0.65 * (changed / total if total else 0.0)
                + 0.35 * min(1.0, mean_abs / 24.0))
    return FrameDiff(score, merge_rois(rects), changed, total, mean_abs, hash_dist)


def diff_frames(
    prev: Any,
    cur: Any,
    tile_cols: int = 16,
    tile_rows: int = 9,
    tile_threshold: float = _DEFAULT_TILE_THRESHOLD,
) -> FrameDiff:
    """Diff two frames (PIL images, bytes, or frame-like objects)."""
    return diff_signatures(
        frame_signature(prev, tile_cols, tile_rows),
        frame_signature(cur, tile_cols, tile_rows),
        tile_threshold,
    )


# ---------------------------------------------------------------------------
# Configuration + stats
# ---------------------------------------------------------------------------

@dataclass
class LiveFeedConfig:
    """Live feed settings. Off by default; every limit is a hard stop."""

    enabled: bool = False
    mode: str = "keyframe"               # keyframe | realtime | off
    fps_cap: float = 2.0                 # absolute ceiling on emitted fps
    idle_fps: float = 0.2                # adaptive rate when screen is static
    active_fps: float = 2.0              # adaptive rate while screen changes
    max_duration_s: float = 300.0        # auto-stop after this long (<=0: none)
    frame_budget: int = 300              # max emitted frames (<=0: unlimited)
    min_change_score: float = 0.01       # change needed to emit a keyframe
    heartbeat_s: float = 15.0            # emit at least this often (<=0: off)
    roi_only: bool = False               # crop emitted jpeg to changed region
    queue_maxsize: int = 4               # bounded capture->worker queue
    idle_auto_stop_s: float = 0.0        # stop after this long w/o change (0: off)
    session_consent: bool = False        # user consented for this session ('ask' apps)
    jpeg_quality: int = 70
    tile_cols: int = 16
    tile_rows: int = 9
    poll_interval_s: Optional[float] = None  # capture pacing; None = derive

    def __post_init__(self) -> None:
        self.mode = str(self.mode or "keyframe").strip().lower()
        if self.mode not in _MODES:
            raise ValueError(f"mode must be one of {_MODES}, got {self.mode!r}")
        self.fps_cap = max(0.01, float(self.fps_cap))
        self.active_fps = min(self.fps_cap, max(0.01, float(self.active_fps)))
        self.idle_fps = min(self.active_fps, max(0.01, float(self.idle_fps)))
        self.min_change_score = min(1.0, max(0.0, float(self.min_change_score)))
        self.queue_maxsize = max(1, int(self.queue_maxsize))
        self.tile_cols = max(1, int(self.tile_cols))
        self.tile_rows = max(1, int(self.tile_rows))

    @classmethod
    def from_app_config(cls, app_config: Any) -> "LiveFeedConfig":
        """Build from the app config's ``live_feed_*`` fields (duck-typed)."""
        def get(name: str, default: Any) -> Any:
            value = getattr(app_config, name, default)
            return default if value is None else value

        max_minutes = float(get("live_feed_max_minutes", 5.0))
        fps_cap = float(get("live_feed_fps_cap", 2.0))
        return cls(
            enabled=bool(get("live_feed_enabled", False)),
            mode=str(get("live_feed_mode", "keyframe")),
            fps_cap=fps_cap,
            active_fps=fps_cap,
            max_duration_s=max_minutes * 60.0,
            frame_budget=int(get("live_feed_frame_budget", 300)),
        )


@dataclass
class LiveFeedStats:
    seen: int = 0
    emitted: int = 0
    skipped: int = 0
    dropped: int = 0          # queue overflow (backpressure)
    blocked: int = 0          # frames withheld by privacy consent
    bytes_emitted: int = 0
    reasons: dict[str, int] = field(default_factory=dict)

    @property
    def reduction_pct(self) -> float:
        """Percentage of seen frames not emitted (100 = nothing sent)."""
        if self.seen <= 0:
            return 0.0
        return 100.0 * (1.0 - self.emitted / self.seen)

    def record(self, reason: str, emitted: bool, byte_count: int = 0) -> None:
        self.reasons[reason] = self.reasons.get(reason, 0) + 1
        if emitted:
            self.emitted += 1
            self.bytes_emitted += max(0, int(byte_count))
        else:
            self.skipped += 1

    def snapshot(self) -> "LiveFeedStats":
        return replace(self, reasons=dict(self.reasons))


# ---------------------------------------------------------------------------
# Keyframe selection
# ---------------------------------------------------------------------------

@dataclass
class SelectorDecision:
    emit: bool
    reason: str               # first|change|heartbeat|static|too-soon|budget-exhausted
    ts: float
    change_score: float = 0.0
    rois: list[Rect] = field(default_factory=list)
    current_fps: float = 0.0
    diff: Optional[FrameDiff] = None


class KeyframeSelector:
    """Decides which frames are worth sending, with adaptive frame rate.

    The diff reference is the last *emitted* frame, so slow gradual change
    accumulates until it crosses ``min_change_score`` instead of being lost.
    """

    def __init__(self, config: Optional[LiveFeedConfig] = None) -> None:
        self.config = config or LiveFeedConfig()
        self.stats = LiveFeedStats()
        self._reference: Optional[FrameSignature] = None
        self._last_emit_ts: Optional[float] = None
        self._current_fps = self.config.idle_fps

    @property
    def current_fps(self) -> float:
        return self._current_fps

    def reset(self) -> None:
        self.stats = LiveFeedStats()
        self._reference = None
        self._last_emit_ts = None
        self._current_fps = self.config.idle_fps

    def _adapt_fps(self, change_score: float) -> None:
        cfg = self.config
        if change_score >= max(cfg.min_change_score * 4, 0.05):
            self._current_fps = cfg.active_fps
        elif change_score >= cfg.min_change_score:
            self._current_fps = min(cfg.active_fps, self._current_fps * 1.5 + 0.05)
        else:
            self._current_fps = max(cfg.idle_fps, self._current_fps * 0.7)
        self._current_fps = min(cfg.fps_cap, self._current_fps)

    def consider(self, frame: Any, ts: float) -> SelectorDecision:
        """Judge one frame (PIL image / bytes / frame-like) at time ``ts``."""
        cfg = self.config
        self.stats.seen += 1
        signature = frame_signature(frame, cfg.tile_cols, cfg.tile_rows)

        def decide(emit: bool, reason: str, diff: Optional[FrameDiff]) -> SelectorDecision:
            if emit:
                self._reference = signature
                self._last_emit_ts = ts
            self.stats.record(reason, emit)
            return SelectorDecision(
                emit=emit, reason=reason, ts=ts,
                change_score=diff.change_score if diff else 1.0,
                rois=list(diff.rois) if diff else
                [Rect(0, 0, signature.width, signature.height)],
                current_fps=self._current_fps, diff=diff,
            )

        if cfg.frame_budget > 0 and self.stats.emitted >= cfg.frame_budget:
            return decide(False, "budget-exhausted", None)
        if self._reference is None or self._last_emit_ts is None:
            self._adapt_fps(1.0)
            return decide(True, "first", None)

        diff = diff_signatures(self._reference, signature)
        self._adapt_fps(diff.change_score)
        since_emit = ts - self._last_emit_ts
        min_interval = 1.0 / self._current_fps if self._current_fps > 0 else 0.0

        if diff.change_score >= cfg.min_change_score:
            if since_emit >= min_interval:
                return decide(True, "change", diff)
            return decide(False, "too-soon", diff)
        # Heartbeat is a deliberate low-rate keepalive; it is not fps-capped
        # (heartbeat_s is normally far larger than the frame interval).
        if cfg.heartbeat_s > 0 and since_emit >= cfg.heartbeat_s:
            return decide(True, "heartbeat", diff)
        return decide(False, "static", diff)


# ---------------------------------------------------------------------------
# Provider capability + mode resolution
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProviderCapability:
    supports_realtime_video: bool
    supports_keyframes: bool
    transport: str            # websocket | screenshot | local-screenshot | unknown
    vendor: str = ""
    model: str = ""
    note: str = ""


@dataclass(frozen=True)
class ModeResolution:
    effective: str            # keyframe | realtime | off
    requested: str
    fallback_reason: str = ""  # empty when the requested mode is honoured

    def __iter__(self):       # allow: effective, reason = resolve_mode(...)
        yield self.effective
        yield self.fallback_reason


_REALTIME_HINTS = ("live", "realtime", "real-time", "native-audio", "native_audio")


def _spec_vendor_model(provider_spec: Any) -> tuple[str, str]:
    if provider_spec is None:
        return "", ""
    if isinstance(provider_spec, dict):
        vendor = str(provider_spec.get("vendor") or provider_spec.get("provider") or "")
        model = str(provider_spec.get("model") or "")
        if not vendor and provider_spec.get("spec"):
            return _spec_vendor_model(str(provider_spec["spec"]))
        return vendor.strip().lower(), model.strip().lower()
    vendor = getattr(provider_spec, "vendor", None) or getattr(provider_spec, "provider", None)
    if vendor:
        return str(vendor).strip().lower(), str(getattr(provider_spec, "model", "") or "").lower()
    spec = str(provider_spec).strip()
    head, _, rest = spec.partition(":")
    if "://" in spec:  # bare URL or custom:http://...
        return provider_vendor(spec), spec.lower()
    return head.strip().lower(), rest.strip().lower()


def capability_for(provider_spec: Any) -> ProviderCapability:
    """What live-feed transport a provider spec can actually carry.

    Gemini Live / realtime models stream video over a websocket; ordinary
    vision chat models (including non-Live Gemini) only accept screenshots,
    so they are keyframe-only. Unknown providers fail safe to keyframe-only.
    """
    vendor, model = _spec_vendor_model(provider_spec)
    haystack = f"{vendor} {model}"
    is_realtime_model = any(hint in haystack for hint in _REALTIME_HINTS)
    if (vendor in ("gemini", "google") or "gemini" in haystack) and is_realtime_model:
        return ProviderCapability(True, True, "websocket", vendor, model,
                                  "Gemini Live streams frames over websocket")
    if (vendor == "openai" or "openai" in haystack) and is_realtime_model:
        return ProviderCapability(True, True, "websocket", vendor, model,
                                  "OpenAI Realtime accepts streamed frames")
    if not vendor:
        return ProviderCapability(False, True, "unknown", vendor, model,
                                  "no provider configured; assuming screenshot API")
    local = vendor in ("ollama", "lmstudio", "lm-studio", "local", "fake",
                       "mock", "offline", "vllm", "llamacpp", "custom")
    return ProviderCapability(
        False, True, "local-screenshot" if local else "screenshot", vendor, model,
        f"{vendor} accepts screenshots, not a realtime video stream")


def resolve_mode(requested: str, provider_spec: Any) -> ModeResolution:
    """Resolve a requested mode against provider capability, with fallback."""
    requested = str(requested or "keyframe").strip().lower()
    if requested not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}, got {requested!r}")
    if requested == "off":
        return ModeResolution("off", requested)
    cap = capability_for(provider_spec)
    if requested == "realtime":
        if cap.supports_realtime_video:
            return ModeResolution("realtime", requested)
        if cap.supports_keyframes:
            return ModeResolution(
                "keyframe", requested,
                f"realtime requested but {cap.note}; falling back to keyframes")
        return ModeResolution("off", requested,
                              f"realtime requested but {cap.note}")
    if cap.supports_keyframes:
        return ModeResolution("keyframe", requested)
    return ModeResolution("off", requested,
                          f"keyframe requested but {cap.note}")


# ---------------------------------------------------------------------------
# Sinks (where emitted frames go; no network code here)
# ---------------------------------------------------------------------------

@runtime_checkable
class RealtimeSink(Protocol):
    def send_frame(self, jpeg: bytes, ts: float) -> None: ...
    def close(self) -> None: ...


@runtime_checkable
class KeyframeSink(Protocol):
    def send_frame(self, jpeg: bytes, ts: float) -> None: ...
    def close(self) -> None: ...


class CallbackSink:
    """Adapt a plain ``callable(jpeg, ts)`` to the sink interface."""

    def __init__(self, send_fn: Callable[[bytes, float], None],
                 close_fn: Optional[Callable[[], None]] = None) -> None:
        self._send_fn = send_fn
        self._close_fn = close_fn

    def send_frame(self, jpeg: bytes, ts: float) -> None:
        self._send_fn(jpeg, ts)

    def close(self) -> None:
        if self._close_fn is not None:
            self._close_fn()


class CollectingSink:
    """In-memory sink for tests, benchmarks and previews."""

    def __init__(self) -> None:
        self.frames: list[tuple[bytes, float]] = []
        self.closed = False

    def send_frame(self, jpeg: bytes, ts: float) -> None:
        self.frames.append((bytes(jpeg), ts))

    def close(self) -> None:
        self.closed = True


class SessionSinkAdapter:
    """Wrap a live session object that exposes ``send_frame(jpeg)``.

    Raises a clear error for sessions without one (today's
    ``GeminiLiveSession`` pumps frames internally — see module docstring)
    rather than silently dropping frames.
    """

    def __init__(self, session: Any) -> None:
        send = getattr(session, "send_frame", None) or getattr(session, "send_jpeg", None)
        if not callable(send):
            raise TypeError(
                f"{type(session).__name__} has no send_frame(jpeg); add a public "
                "frame sender to the session or use a keyframe sink instead")
        self._session = session
        self._send = send

    def send_frame(self, jpeg: bytes, ts: float) -> None:
        try:
            self._send(jpeg, ts)
        except TypeError:
            self._send(jpeg)

    def close(self) -> None:
        close = getattr(self._session, "close", None) or getattr(self._session, "stop", None)
        if callable(close):
            close()


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

@dataclass
class LiveFeedEvent:
    kind: str                 # see EVENT_KINDS
    ts: float
    jpeg: bytes = b""
    rois: list[Rect] = field(default_factory=list)
    change_score: float = 0.0
    reason: str = ""
    message: str = ""
    width: int = 0
    height: int = 0
    app: str = ""
    exe: str = ""
    title: str = ""
    mode: str = "keyframe"
    stats: Optional[LiveFeedStats] = None


def _frame_field(frame: Any, *names: str, default: Any = "") -> Any:
    for name in names:
        value = getattr(frame, name, None)
        if value:
            return value
    return default


class LiveFeedEngine:
    """Threaded live feed: capture -> bounded queue -> select -> emit.

    ``capture_fn()`` returns a frame-like object (``CapturedFrame``), a PIL
    image, jpeg bytes, or ``None`` when nothing is available. Emitted frames
    go to ``on_event`` (as :class:`LiveFeedEvent`) and, if given, to ``sink``.
    With ``start(threaded=False)`` no threads run and the caller pumps
    :meth:`process_frame` manually — handy for tests and UI timers.
    """

    def __init__(
        self,
        capture_fn: Callable[[], Any],
        on_event: Optional[Callable[[LiveFeedEvent], None]] = None,
        config: Optional[LiveFeedConfig] = None,
        privacy: Optional[PrivacyCenter] = None,
        provider_spec: Any = "",
        sink: Any = None,
        session_consent: Optional[bool] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capture_fn = capture_fn
        self.on_event = on_event
        self.config = config or LiveFeedConfig()
        self.privacy = privacy
        self.provider_spec = provider_spec
        self.sink = sink
        self.session_consent = (self.config.session_consent
                                if session_consent is None else session_consent)
        self._clock = clock
        self.selector = KeyframeSelector(self.config)
        self._stats = LiveFeedStats()
        self._queue: queue.Queue = queue.Queue(maxsize=self.config.queue_maxsize)
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._running = False
        self._paused = False
        self._blocked_app = ""
        self._started_ts: Optional[float] = None
        self._last_change_emit_ts: Optional[float] = None
        self._last_realtime_emit_ts: Optional[float] = None
        self._consecutive_errors = 0
        resolution = resolve_mode(self.config.mode, provider_spec)
        self.effective_mode = resolution.effective
        self.fallback_reason = resolution.fallback_reason

    # -- state -------------------------------------------------------------
    @property
    def is_live(self) -> bool:
        return self._running and not self._paused and not self._blocked_app

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_paused(self) -> bool:
        return self._running and (self._paused or bool(self._blocked_app))

    @property
    def indicator_text(self) -> str:
        """``LIVE`` / ``PAUSED`` / ``OFF`` for the always-visible indicator."""
        if not self._running:
            return "OFF"
        return "PAUSED" if self.is_paused else "LIVE"

    @property
    def stats(self) -> LiveFeedStats:
        snap = self._stats.snapshot()
        snap.dropped = self._stats.dropped
        return snap

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    # -- lifecycle ---------------------------------------------------------
    def start(self, threaded: bool = True) -> tuple[bool, str]:
        """Start the feed; returns ``(ok, reason)`` and never raises for gates."""
        if self._running:
            return True, "live feed already running"
        cfg = self.config
        if not cfg.enabled:
            return False, "live feed is disabled (opt-in required)"
        if cfg.mode == "off" or self.effective_mode == "off":
            return False, self.fallback_reason or "live feed mode is off"
        if self.privacy is not None and self.privacy.local_only:
            if is_cloud_provider(self.provider_spec):
                reason = (
                    "local-only mode blocks live feed to cloud provider "
                    f"{self.provider_spec!r}; use a local model or turn "
                    "local-only off")
                self._emit(LiveFeedEvent("error", self._clock(), reason="local-only",
                                         message=reason, mode=self.effective_mode))
                return False, reason
        self.selector.reset()
        self._stats = LiveFeedStats()
        self._paused = False
        self._blocked_app = ""
        self._consecutive_errors = 0
        self._last_realtime_emit_ts = None
        self._started_ts = self._clock()
        self._last_change_emit_ts = self._started_ts
        self._stop_event.clear()
        while not self._queue.empty():  # drop stale frames from a prior run
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._running = True
        message = self.fallback_reason or f"live feed started ({self.effective_mode})"
        self._emit(LiveFeedEvent("started", self._started_ts, reason="start",
                                 message=message, mode=self.effective_mode,
                                 stats=self.stats))
        if threaded:
            self._threads = [
                threading.Thread(target=self._capture_loop, daemon=True,
                                 name="zero-live-feed-capture"),
                threading.Thread(target=self._worker_loop, daemon=True,
                                 name="zero-live-feed-worker"),
            ]
            for thread in self._threads:
                thread.start()
        return True, message

    def stop(self, reason: str = "stopped") -> None:
        """Stop the feed. Idempotent; safe to call from callbacks/threads."""
        if not self._running:
            return
        self._running = False
        self._paused = False
        self._blocked_app = ""
        self._stop_event.set()
        self._emit(LiveFeedEvent("stopped", self._clock(), reason=reason,
                                 message=f"live feed stopped ({reason})",
                                 mode=self.effective_mode, stats=self.stats))
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout=2.0)
        self._threads = []

    def pause(self) -> None:
        """Touch-pause: capture halts until :meth:`resume`."""
        if self._running:
            self._paused = True

    def resume(self) -> None:
        self._paused = False

    # -- frame pipeline ----------------------------------------------------
    def _enqueue(self, frame: Any) -> bool:
        """Bounded-queue put that drops the oldest frame instead of blocking."""
        try:
            self._queue.put_nowait(frame)
            return True
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._stats.dropped += 1
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(frame)
                return True
            except queue.Full:
                self._stats.dropped += 1
                return False

    def _capture_loop(self) -> None:
        interval = self.config.poll_interval_s
        if interval is None:
            interval = 1.0 / max(self.config.active_fps, 1.0)
        while not self._stop_event.is_set():
            if self._paused:
                self._stop_event.wait(min(interval, 0.1))
                continue
            try:
                frame = self.capture_fn()
                self._consecutive_errors = 0
            except Exception as exc:  # capture must never kill the feed silently
                self._consecutive_errors += 1
                self._emit(LiveFeedEvent(
                    "error", self._clock(), reason="capture-error",
                    message=f"capture failed: {exc}", mode=self.effective_mode))
                if self._consecutive_errors >= 5:
                    self.stop(reason="capture-error")
                    return
                frame = None
            if frame is not None:
                self._enqueue(frame)
            self._stop_event.wait(interval)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                frame = self._queue.get(timeout=0.1)
            except queue.Empty:
                self._check_timeouts(self._clock())
                continue
            try:
                self.process_frame(frame)
            except Exception as exc:
                self._emit(LiveFeedEvent(
                    "error", self._clock(), reason="process-error",
                    message=f"frame processing failed: {exc}",
                    mode=self.effective_mode))

    def _check_timeouts(self, ts: float) -> bool:
        """Auto-stop checks; returns True when the feed was stopped."""
        if not self._running or self._started_ts is None:
            return False
        cfg = self.config
        if cfg.max_duration_s > 0 and ts - self._started_ts >= cfg.max_duration_s:
            self._emit(LiveFeedEvent("max_duration", ts, reason="max-duration",
                                     message="live feed reached max duration",
                                     mode=self.effective_mode, stats=self.stats))
            self.stop(reason="max-duration")
            return True
        if (cfg.idle_auto_stop_s > 0 and self._last_change_emit_ts is not None
                and ts - self._last_change_emit_ts >= cfg.idle_auto_stop_s):
            self.stop(reason="idle-auto-stop")
            return True
        return False

    def _emit(self, event: LiveFeedEvent) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event)
        except Exception:
            pass  # a broken UI callback must not kill the feed

    def _encode_jpeg(self, frame: Any, rois: list[Rect]) -> tuple[bytes, int, int]:
        """JPEG bytes for an emitted frame, optionally cropped to the ROI union."""
        jpeg = getattr(frame, "jpeg", None)
        width = int(getattr(frame, "width", 0) or 0)
        height = int(getattr(frame, "height", 0) or 0)
        if jpeg and not self.config.roi_only:
            return bytes(jpeg), width, height
        if isinstance(frame, (bytes, bytearray)) and not self.config.roi_only:
            img = coerce_image(frame)
            return bytes(frame), img.width, img.height
        img = coerce_image(frame).convert("RGB")
        if self.config.roi_only and rois:
            union = rois[0]
            for rect in rois[1:]:
                union = union.union(rect)
            pad = 16
            box = (max(0, union.x - pad), max(0, union.y - pad),
                   min(img.width, union.right + pad),
                   min(img.height, union.bottom + pad))
            if box[2] - box[0] < img.width or box[3] - box[1] < img.height:
                img = img.crop(box)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.config.jpeg_quality)
        return buf.getvalue(), img.width, img.height

    def process_frame(self, frame: Any, ts: Optional[float] = None) -> Optional[LiveFeedEvent]:
        """Run one frame through privacy, selection and emission.

        Returns the emitted event, or ``None`` when the frame was skipped,
        withheld, or the feed is not running.
        """
        if not self._running:
            return None
        ts = self._clock() if ts is None else float(ts)
        if self._check_timeouts(ts):
            return None
        if self._paused:
            return None

        exe = str(_frame_field(frame, "target_exe", "exe"))
        title = str(_frame_field(frame, "target_title", "title"))
        app = str(_frame_field(frame, "app", default=exe))

        if self.privacy is not None:
            decision = self.privacy.capture_decision(app=app, exe=exe, title=title)
            if decision == "deny" or (decision == "ask" and not self.session_consent):
                self._stats.seen += 1
                self._stats.blocked += 1
                self._stats.record("blocked-app", emitted=False)
                blocked_key = exe or app or title or "unknown app"
                if self._blocked_app != blocked_key:
                    self._blocked_app = blocked_key
                    self._emit(LiveFeedEvent(
                        "paused_blocked_app", ts, reason=decision,
                        message=(f"live feed paused: capture {decision} for "
                                 f"{blocked_key}"),
                        app=app, exe=exe, title=title,
                        mode=self.effective_mode, stats=self.stats))
                return None
        if self._blocked_app:
            self._blocked_app = ""
            self._emit(LiveFeedEvent("resumed", ts, reason="app-allowed",
                                     message="live feed resumed",
                                     app=app, exe=exe, title=title,
                                     mode=self.effective_mode, stats=self.stats))

        if self.effective_mode == "realtime":
            return self._process_realtime(frame, ts, app, exe, title)
        return self._process_keyframe(frame, ts, app, exe, title)

    def _process_keyframe(self, frame: Any, ts: float, app: str, exe: str,
                          title: str) -> Optional[LiveFeedEvent]:
        decision = self.selector.consider(frame, ts)
        self._stats.seen = self.selector.stats.seen + self._stats.blocked
        if not decision.emit:
            self._stats.record(decision.reason, emitted=False)
            if decision.reason == "budget-exhausted":
                self._emit(LiveFeedEvent(
                    "budget_exhausted", ts, reason=decision.reason,
                    message="live feed frame budget exhausted",
                    mode=self.effective_mode, stats=self.stats))
                self.stop(reason="budget-exhausted")
            return None
        kind = "heartbeat" if decision.reason == "heartbeat" else "keyframe"
        return self._emit_frame(frame, ts, kind, decision.reason,
                                decision.change_score, decision.rois,
                                app, exe, title)

    def _process_realtime(self, frame: Any, ts: float, app: str, exe: str,
                          title: str) -> Optional[LiveFeedEvent]:
        cfg = self.config
        self._stats.seen += 1
        if cfg.frame_budget > 0 and self._stats.emitted >= cfg.frame_budget:
            self._stats.record("budget-exhausted", emitted=False)
            self._emit(LiveFeedEvent(
                "budget_exhausted", ts, reason="budget-exhausted",
                message="live feed frame budget exhausted",
                mode=self.effective_mode, stats=self.stats))
            self.stop(reason="budget-exhausted")
            return None
        min_interval = 1.0 / cfg.fps_cap
        if (self._last_realtime_emit_ts is not None
                and ts - self._last_realtime_emit_ts < min_interval):
            self._stats.record("too-soon", emitted=False)
            return None
        self._last_realtime_emit_ts = ts
        img = coerce_image(frame)
        return self._emit_frame(frame, ts, "keyframe", "realtime", 1.0,
                                [Rect(0, 0, img.width, img.height)],
                                app, exe, title)

    def _emit_frame(self, frame: Any, ts: float, kind: str, reason: str,
                    change_score: float, rois: list[Rect], app: str, exe: str,
                    title: str) -> Optional[LiveFeedEvent]:
        jpeg, width, height = self._encode_jpeg(frame, rois)
        if self.privacy is not None:
            try:
                self.privacy.record_data_flow(
                    str(self.provider_spec or "unknown"),
                    "live_feed_realtime" if self.effective_mode == "realtime"
                    else "live_feed_keyframe",
                    "video" if self.effective_mode == "realtime" else "screenshot",
                    len(jpeg), app=exe or app)
            except PrivacyError as exc:
                self._emit(LiveFeedEvent("error", ts, reason="privacy",
                                         message=str(exc),
                                         mode=self.effective_mode,
                                         stats=self.stats))
                self.stop(reason="privacy")
                return None
        self._stats.record(reason, emitted=True, byte_count=len(jpeg))
        if reason in ("first", "change", "realtime"):
            self._last_change_emit_ts = ts
        event = LiveFeedEvent(
            kind=kind, ts=ts, jpeg=jpeg, rois=list(rois),
            change_score=change_score, reason=reason,
            width=width, height=height, app=app, exe=exe, title=title,
            mode=self.effective_mode, stats=self.stats)
        if self.sink is not None:
            try:
                on_keyframe = getattr(self.sink, "on_keyframe", None)
                if callable(on_keyframe):
                    on_keyframe(event)
                else:
                    self.sink.send_frame(jpeg, ts)
            except Exception as exc:
                self._emit(LiveFeedEvent("error", ts, reason="sink-error",
                                         message=f"sink failed: {exc}",
                                         mode=self.effective_mode,
                                         stats=self.stats))
        self._emit(event)
        cfg = self.config
        if cfg.frame_budget > 0 and self._stats.emitted >= cfg.frame_budget:
            self._emit(LiveFeedEvent(
                "budget_exhausted", ts, reason="budget-exhausted",
                message="live feed frame budget exhausted",
                mode=self.effective_mode, stats=self.stats))
            self.stop(reason="budget-exhausted")
        return event
