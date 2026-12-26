"""Managed local offline AI servers rooted at D:\\LLVM (override via ZERO_LOCAL_ROOT).

Automatically finds and manages:
- whisper.cpp `whisper-server.exe` (127.0.0.1:8178, multilingual ggml-base-q5_1.bin)
- llama.cpp `llama-server.exe` (127.0.0.1:1235, Qwen3-VL-2B-Instruct Q4_K_M + mmproj Q8_0)
Uses 2 CPU threads by default so a 2C/4T laptop stays responsive during local inference.
"""

from __future__ import annotations

import atexit
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import httpx

DEFAULT_LOCAL_ROOT = Path(os.environ.get("ZERO_LOCAL_ROOT", r"D:\LLVM"))
DEFAULT_WHISPER_PORT = 8178
DEFAULT_LLAMA_PORT = 1235


def _find_first(root: Path, filename: str) -> Optional[Path]:
    if not root.exists():
        return None
    hits = sorted(root.rglob(filename))
    return hits[0] if hits else None


def discover_local_assets(root: Path = DEFAULT_LOCAL_ROOT) -> dict[str, Optional[str]]:
    """Locate downloaded whisper.cpp, llama.cpp, Go, and model files under D:\\LLVM."""
    whisper_exe = _find_first(root / "whisper", "whisper-server.exe")
    whisper_cli = _find_first(root / "whisper", "whisper-cli.exe")
    whisper_model = (
        (root / "models" / "ggml-tiny-q5_1.bin")
        if (root / "models" / "ggml-tiny-q5_1.bin").is_file()
        else (
            (root / "models" / "ggml-base-q5_1.bin")
            if (root / "models" / "ggml-base-q5_1.bin").is_file()
            else _find_first(root / "models", "ggml-*.bin")
        )
    )
    llama_exe = _find_first(root / "llama", "llama-server.exe")
    vlm_model = _find_first(root / "models", "Qwen3VL-2B-Instruct-Q4_K_M.gguf") or _find_first(root / "models", "*VL*.gguf")
    vlm_mmproj = _find_first(root / "models", "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf") or _find_first(root / "models", "mmproj*.gguf")
    go_exe = root / "go-root" / "go" / "bin" / "go.exe"
    return {
        "root": str(root),
        "whisper_server": str(whisper_exe) if whisper_exe else None,
        "whisper_cli": str(whisper_cli) if whisper_cli else None,
        "whisper_model": str(whisper_model) if whisper_model else None,
        "llama_server": str(llama_exe) if llama_exe else None,
        "vlm_model": str(vlm_model) if vlm_model else None,
        "vlm_mmproj": str(vlm_mmproj) if vlm_mmproj else None,
        "go_exe": str(go_exe) if go_exe.is_file() else None,
    }


def _port_alive(url: str, timeout_s: float = 0.35) -> bool:
    try:
        r = httpx.get(url, timeout=timeout_s, trust_env=False)
        return r.status_code < 500
    except Exception:
        return False


class LocalServerManager:
    """Starts/stops managed local whisper.cpp and llama.cpp servers cleanly."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._whisper_proc: Optional[subprocess.Popen] = None
        self._llama_proc: Optional[subprocess.Popen] = None

    def ensure_whisper(
        self,
        port: int = DEFAULT_WHISPER_PORT,
        threads: int = 2,
        wait_s: float = 8.0,
    ) -> tuple[bool, str]:
        base = f"http://127.0.0.1:{int(port)}"
        if _port_alive(base + "/", timeout_s=0.35):
            return True, f"whisper.cpp already running on {base}"
        assets = discover_local_assets()
        exe, model = assets["whisper_server"], assets["whisper_model"]
        if not exe or not model:
            return False, "whisper-server.exe or ggml model missing in D:\\LLVM"
        with self._lock:
            if self._whisper_proc is not None and self._whisper_proc.poll() is None:
                return True, f"whisper.cpp starting on {base}"
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self._whisper_proc = subprocess.Popen(
                    [
                        exe,
                        "-m", model,
                        "--host", "127.0.0.1",
                        "--port", str(int(port)),
                        "-t", str(max(1, int(threads))),
                        "--inference-path", "/inference",
                    ],
                    cwd=str(Path(exe).parent),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                )
            except Exception as exc:
                return False, f"Failed to start whisper-server: {exc}"
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if _port_alive(base + "/", timeout_s=0.35):
                return True, f"whisper.cpp ready on {base}"
            if self._whisper_proc and self._whisper_proc.poll() is not None:
                return False, f"whisper-server exited early ({self._whisper_proc.returncode})"
            time.sleep(0.25)
        return False, "whisper-server startup timed out"

    def ensure_llama_vl(
        self,
        port: int = DEFAULT_LLAMA_PORT,
        threads: int = 2,
        ctx_size: int = 4096,
        wait_s: float = 25.0,
    ) -> tuple[bool, str]:
        base = f"http://127.0.0.1:{int(port)}"
        if _port_alive(base + "/health", timeout_s=0.4):
            return True, f"llama-server (Qwen3-VL) already running on {base}/v1"
        assets = discover_local_assets()
        exe, model, mmproj = assets["llama_server"], assets["vlm_model"], assets["vlm_mmproj"]
        if not exe or not model:
            return False, "llama-server.exe or Qwen3-VL model missing in D:\\LLVM"
        cmd = [
            exe,
            "-m", model,
            "--host", "127.0.0.1",
            "--port", str(int(port)),
            "-t", str(max(1, int(threads))),
            "-c", str(max(2048, int(ctx_size))),
        ]
        if mmproj:
            cmd.extend(["--mmproj", mmproj])
        with self._lock:
            if self._llama_proc is not None and self._llama_proc.poll() is None:
                return True, f"llama-server starting on {base}/v1"
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self._llama_proc = subprocess.Popen(
                    cmd,
                    cwd=str(Path(exe).parent),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                )
            except Exception as exc:
                return False, f"Failed to start llama-server: {exc}"
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if _port_alive(base + "/health", timeout_s=0.4):
                return True, f"llama-server ready on {base}/v1"
            if self._llama_proc and self._llama_proc.poll() is not None:
                return False, f"llama-server exited early ({self._llama_proc.returncode})"
            time.sleep(0.4)
        return False, "llama-server startup timed out"

    def stop_all(self) -> None:
        with self._lock:
            for attr in ("_whisper_proc", "_llama_proc"):
                proc = getattr(self, attr)
                setattr(self, attr, None)
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass


local_servers = LocalServerManager()
atexit.register(local_servers.stop_all)
