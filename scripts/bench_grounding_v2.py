"""Synthetic benchmark for zero_app.grounding (multi-signal grounding v2).

Generates seeded scenes with known targets, near-duplicate distractors,
multi-source duplicates (DOM/UIA + OCR ghosts), disabled controls, Hinglish
and typo queries, genuinely ambiguous scenes (two identical controls) and
absent-target queries.  Reports:

- accuracy@1        unambiguous trials grounded ok on the true target
- wrong-click rate  trials that would have clicked the wrong control
                    (the safety metric: ambiguity must absorb these)
- ambiguity rate    overall, plus detection rate on ambiguous scenes
- low-confidence / not-found rate on absent-target queries
- dedup reduction   elements before/after merge_scene
- latency           ElementIndex vs linear scan, p50/p95 on a large scene

Run:  python3 scripts/bench_grounding_v2.py [--seed N] [--scenes N]
Pure stdlib; runs on Linux (no Windows/PIL imports).
"""

from __future__ import annotations

import argparse
import random
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zero_app.grounding import (  # noqa: E402
    ElementIndex,
    dedup_elements,
    ground,
    rank_elements,
)

SCREEN = (1920, 1080)

# (label, role) pools per fake app; similar labels are deliberate distractors.
APPS: dict[str, list[tuple[str, str]]] = {
    "mail": [("Send", "button"), ("Send later", "button"), ("Discard", "button"),
             ("Attach files", "button"), ("To", "field"), ("Subject", "field"),
             ("Search mail", "field"), ("Inbox", "listitem"), ("Sent", "listitem"),
             ("Drafts", "listitem"), ("Delete", "button"), ("Archive", "button"),
             ("Reply", "button"), ("Reply all", "button"), ("Forward", "button"),
             ("Settings", "button"), ("Help", "link")],
    "browser": [("Search", "field"), ("New tab", "button"), ("Downloads", "listitem"),
                ("History", "listitem"), ("Bookmarks", "listitem"),
                ("Settings", "button"), ("Extensions", "listitem"),
                ("Close tab", "button"), ("Back", "button"), ("Forward", "button"),
                ("Reload", "button"), ("Home", "button"), ("Profile", "button")],
    "settings": [("Wi-Fi", "switch"), ("Bluetooth", "switch"),
                 ("Airplane mode", "switch"), ("Brightness", "slider"),
                 ("Volume", "slider"), ("Display", "listitem"), ("Sound", "listitem"),
                 ("Privacy", "listitem"), ("Security", "listitem"),
                 ("Accounts", "listitem"), ("Update", "button"),
                 ("Notifications", "switch"), ("Dark mode", "switch")],
    "explorer": [("Downloads", "listitem"), ("Documents", "listitem"),
                 ("Desktop", "listitem"), ("Pictures", "listitem"),
                 ("Music", "listitem"), ("Videos", "listitem"),
                 ("New folder", "button"), ("Delete", "button"),
                 ("Rename", "button"), ("Copy", "button"), ("Paste", "button"),
                 ("Search", "field"), ("This PC", "listitem")],
    "chat": [("Send", "button"), ("Message", "field"), ("Search", "field"),
             ("Attach", "button"), ("Voice call", "button"),
             ("Video call", "button"), ("Mute", "switch"), ("Block", "button"),
             ("Delete chat", "button"), ("Archive chat", "button"),
             ("Profile", "button"), ("Settings", "button")],
}

# Query rewrites: label -> Hinglish / synonym phrasing a user might say.
HINGLISH = {"Send": "bhej", "Search": "khoj", "Search mail": "khoj",
            "Close tab": "band", "Delete": "hatao", "Settings": "setting",
            "Downloads": "download", "Documents": "dastavez",
            "Pictures": "tasveer", "Volume": "awaaz", "Back": "wapas",
            "Help": "madad", "New tab": "naya tab", "New folder": "naya folder"}
