"""Manages the official Freefall v0.3.1 brain subprocess with HMAC owner handshake."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional

from . import FREEFALL_BRAIN_DEFAULT, FREEFALL_PYTHON_DEFAULT
from .config import AppConfig, CONFIG_DIR
from .credentials import brain_key_env, scrub_secret
from .hinglish import brain_stt_language_code

OWNER_APP_ROLE = b"freefall owner app\n"
OWNER_BRAIN_ROLE = b"freefall owner brain\n"
LOG_FILE = CONFIG_DIR / "brain.log"


def owner_proof(token: str, role: bytes, nonce: str) -> str:
    return hmac.new(token.encode(), role + nonce.encode(), hashlib.sha256).hexdigest()


def find_brain_python(cfg: AppConfig) -> Optional[Path]:
    if cfg.brain_cmd_path:
        p = Path(cfg.brain_cmd_path)
        py = p.parent / "brain" / "python" / "python.exe"
        if py.exists():
            return py
    p = Path(FREEFALL_PYTHON_DEFAULT)
    if p.exists():
        return p
    return None


def find_brain_cmd(cfg: AppConfig) -> Optional[str]:
    if cfg.brain_cmd_path and Path(cfg.brain_cmd_path).exists():
        return cfg.brain_cmd_path
    if Path(FREEFALL_BRAIN_DEFAULT).exists():
        return FREEFALL_BRAIN_DEFAULT
    found = shutil.which("freefall-brain.cmd")
    return found


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_free_port(preferred: int = 8765) -> int:
    if not port_open(preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class BrainManager:
    """Owns the lifecycle of the bundled Freefall Python brain process."""

    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        self.owner_token: Optional[str] = None
        self.port: int = 8765
        self.active_provider: str = ""
        self.active_decider: str = ""
        self._log_fh = None

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1/session"

    @property
    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def make_handshake_fields(self) -> tuple[dict[str, str], str]:
        """Return (session.create owner fields, expected brain proof)."""
        if not self.owner_token:
            return {}, ""
        nonce = secrets.token_hex(24)
        app_proof = owner_proof(self.owner_token, OWNER_APP_ROLE, nonce)
        expected = owner_proof(self.owner_token, OWNER_BRAIN_ROLE, nonce)
        return {"owner_nonce": nonce, "owner_proof": app_proof}, expected

    def start(self, cfg: AppConfig, provider_override: str | None = None) -> tuple[bool, str]:
        self.stop()
        py = find_brain_python(cfg)
        cmd_script = find_brain_cmd(cfg)
        if py is None and cmd_script is None:
            return False, "Freefall brain not found. Expected C:\\Program Files\\Freefall\\bin\\freefall-brain.cmd"

        provider = provider_override or cfg.provider
        # Map nvidia:<model> -> Freefall's built-in openai-compatible:<model> pointing at NVIDIA NIM!
        brain_provider = provider
        if provider.lower().startswith("nvidia:"):
            brain_provider = "openai-compatible:" + provider.split(":", 1)[1].strip()
        decider = cfg.effective_decider()
        self.port = find_free_port(cfg.brain_port)
        self.owner_token = secrets.token_hex(32)
        self.active_provider = provider
        self.active_decider = decider

        args = [
            "serve",
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "--provider", brain_provider,
            "--decider", decider,
            "--stt", cfg.effective_stt_spec(),
            "--only-named-hosted",
        ]
        if cfg.stt_language:
            args.extend(["--stt-language", brain_stt_language_code(cfg.stt_language)])

        if py is not None:
            cmd = [str(py), "-I", "-B", "-m", "freefall", *args]
        else:
            cmd = [cmd_script, *args]  # type: ignore[list-item]

        # Build a clean env: remove inherited API keys so Strictly Free Mode is enforced!
        env = dict(os.environ)
        for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "OPENAI_COMPATIBLE_API_KEY",
                  "FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "OPENAI_API_KEY",
                  "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "AI_GATEWAY_API_KEY", "TYPESAFE_API_KEY"):
            env.pop(k, None)
        env.update(brain_key_env(
            strictly_free=cfg.strictly_free_mode,
            rotation_mode=cfg.key_rotation_mode,
            provider_spec=provider,
        ))
        env["FREEFALL_OWNER_TOKEN"] = self.owner_token
        env["FREEFALL_APP_KEYS"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        self._log_fh = LOG_FILE.open("w", encoding="utf-8", errors="replace")

        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

        try:
            self.proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=self._log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            self._close_log()
            return False, scrub_secret(f"Failed to start Freefall brain: {exc}")

        # Wait up to 15s for the WebSocket port to bind
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            proc = self.proc
            if proc is None:
                return False, "Brain startup cancelled."
            if proc.poll() is not None:
                err = self.tail_log(12)
                self._close_log()
                return False, scrub_secret(f"Brain exited early ({proc.returncode}): {err}")
            if port_open(self.port):
                return True, f"Brain listening on 127.0.0.1:{self.port} ({provider})"
            time.sleep(0.2)

        self.stop()
        return False, "Brain did not open port within 15 seconds."

    def stop(self) -> None:
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
            except Exception:
                pass
            self.proc = None
        self.owner_token = None
        self._close_log()

    def _close_log(self) -> None:
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None

    def tail_log(self, lines: int = 20) -> str:
        if not LOG_FILE.exists():
            return ""
        try:
            txt = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            return scrub_secret("\n".join(txt[-lines:]))
        except Exception:
            return ""
