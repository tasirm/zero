"""Offline unit tests for the encrypted multi-key pool (Gemini, OpenRouter, NVIDIA)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from freefall_win.config import NVIDIA_NIM_BASE_URL, is_free_model_spec
from freefall_win.credentials import brain_key_env
from freefall_win.key_pool import KeyPool


class _MemPool(KeyPool):
    """Test helper storing secrets in RAM instead of OS Credential Manager."""

    def __init__(self, meta_path: Path):
        self._mem: dict[str, str] = {}
        super().__init__(meta_path)

    def _read_secret(self, vendor: str, key_id: str):
        return self._mem.get(f"{vendor}:{key_id}")

    def _write_secret(self, vendor: str, key_id: str, secret: str) -> str:
        self._mem[f"{vendor}:{key_id}"] = secret
        return "memory"

    def _delete_secret(self, vendor: str, key_id: str) -> None:
        self._mem.pop(f"{vendor}:{key_id}", None)


def test_pool_failover_round_robin_and_cooldown():
    with tempfile.TemporaryDirectory() as td:
        pool = _MemPool(Path(td) / "pool.json")
        id1, _ = pool.add_key("gemini", "AIzaFakeKeyOne1111", "Personal")
        id2, _ = pool.add_key("gemini", "AIzaFakeKeyTwo2222", "Work")
        pool.add_key("openrouter", "sk-or-v1-fake3333", "OR1")
        pool.add_key("nvidia", "nvapi-fake44445555", "NV1")

        assert pool.count("gemini") == 2
        assert pool.count("openrouter") == 1
        assert pool.count("nvidia") == 1

        # Round-robin alternates cleanly between id1 and id2
        first_pick = pool.pick_key("gemini", mode="round-robin")[0]
        second_pick = pool.pick_key("gemini", mode="round-robin")[0]
        assert {first_pick, second_pick} == {id1, id2}

        # Failover skips cooled-down key immediately
        pool.record_rate_limit("gemini", id1, cooldown_s=120)
        assert pool.healthy_count("gemini") == 1
        assert pool.pick_key("gemini", mode="failover")[0] == id2

        # Usage counter & masked preview
        pool.record_success("gemini", id2)
        entries = pool.list_entries("gemini")
        e2 = [e for e in entries if e["id"] == id2][0]
        assert e2["used_today"] == 1
        assert "••••" in e2["masked"]

        # Remove key works cleanly
        assert pool.remove_key("gemini", id1)
        assert pool.count("gemini") == 1


def test_nvidia_presets_and_free_mode():
    assert is_free_model_spec("nvidia:nvidia/llama-3.1-nemotron-nano-vl-8b-v1")
    assert is_free_model_spec("nvidia:nvidia/nemotron-3-super-120b-a12b")
    assert "integrate.api.nvidia.com" in NVIDIA_NIM_BASE_URL