SYNONYM = {"Send": "submit", "Search": "find", "Delete": "remove",
           "Settings": "preferences", "Back": "previous", "Close tab": "exit tab"}


def _typo(rng: random.Random, label: str) -> str:
    words = label.split()
    i = rng.randrange(len(words))
    w = words[i]
    if len(w) >= 5:
        j = rng.randrange(1, len(w) - 1)
        words[i] = w[:j] + w[j + 1] + w[j] + w[j + 2:]  # swap neighbours
    return " ".join(words)


def _action_for(role: str) -> str:
    if role == "field":
        return "type"
    if role in ("switch", "checkbox"):
        return "toggle"
    if role == "listitem":
        return "select"
    return "click"


def make_scene(rng: random.Random, app: str, scene_id: int,
               duplicate_rate: float = 0.45) -> list[dict]:
    """One app scene on a jittered grid + OCR/icon duplicates of some items."""
    items = list(APPS[app])
    rng.shuffle(items)
    elements: list[dict] = []
    cols = 4
    for i, (label, role) in enumerate(items):
        col, row = i % cols, i // cols
        x = 80 + col * 440 + rng.randint(-24, 24)
        y = 90 + row * 150 + rng.randint(-18, 18)
        w = rng.randint(150, 300) if role in ("field", "listitem", "slider") \
            else rng.randint(96, 190)
        h = rng.randint(34, 52)
        source = rng.choice(["uia", "uia", "dom", "desktop"])
        el = {"id": f"s{scene_id}-{i}", "target_id": f"s{scene_id}-{i}",
              "text": label, "role": role, "rect": [x, y, x + w, y + h],
              "source": source, "confidence": round(rng.uniform(0.90, 0.99), 3),
              "enabled": True, "app": app}
        if role in ("switch", "checkbox"):
            el["selected"] = rng.random() < 0.5
        elements.append(el)
        # Multi-source duplicate: same control seen by OCR (jittered box,
        # role degraded to text) — dedup should collapse these.
        if rng.random() < duplicate_rate:
            jx, jy = rng.randint(-4, 4), rng.randint(-3, 3)
            elements.append({
                "id": f"s{scene_id}-{i}-ocr", "target_id": f"s{scene_id}-{i}",
                "text": label, "role": "text",
                "rect": [x + jx, y + jy, x + w + jx, y + h + jy],
                "source": "ocr", "confidence": round(rng.uniform(0.72, 0.90), 3),
                "app": app})
    rng.shuffle(elements)
    return elements


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, int(round(pct / 100.0 * len(ordered))) - 1))
    return ordered[rank]


