"""Opt-in update checking against GitHub Releases.

Design rules (see SECURITY.md / packaging/README.md):

* Checking is **opt-in**: with ``opt_in=False`` (the default) no network
  request is ever made and :meth:`UpdateChecker.check` returns ``None``.
* Checking never installs anything. Installing requires an explicit
  confirmation callback via :meth:`UpdateChecker.approve_install`; the
  caller performs the download/install only after that returns ``True``.
* The network fetcher is injectable so the logic is unit-testable without
  touching the network. The default fetcher uses :mod:`urllib.request`.
* The last check is cached on disk so a launch-time check does not hit
  GitHub more than once per ``check_interval_s``.

Pure standard library; no Qt, no Windows APIs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Union

DEFAULT_REPO = "tasirm/zero"
CHANNELS = ("stable", "prerelease")
DEFAULT_CHECK_INTERVAL_S = 24 * 60 * 60

# A fetcher takes (url, headers) and returns the response body as bytes,
# str, or an already-decoded JSON object (dict/list) for tests.
Fetcher = Callable[[str, Mapping[str, str]], Union[bytes, str, Mapping[str, Any], list]]


class UpdateCheckError(Exception):
    """Raised by helpers when a release payload cannot be interpreted."""


# --------------------------------------------------------------------------
# Semantic versions
# --------------------------------------------------------------------------

_VERSION_RE = re.compile(
    r"^v?(?P<core>\d+(?:\.\d+){0,2})"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?"
    r"(?:\+[0-9A-Za-z.-]+)?$"  # build metadata: parsed, ignored for order
)


@dataclass(frozen=True, order=False)
class Version:
    """A parsed semantic version (``MAJOR.MINOR.PATCH[-prerelease]``)."""

    core: tuple[int, int, int]
    prerelease: tuple[str, ...] = ()

    def __str__(self) -> str:
        text = ".".join(str(part) for part in self.core)
        if self.prerelease:
            text += "-" + ".".join(self.prerelease)
        return text

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    def _compare(self, other: "Version") -> int:
        if self.core != other.core:
            return -1 if self.core < other.core else 1
        # A release outranks any of its prereleases (semver §11.3).
        if not self.prerelease and not other.prerelease:
            return 0
        if not self.prerelease:
            return 1
        if not other.prerelease:
            return -1
        for mine, theirs in zip(self.prerelease, other.prerelease):
            if mine == theirs:
                continue
            mine_num, theirs_num = mine.isdigit(), theirs.isdigit()
            if mine_num and theirs_num:
                return -1 if int(mine) < int(theirs) else 1
            if mine_num != theirs_num:
                # Numeric identifiers sort before alphanumeric ones.
                return -1 if mine_num else 1
            return -1 if mine < theirs else 1
        if len(self.prerelease) == len(other.prerelease):
            return 0
        return -1 if len(self.prerelease) < len(other.prerelease) else 1

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._compare(other) < 0

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._compare(other) <= 0

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._compare(other) > 0

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._compare(other) >= 0


def parse_version(text: str) -> Version:
    """Parse ``v1.2.3``, ``1.2`` or ``1.2.3-beta.1+build`` into a Version.

    Raises :class:`ValueError` for anything that is not a version.
    """
    if not isinstance(text, str):
        raise ValueError(f"version must be a string, got {type(text).__name__}")
    match = _VERSION_RE.match(text.strip())
    if not match:
        raise ValueError(f"not a semantic version: {text!r}")
    parts = [int(p) for p in match.group("core").split(".")]
    parts += [0] * (3 - len(parts))
    prerelease = tuple(match.group("pre").split(".")) if match.group("pre") else ()
    if any(part == "" for part in prerelease):
        raise ValueError(f"not a semantic version: {text!r}")
    return Version(core=(parts[0], parts[1], parts[2]), prerelease=prerelease)


def try_parse_version(text: Any) -> Optional[Version]:
    try:
        return parse_version(text)
    except (ValueError, TypeError):
        return None


def is_newer(candidate: Union[str, Version], current: Union[str, Version]) -> bool:
    """True when ``candidate`` is strictly newer than ``current``."""
    cand = candidate if isinstance(candidate, Version) else parse_version(candidate)
    cur = current if isinstance(current, Version) else parse_version(current)
    return cand > cur


# --------------------------------------------------------------------------
# Release payloads
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class UpdateInfo:
    """Everything the UI needs to offer (not perform) an update."""

    version: str  # normalized, without the leading "v"
    tag: str
    name: str
    html_url: str
    download_url: Optional[str] = None
    asset_name: Optional[str] = None
    asset_size: Optional[int] = None
    checksum_url: Optional[str] = None
    published_at: Optional[str] = None
    prerelease: bool = False
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "UpdateInfo":
        fields = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in fields})


def _pick_asset(assets: Iterable[Mapping[str, Any]]) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    """Prefer a Windows installer/exe, then a zip; also find its checksum."""
    asset_list = [a for a in assets if isinstance(a, Mapping)]
    checksum_url = None
    for asset in asset_list:
        name = str(asset.get("name", "")).lower()
        if name.endswith(".sha256") or name == "sha256sums.txt":
            checksum_url = asset.get("browser_download_url") or checksum_url

    def rank(asset: Mapping[str, Any]) -> int:
        name = str(asset.get("name", "")).lower()
        if name.endswith(".sha256"):
            return 99
        if "setup" in name and name.endswith(".exe"):
            return 0
        if name.endswith(".exe"):
            return 1
        if name.endswith(".msi"):
            return 2
        if name.endswith(".zip"):
            return 3
        return 50

    downloadable = [a for a in asset_list if rank(a) < 50 and a.get("browser_download_url")]
    if not downloadable:
        return None, checksum_url
    return min(downloadable, key=rank), checksum_url


def parse_release(payload: Mapping[str, Any]) -> Optional[UpdateInfo]:
    """Convert one GitHub release object to UpdateInfo (None if unusable)."""
    if not isinstance(payload, Mapping) or payload.get("draft"):
        return None
    tag = str(payload.get("tag_name") or "").strip()
    version = try_parse_version(tag)
    if version is None:
        return None
    asset, checksum_url = _pick_asset(payload.get("assets") or [])
    return UpdateInfo(
        version=str(version),
        tag=tag,
        name=str(payload.get("name") or tag),
        html_url=str(payload.get("html_url") or ""),
        download_url=(asset.get("browser_download_url") if asset else None),
        asset_name=(str(asset.get("name")) if asset else None),
        asset_size=(int(asset["size"]) if asset and isinstance(asset.get("size"), int) else None),
        checksum_url=checksum_url,
        published_at=payload.get("published_at"),
        prerelease=bool(payload.get("prerelease")) or version.is_prerelease,
        notes=str(payload.get("body") or ""),
    )


def select_latest(releases: Iterable[Mapping[str, Any]], channel: str = "stable") -> Optional[UpdateInfo]:
    """Highest-version release visible on ``channel`` (drafts excluded)."""
    if channel not in CHANNELS:
        raise ValueError(f"unknown update channel: {channel!r} (expected one of {CHANNELS})")
    best: Optional[UpdateInfo] = None
    best_version: Optional[Version] = None
    for payload in releases:
        info = parse_release(payload)
        if info is None:
            continue
        if channel == "stable" and info.prerelease:
            continue
        version = parse_version(info.version)
        if best_version is None or version > best_version:
            best, best_version = info, version
    return best


def verify_sha256(path: Union[str, Path], expected_hex: str) -> bool:
    """True when the file at ``path`` matches the expected SHA-256 hex digest.

    Accepts a bare digest or a ``sha256sum``-style line (``<digest>  name``).
    """
    expected = expected_hex.strip().split()[0].lower() if expected_hex.strip() else ""
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected


# --------------------------------------------------------------------------
# Checker
# --------------------------------------------------------------------------


def _urllib_fetcher(url: str, headers: Mapping[str, str]) -> bytes:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 - fixed GitHub API host
        return response.read()


@dataclass
class UpdateChecker:
    """Opt-in GitHub Releases update checker with a last-check cache."""

    current_version: str
    repo: str = DEFAULT_REPO
    channel: str = "stable"
    opt_in: bool = False
    fetcher: Optional[Fetcher] = None
    cache_path: Optional[Union[str, Path]] = None
    check_interval_s: float = DEFAULT_CHECK_INTERVAL_S
    clock: Callable[[], float] = field(default=time.time, repr=False)
    last_error: Optional[str] = field(default=None, init=False)

    def __post_init__(self) -> None:
        parse_version(self.current_version)  # fail fast on a bad version
        if self.channel not in CHANNELS:
            raise ValueError(f"unknown update channel: {self.channel!r} (expected one of {CHANNELS})")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo):
            raise ValueError(f"repo must look like 'owner/name', got {self.repo!r}")

    # -- endpoints ---------------------------------------------------------
    @property
    def api_url(self) -> str:
        base = f"https://api.github.com/repos/{self.repo}/releases"
        return base + "/latest" if self.channel == "stable" else base + "?per_page=20"

    # -- cache -------------------------------------------------------------
    def _read_cache(self) -> Optional[dict[str, Any]]:
        if not self.cache_path:
            return None
        try:
            data = json.loads(Path(self.cache_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_cache(self, latest: Optional[UpdateInfo]) -> None:
        if not self.cache_path:
            return
        path = Path(self.cache_path)
        payload = {
            "last_checked_at": self.clock(),
            "channel": self.channel,
            "current_version": self.current_version,
            "latest": latest.to_dict() if latest else None,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass  # a cache we cannot write must never break checking

    def _cached_update(self) -> tuple[bool, Optional[UpdateInfo]]:
        """(cache_is_fresh, update_or_None) for the current channel/version."""
        cache = self._read_cache()
        if not cache:
            return False, None
        if cache.get("channel") != self.channel or cache.get("current_version") != self.current_version:
            return False, None
        checked_at = cache.get("last_checked_at")
        if not isinstance(checked_at, (int, float)):
            return False, None
        if self.clock() - float(checked_at) >= self.check_interval_s:
            return False, None
        latest = cache.get("latest")
        if not isinstance(latest, dict):
            return True, None
        try:
            info = UpdateInfo.from_dict(latest)
        except TypeError:
            return True, None
        return True, info if is_newer(info.version, self.current_version) else None

    # -- checking ----------------------------------------------------------
    def check(self, force: bool = False) -> Optional[UpdateInfo]:
        """Return an UpdateInfo if a newer release exists, else ``None``.

        Returns ``None`` without any network access when the user has not
        opted in, when a fresh cache says there is nothing new, or when the
        check fails (see :attr:`last_error`). Never downloads or installs.
        """
        self.last_error = None
        if not self.opt_in:
            return None
        if not force:
            fresh, cached = self._cached_update()
            if fresh:
                return cached
        fetch = self.fetcher or _urllib_fetcher
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Zero-Desktop-AI/{self.current_version} (+https://github.com/{self.repo})",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            raw = fetch(self.api_url, headers)
            payload = raw if isinstance(raw, (dict, list)) else json.loads(raw)
        except Exception as exc:  # network, HTTP, or malformed JSON
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None
        if isinstance(payload, dict):
            releases: list[Any] = [payload]
        elif isinstance(payload, list):
            releases = payload
        else:
            self.last_error = "unexpected GitHub releases payload"
            return None
        latest = select_latest(releases, self.channel)
        self._write_cache(latest)
        if latest is not None and is_newer(latest.version, self.current_version):
            return latest
        return None

    # -- installing --------------------------------------------------------
    def approve_install(
        self,
        info: UpdateInfo,
        confirm: Optional[Callable[[UpdateInfo], bool]],
        installer: Optional[Callable[[UpdateInfo], None]] = None,
    ) -> bool:
        """Gate an install behind explicit user confirmation.

        Without a ``confirm`` callback, or when it returns ``False``, the
        installer is never invoked and this returns ``False``. Only after
        confirmation is ``installer`` (if given) called with the update.
        """
        if confirm is None:
            return False
        if not confirm(info):
            return False
        if installer is not None:
            installer(info)
        return True