def run_accuracy(seed: int, scenes: int) -> dict:
    rng = random.Random(seed)
    trials = correct = wrong_click = ambiguous = low = 0
    amb_trials = amb_detected = 0
    absent_trials = absent_safe = 0
    dedup_before = dedup_after = 0
    by_kind: dict[str, list[int]] = {}

    for scene_id in range(scenes):
        app = rng.choice(sorted(APPS))
        elements = make_scene(rng, app, scene_id)
        dedup_before += len(elements)
        dedup_after += len(dedup_elements(elements))
        primaries = [e for e in elements if e["source"] != "ocr"]

        # --- unambiguous trials: one query per scene, varied phrasing ---
        kind_roll = rng.random()
        if kind_roll < 0.30:
            kind = "exact"
        elif kind_roll < 0.55:
            kind = "hinglish"
        elif kind_roll < 0.70:
            kind = "synonym"
        elif kind_roll < 0.90:
            kind = "typo"
        else:
            kind = "exact"
        pool = primaries
        if kind == "hinglish":
            pool = [e for e in primaries if e["text"] in HINGLISH] or primaries
        elif kind == "synonym":
            pool = [e for e in primaries if e["text"] in SYNONYM] or primaries
        target = rng.choice(pool)
        label = target["text"]
        if kind == "hinglish" and label in HINGLISH:
            query = HINGLISH[label]
        elif kind == "synonym" and label in SYNONYM:
            query = SYNONYM[label]
        elif kind == "typo":
            query = _typo(rng, label)
        elif kind_roll >= 0.90:
            query = label.lower()
        else:
            kind, query = "exact", label
        hint = None
        if rng.random() < 0.5:  # VLM point near the target, sometimes off
            cx = (target["rect"][0] + target["rect"][2]) / 2
            cy = (target["rect"][1] + target["rect"][3]) / 2
            hint = (cx + rng.randint(-70, 70), cy + rng.randint(-45, 45))
        result = ground(elements, query, action=_action_for(target["role"]),
                        hint_point=hint, screen_size=SCREEN, app=app)
        trials += 1
        stats = by_kind.setdefault(kind, [0, 0])
        stats[1] += 1
        if result.status == "ok":
            if result.best.element.get("target_id") == target["target_id"]:
                correct += 1
                stats[0] += 1
            else:
                wrong_click += 1
        elif result.status == "ambiguous":
            ambiguous += 1
        else:
            low += 1

        # --- genuinely ambiguous: twin identical controls, no hint ---
        twin_label, twin_role = rng.choice(
            [("Delete", "button"), ("OK", "button"), ("Open", "button"),
             ("Remove", "button")])
        twins = list(elements) + [
            {"id": "twin-a", "target_id": "twin-a", "text": twin_label,
             "role": twin_role, "rect": [240, 920, 380, 968], "source": "uia",
             "confidence": 0.96, "enabled": True, "app": app},
            {"id": "twin-b", "target_id": "twin-b", "text": twin_label,
             "role": twin_role, "rect": [1500, 920, 1640, 968], "source": "uia",
             "confidence": 0.96, "enabled": True, "app": app},
        ]
        # Remove any same-label primary so the twins are the only matches.
        twins = [e for e in twins
                 if e["target_id"].startswith("twin")
                 or e["text"].lower() != twin_label.lower()]
        amb_result = ground(twins, twin_label, action="click", screen_size=SCREEN)
        amb_trials += 1
        if amb_result.status == "ambiguous":
            amb_detected += 1
        elif amb_result.status == "ok":
            wrong_click += 1  # guessed between twins: a coin-flip click

        # --- absent target: must not click anything ---
        absent = ground(elements, rng.choice(
            ["Printer queue", "Quantum settings", "Export to PDF",
             "Sync now", "Bluetooth pairing wizard"]),
            action="click", screen_size=SCREEN)
        absent_trials += 1
        if absent.status != "ok":
            absent_safe += 1
        else:
            wrong_click += 1

    total_clicks = trials + amb_trials + absent_trials
    return {
        "trials": trials, "correct": correct,
        "accuracy@1": correct / trials if trials else 0.0,
        "ambiguous_rate": ambiguous / trials if trials else 0.0,
        "low_rate": low / trials if trials else 0.0,
        "wrong_click_rate": wrong_click / total_clicks if total_clicks else 0.0,
        "wrong_clicks": wrong_click,
        "amb_detection": amb_detected / amb_trials if amb_trials else 0.0,
        "absent_safe": absent_safe / absent_trials if absent_trials else 0.0,
        "dedup_before": dedup_before, "dedup_after": dedup_after,
        "dedup_reduction": 1.0 - dedup_after / dedup_before if dedup_before else 0.0,
        "by_kind": {k: (v[0], v[1]) for k, v in sorted(by_kind.items())},
    }


def make_large_scene(rng: random.Random, count: int) -> list[dict]:
    labels = [label for items in APPS.values() for label, _ in items]
    roles = ["button", "listitem", "link", "tab", "menuitem", "field"]
    elements = []
    for i in range(count):
        label = rng.choice(labels)
        if rng.random() < 0.7:
            label = f"{label} {i}"  # mostly-unique labels, like a real list view
        x, y = (i % 40) * 46, (i // 40) * 26
        elements.append({
            "id": i, "text": label, "role": rng.choice(roles),
            "rect": [x, y, x + 180, y + 24],
            "source": rng.choice(["uia", "dom", "ocr"]),
            "confidence": 0.95, "enabled": True})
    return elements


def run_latency(seed: int, count: int = 1500, repeats: int = 30) -> dict:
    rng = random.Random(seed + 1)
    elements = make_large_scene(rng, count)
    queries = ["Send", "bhej", "Settings", "setings", "Downloads",
               "Search", "khoj", "Delete", "Wi-Fi", "Profile"]
    index = ElementIndex(elements)
    linear_ms: list[float] = []
    index_ms: list[float] = []
    # Warm up both paths (caches, branch predictors) before timing.
    for q in queries:
        rank_elements(elements, q, top_k=10)
        index.rank(q, top_k=10)
    for _ in range(repeats):
        for q in queries:
            t0 = time.perf_counter()
            rank_elements(elements, q, top_k=10)
            linear_ms.append((time.perf_counter() - t0) * 1000.0)
            t0 = time.perf_counter()
            index.rank(q, top_k=10)
            index_ms.append((time.perf_counter() - t0) * 1000.0)
    return {
        "elements": count, "queries_timed": len(linear_ms),
        "index_build_ms": index.build_seconds * 1000.0,
        "linear_p50": _percentile(linear_ms, 50),
        "linear_p95": _percentile(linear_ms, 95),
        "index_p50": _percentile(index_ms, 50),
        "index_p95": _percentile(index_ms, 95),
        "index_stats": index.stats,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=20261227)
    parser.add_argument("--scenes", type=int, default=300)
    parser.add_argument("--large-elements", type=int, default=1500)
    args = parser.parse_args()

    acc = run_accuracy(args.seed, args.scenes)
    lat = run_latency(args.seed, args.large_elements)

    print(f"Grounding v2 benchmark (seed={args.seed}, scenes={args.scenes})")
    print(f"  accuracy@1 (unambiguous):  {acc['accuracy@1']:.3f} "
          f"({acc['correct']}/{acc['trials']})")
    for kind, (ok, total) in acc["by_kind"].items():
        print(f"    {kind:<9} {ok}/{total} = {ok / total:.3f}")
    print(f"  ambiguity rate:            {acc['ambiguous_rate']:.3f}")
    print(f"  low-confidence/not-found:  {acc['low_rate']:.3f}")
    print(f"  wrong-click rate:          {acc['wrong_click_rate']:.4f} "
          f"({acc['wrong_clicks']} wrong clicks)")
    print(f"  ambiguous-scene detection: {acc['amb_detection']:.3f}")
    print(f"  absent-target safe rate:   {acc['absent_safe']:.3f}")
    print(f"  dedup: {acc['dedup_before']} -> {acc['dedup_after']} elements "
          f"({acc['dedup_reduction']:.1%} reduction)")
    print(f"Latency on {lat['elements']}-element scene "
          f"({lat['queries_timed']} queries each):")
    print(f"  linear scan: p50={lat['linear_p50']:.2f} ms  p95={lat['linear_p95']:.2f} ms")
    print(f"  ElementIndex: p50={lat['index_p50']:.2f} ms  p95={lat['index_p95']:.2f} ms "
          f"(build {lat['index_build_ms']:.1f} ms, stats={lat['index_stats']})")
    if lat["index_p50"] > 0:
        print(f"  index speedup (p50): {lat['linear_p50'] / lat['index_p50']:.1f}x")

    ok = (acc["accuracy@1"] >= 0.90 and acc["wrong_click_rate"] <= 0.02
          and acc["amb_detection"] >= 0.95 and acc["absent_safe"] >= 0.95
          and lat["index_p50"] < lat["linear_p50"])
    print("PASS" if ok else "FAIL (thresholds: acc>=0.90, wrong<=0.02, "
          "amb>=0.95, absent>=0.95, index faster than linear)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
