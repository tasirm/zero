"""Tests for zero_app.grounding (multi-signal grounding v2).

Pure stdlib / unittest style so they run under pytest on Windows and
``python3 -m unittest`` on Linux alike.  No Windows imports.
"""

from __future__ import annotations

import copy
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zero_app.grounding import (  # noqa: E402
    ElementIndex,
    box_iou,
    canonical_tokens,
    choose_capture_roi,
    dedup_elements,
    element_center,
    element_rect,
    ground,
    normalize_text,
    rank_elements,
    score_element,
    text_score,
    verify_click,
)

SCREEN = (1920, 1080)


def el(text, role="button", rect=(100, 100, 260, 144), source="uia", **kw):
    base = {"text": text, "role": role, "rect": list(rect),
            "source": source, "confidence": 0.95, "enabled": True}
    base.update(kw)
    return base


MAIL = [
    el("Send", rect=(700, 600, 800, 640)),
    el("Send later", rect=(820, 600, 960, 640)),
    el("Discard", rect=(980, 600, 1100, 640)),
    el("To", role="field", rect=(100, 200, 700, 240), source="dom"),
    el("Subject", role="field", rect=(100, 260, 700, 300), source="dom"),
    el("Search mail", role="field", rect=(100, 80, 500, 120), source="dom"),
    el("Inbox", role="listitem", rect=(40, 200, 240, 236)),
    el("Settings", rect=(1700, 60, 1840, 104)),
]


class TestNormalizeAndTextScore(unittest.TestCase):
    def test_normalize_case_punctuation_shortcut(self):
        self.assertEqual(normalize_text("  Send (Ctrl+Enter)… "), "send")
        self.assertEqual(normalize_text("Séttings!"), "settings")
        self.assertEqual(normalize_text("Wi-Fi"), "wi fi")
        self.assertEqual(normalize_text(None), "")

    def test_canonical_synonyms(self):
        self.assertEqual(canonical_tokens("bhej do"), ["send"])
        self.assertEqual(canonical_tokens("khoj karo"), ["search"])
        self.assertEqual(canonical_tokens("band karo"), ["close"])
        self.assertEqual(canonical_tokens("sign in"), ["login"])

    def test_text_score_ordering(self):
        self.assertEqual(text_score("Send", "Send"), 1.0)
        self.assertGreater(text_score("bhej", "Send"), 0.90)       # Hinglish
        self.assertGreater(text_score("khoj", "Search"), 0.90)
        self.assertGreater(text_score("band", "Close"), 0.90)
        self.assertGreater(text_score("submit", "Send"), 0.90)     # synonym
        self.assertGreater(text_score("Send", "Send later"), 0.75)
        self.assertLess(text_score("Send", "Send later"),
                        text_score("Send", "Send"))
        self.assertGreater(text_score("setings", "Settings"), 0.80)  # typo
        self.assertGreater(text_score("downlaods", "Downloads"), 0.80)
        self.assertEqual(text_score("Send", "Discard"), 0.0)
        self.assertEqual(text_score("", "Send"), 0.0)

    def test_extra_content_words_weaken_match(self):
        # "Quantum settings" is not the Settings button.
        self.assertLess(text_score("Quantum settings", "Settings"), 0.62)
        self.assertLess(text_score("Bluetooth pairing wizard", "Bluetooth"), 0.62)
        # ...but filler/action words don't.
        self.assertGreater(text_score("settings page", "Settings"), 0.75)
        self.assertGreater(text_score("click send", "Send"), 0.75)


class TestGrounding(unittest.TestCase):
    def test_exact_and_hinglish_ground_ok(self):
        for query in ("Send", "bhej", "submit"):
            result = ground(MAIL, query, screen_size=SCREEN)
            self.assertEqual(result.status, "ok", query)
            self.assertEqual(result.best.text, "Send")
            self.assertEqual(result.recommendation, "click")
            self.assertGreater(result.best.confidence, 0.80)

    def test_search_field_for_type_action(self):
        result = ground(MAIL, "khoj", action="type", screen_size=SCREEN)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.best.text, "Search mail")
        self.assertEqual(result.best.role, "field")

    def test_role_preference_type_vs_click(self):
        scene = [el("Email", role="text", rect=(100, 100, 300, 140), source="ocr"),
                 el("Email", role="field", rect=(100, 200, 500, 244), source="dom")]
        typed = ground(scene, "Email", action="type", screen_size=SCREEN)
        self.assertEqual(typed.best.role, "field")
        # Same label, two places, click action: field still beats OCR text
        # on source+role, and the margin is decisive (no false ambiguity).
        clicked = ground(scene, "Email", action="click", screen_size=SCREEN)
        self.assertEqual(clicked.status, "ok")
        self.assertEqual(clicked.best.role, "field")

    def test_toggle_prefers_switch_over_button(self):
        scene = [el("Wi-Fi", role="button", rect=(100, 100, 300, 144)),
                 el("Wi-Fi", role="switch", rect=(100, 200, 300, 244),
                    selected=False)]
        result = ground(scene, "Wi-Fi", action="toggle", screen_size=SCREEN)
        self.assertEqual(result.best.role, "switch")

    def test_disabled_and_hidden_penalised(self):
        scene = [el("Send", rect=(100, 100, 260, 144), enabled=False),
                 el("Send", rect=(100, 300, 260, 344), enabled=True)]
        result = ground(scene, "Send", screen_size=SCREEN)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.best.rect[1], 300)
        only_disabled = ground(scene[:1], "Send", screen_size=SCREEN)
        self.assertNotEqual(only_disabled.status, "ok")
        hidden = ground([el("Send", state="hidden")], "Send", screen_size=SCREEN)
        self.assertNotEqual(hidden.status, "ok")

    def test_source_reliability_dom_beats_ocr(self):
        scene = [el("Profile", rect=(100, 100, 300, 144), source="ocr",
                    confidence=0.80),
                 el("Profile", rect=(100, 300, 300, 344), source="dom",
                    confidence=0.98)]
        ranked = rank_elements(scene, "Profile", screen_size=SCREEN)
        self.assertEqual(ranked[0].element["source"], "dom")
        self.assertGreater(ranked[0].confidence, ranked[1].confidence)

    def test_hint_point_disambiguates(self):
        scene = [el("Delete", rect=(100, 600, 260, 644)),
                 el("Delete", rect=(1500, 600, 1660, 644))]
        no_hint = ground(scene, "Delete", screen_size=SCREEN)
        self.assertEqual(no_hint.status, "ambiguous")
        hinted = ground(scene, "Delete", hint_point=(1580, 622),
                        screen_size=SCREEN)
        self.assertEqual(hinted.status, "ok")
        self.assertEqual(hinted.best.rect[0], 1500)

    def test_previous_element_proximity(self):
        scene = [el("Reply", rect=(100, 100, 260, 144)),
                 el("Reply", rect=(1500, 900, 1660, 944))]
        prev = el("Message body", role="text", rect=(120, 180, 600, 400))
        result = ground(scene, "Reply", previous=prev, screen_size=SCREEN)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.best.rect[0], 100)

    def test_size_sanity_tiny_and_huge(self):
        scene = [el("Send", rect=(100, 100, 104, 104)),                 # speck
                 el("Send", rect=(0, 0, 1900, 1000), role="pane"),      # pane
                 el("Send", rect=(700, 600, 820, 644))]                 # real
        result = ground(scene, "Send", screen_size=SCREEN)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.best.rect[0], 700)

    def test_app_hint(self):
        scene = [el("Settings", rect=(100, 100, 300, 144), app="browser"),
                 el("Settings", rect=(100, 300, 300, 344), app="mail")]
        result = ground(scene, "Settings", app="mail", screen_size=SCREEN)
        self.assertEqual(result.best.element["app"], "mail")

    def test_desired_selected_state(self):
        scene = [el("Dark mode", role="switch", rect=(100, 100, 340, 144),
                    selected=True),
                 el("Dark mode", role="switch", rect=(100, 300, 340, 344),
                    selected=False)]
        result = ground(scene, "Dark mode", action="toggle",
                        desired_selected=True, screen_size=SCREEN)
        # The already-on switch needs no action; the off one is the target.
        self.assertEqual(result.best.rect[1], 300)

    def test_object_elements_and_alt_shapes(self):
        class Obj:
            text, role, source, confidence = "Send", "button", "uia", 0.95
            rect = (700, 600, 800, 640)
        self.assertEqual(ground([Obj()], "Send").best.text, "Send")
        alt = {"name": "Send", "role": "pushbutton", "x": 700, "y": 600,
               "width": 100, "height": 40, "source": "uia"}
        self.assertEqual(element_rect(alt), (700.0, 600.0, 800.0, 640.0))
        self.assertEqual(element_center(alt), (750.0, 620.0))
        self.assertEqual(ground([alt], "bhej").status, "ok")

    def test_score_element_breakdown_and_calibration(self):
        scored = score_element(MAIL[0], "Send", screen_size=SCREEN)
        self.assertTrue(0.0 <= scored.confidence <= 0.99)
        for key in ("text", "role", "source", "state", "size"):
            self.assertIn(key, scored.breakdown)
        weak = score_element(MAIL[2], "Send", screen_size=SCREEN)
        self.assertLess(weak.confidence, 0.30)


class TestAmbiguity(unittest.TestCase):
    def test_identical_twins_ambiguous_ask(self):
        scene = [el("Delete", rect=(100, 600, 260, 644)),
                 el("Delete", rect=(1500, 600, 1660, 644)),
                 el("Cancel", rect=(700, 600, 860, 644))]
        result = ground(scene, "Delete", screen_size=SCREEN)
        self.assertEqual(result.status, "ambiguous")
        self.assertEqual(result.recommendation, "ask")
        self.assertGreaterEqual(len(result.candidates), 2)
        self.assertFalse(result.ok)

    def test_same_control_two_sources_not_ambiguous(self):
        scene = [el("Send", rect=(700, 600, 800, 640), source="uia"),
                 el("Send", role="text", rect=(702, 602, 798, 638),
                    source="ocr", confidence=0.80)]
        result = ground(scene, "Send", screen_size=SCREEN)
        self.assertEqual(result.status, "ok")

    def test_absent_target_not_found_or_low(self):
        for query in ("Printer queue", "Quantum settings", "Export to PDF"):
            result = ground(MAIL, query, screen_size=SCREEN)
            self.assertIn(result.status, ("not_found", "low_confidence"), query)
            self.assertIn(result.recommendation, ("ask", "zoom", "retry",
                                                   "reobserve"))
            self.assertFalse(result.ok)

    def test_low_confidence_recommends_zoom_with_hint(self):
        scene = [el("Send", role="text", source="ocr", confidence=0.55,
                    rect=(700, 600, 760, 624))]
        result = ground(scene, "Send message now please", hint_point=(730, 612),
                        screen_size=SCREEN)
        self.assertIn(result.status, ("low_confidence", "ok"))
        if result.status == "low_confidence":
            self.assertEqual(result.recommendation, "zoom")

    def test_empty_scene(self):
        result = ground([], "Send")
        self.assertEqual(result.status, "not_found")
        self.assertIsNone(result.best)


class TestDedup(unittest.TestCase):
    def test_merges_multisource_keeps_best_and_metadata(self):
        scene = [
            el("Send", rect=(700, 600, 800, 640), source="ocr",
               role="text", confidence=0.80),
            el("Send", rect=(700, 600, 800, 640), source="uia",
               confidence=0.95, selector="#send"),
            el("Discard", rect=(820, 600, 960, 640)),
        ]
        merged = dedup_elements(scene)
        self.assertEqual(len(merged), 2)
        send = next(m for m in merged if m["text"] == "Send")
        self.assertEqual(send["source"], "uia")
        self.assertEqual(send["sources"], ["uia", "ocr"])
        self.assertEqual(send["merged_count"], 2)
        self.assertEqual(send["selector"], "#send")
        self.assertGreater(send["confidence"], 0.95)  # corroboration boost
        self.assertLessEqual(send["confidence"], 0.99)
        self.assertEqual(send["center"], [750.0, 620.0])

    def test_distinct_same_label_controls_kept(self):
        scene = [el("Delete", rect=(100, 600, 260, 644)),
                 el("Delete", rect=(1500, 600, 1660, 644))]
        self.assertEqual(len(dedup_elements(scene)), 2)

    def test_overlapping_different_labels_kept(self):
        scene = [el("Send", rect=(700, 600, 800, 640)),
                 el("Attach", rect=(705, 602, 798, 638))]
        self.assertEqual(len(dedup_elements(scene)), 2)

    def test_icon_inside_button_merges(self):
        scene = [el("Settings", rect=(1700, 60, 1840, 104), source="uia"),
                 el("Settings", role="icon", rect=(1752, 66, 1788, 98),
                    source="icon", confidence=0.75)]
        merged = dedup_elements(scene)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["role"], "button")

    def test_inputs_not_mutated_and_order_preserved(self):
        scene = [el("Bravo", rect=(100, 300, 300, 344)),
                 el("Alpha", rect=(100, 100, 300, 144)),
                 el("Alpha", role="text", rect=(100, 100, 300, 144),
                    source="ocr", confidence=0.8)]
        snapshot = copy.deepcopy(scene)
        merged = dedup_elements(scene)
        self.assertEqual(scene, snapshot)
        self.assertEqual([m["text"] for m in merged], ["Bravo", "Alpha"])

    def test_box_iou(self):
        self.assertEqual(box_iou((0, 0, 100, 100), (0, 0, 100, 100)), 1.0)
        self.assertEqual(box_iou((0, 0, 100, 100), (200, 0, 300, 100)), 0.0)
        self.assertAlmostEqual(box_iou((0, 0, 100, 100), (50, 0, 150, 100)),
                               1 / 3, places=3)


def _random_scene(rng: random.Random, count: int) -> list[dict]:
    labels = ["Send", "Search", "Settings", "Downloads", "Delete", "Profile",
              "Inbox", "Wi-Fi", "Bluetooth", "Documents", "Reply", "Forward",
              "Archive", "Message", "Home", "Back", "Next", "Save", "Cancel"]
    roles = ["button", "listitem", "link", "tab", "field", "switch"]
    scene = []
    for i in range(count):
        x, y = (i % 12) * 150, (i // 12) * 90
        scene.append(el(rng.choice(labels), role=rng.choice(roles),
                        rect=(x, y, x + 140, y + 44),
                        source=rng.choice(["uia", "dom", "ocr"])))
    return scene


class TestElementIndex(unittest.TestCase):
    def test_index_matches_brute_force_top1(self):
        rng = random.Random(7)
        scene = _random_scene(rng, 240)
        index = ElementIndex(scene)
        self.assertEqual(len(index), 240)
        for query in ("Send", "bhej", "khoj", "setings", "Downloads",
                      "downlaods", "Profile", "Wi-Fi", "hatao", "Save"):
            brute = rank_elements(scene, query, screen_size=SCREEN)
            fast = index.rank(query, screen_size=SCREEN)
            self.assertTrue(fast, query)
            self.assertEqual(fast[0].text, brute[0].text, query)
            self.assertAlmostEqual(fast[0].score, brute[0].score, places=6,
                                   msg=query)
            self.assertEqual(index.query(query, screen_size=SCREEN).status,
                             ground(scene, query, screen_size=SCREEN,
                                    dedup=False).status, query)

    def test_index_add_and_stats(self):
        index = ElementIndex(MAIL)
        index.add(el("Quantum", rect=(100, 900, 300, 944)))
        self.assertEqual(len(index), len(MAIL) + 1)
        self.assertEqual(index.query("Quantum").best.text, "Quantum")
        stats = index.stats
        self.assertGreater(stats["tokens"], 0)
        self.assertGreaterEqual(stats["build_ms"], 0)

    def test_index_ambiguity_preserved(self):
        scene = [el("Delete", rect=(100, 600, 260, 644)),
                 el("Delete", rect=(1500, 600, 1660, 644))]
        self.assertEqual(ElementIndex(scene).query("Delete").status, "ambiguous")


class TestVerifyClick(unittest.TestCase):
    def test_unchanged_scene_is_failure_with_recovery(self):
        result = verify_click(MAIL, copy.deepcopy(MAIL), target=MAIL[0])
        self.assertEqual(result.status, "failure")
        self.assertEqual(result.recovery, "reobserve")
        with_next = verify_click(MAIL, copy.deepcopy(MAIL), target=MAIL[0],
                                 candidates=[MAIL[1]])
        self.assertEqual(with_next.recovery, "retry_next_candidate")

    def test_target_disappeared_is_success(self):
        after = [e for e in MAIL if e["text"] != "Send"]
        result = verify_click(MAIL, after, target=MAIL[0])
        self.assertEqual(result.status, "success")
        self.assertEqual(result.recovery, "none")

    def test_dialog_appeared_is_success(self):
        after = MAIL + [el("Confirm delete?", role="dialog",
                           rect=(700, 400, 1200, 700)),
                        el("Yes", rect=(760, 620, 880, 664)),
                        el("No", rect=(900, 620, 1020, 664))]
        result = verify_click(MAIL, after, target=MAIL[2])
        self.assertEqual(result.status, "success")
        self.assertTrue(result.signals["dialog_or_menu_appeared"])

    def test_toggle_flip_and_no_flip(self):
        before = [el("Wi-Fi", role="switch", rect=(100, 100, 340, 144),
                     selected=False)]
        after = [el("Wi-Fi", role="switch", rect=(100, 100, 340, 144),
                    selected=True)]
        ok = verify_click(before, after, target=before[0], action="toggle",
                          desired_selected=True)
        self.assertEqual(ok.status, "success")
        bad = verify_click(before, copy.deepcopy(before), target=before[0],
                           action="toggle", desired_selected=True)
        self.assertEqual(bad.status, "failure")

    def test_typing_and_focus(self):
        before = [el("Search", role="field", rect=(100, 100, 600, 144))]
        after = [el("hello zero", role="field", rect=(100, 100, 600, 144))]
        result = verify_click(before, after, target=before[0], action="type",
                              expected_text="hello zero")
        self.assertEqual(result.status, "success")
        focus = verify_click(MAIL, copy.deepcopy(MAIL), target=MAIL[3],
                             action="type", focused_before=MAIL[0],
                             focused_after=MAIL[3])
        self.assertEqual(focus.status, "success")

    def test_empty_after_is_indeterminate(self):
        result = verify_click(MAIL, [], target=MAIL[0])
        self.assertEqual(result.status, "indeterminate")
        self.assertEqual(result.recovery, "reobserve")

    def test_small_unexplained_change_indeterminate(self):
        before = [el(f"Item {i}", role="listitem",
                     rect=(100, 60 + i * 50, 400, 100 + i * 50))
                  for i in range(20)]
        after = copy.deepcopy(before)
        after[3] = el("Item changed", role="listitem", rect=(100, 210, 400, 250))
        result = verify_click(before, after, target=before[0])
        self.assertEqual(result.status, "indeterminate")


class TestChooseCaptureRoi(unittest.TestCase):
    def test_full_frame_first_look(self):
        decision = choose_capture_roi(SCREEN)
        self.assertEqual(decision.mode, "full")
        self.assertEqual(decision.rect, (0, 0, 1920, 1080))
        self.assertEqual(decision.capture_width, 1280)

    def test_dense_scene_wider_tight_budget_narrower(self):
        dense = choose_capture_roi(SCREEN, element_count=200)
        self.assertEqual(dense.capture_width, 1600)
        tight = choose_capture_roi(SCREEN, latency_budget_ms=60)
        self.assertEqual(tight.capture_width, 1024)
        self.assertLess(tight.estimated_latency_ms, dense.estimated_latency_ms)

    def test_window_crop(self):
        decision = choose_capture_roi(SCREEN, window_rect=(200, 100, 1600, 950),
                                      confidence=0.7)
        self.assertEqual(decision.mode, "window")
        self.assertEqual(decision.rect, (200, 100, 1600, 950))

    def test_zoom_on_low_confidence_hint(self):
        decision = choose_capture_roi(SCREEN, hint_point=(750, 620),
                                      confidence=0.30)
        self.assertEqual(decision.mode, "zoom")
        x1, y1, x2, y2 = decision.rect
        self.assertTrue(x1 <= 750 <= x2 and y1 <= 620 <= y2)
        self.assertLess(x2 - x1, SCREEN[0])
        # Lower confidence -> wider crop.
        surer = choose_capture_roi(SCREEN, hint_point=(750, 620),
                                   confidence=0.50)
        self.assertGreater(x2 - x1, surer.rect[2] - surer.rect[0])

    def test_zoom_clamped_to_screen_edges(self):
        decision = choose_capture_roi(SCREEN, hint_point=(5, 5),
                                      confidence=0.20)
        x1, y1, x2, y2 = decision.rect
        self.assertTrue(0 <= x1 < x2 <= SCREEN[0])
        self.assertTrue(0 <= y1 < y2 <= SCREEN[1])

    def test_high_confidence_target_tight_verify_crop(self):
        decision = choose_capture_roi(SCREEN, target_rect=(700, 600, 800, 640),
                                      confidence=0.95)
        self.assertEqual(decision.mode, "zoom")
        self.assertLess(decision.rect[2] - decision.rect[0], 500)
        self.assertLess(decision.estimated_latency_ms,
                        choose_capture_roi(SCREEN).estimated_latency_ms)

    def test_ambiguous_status_forces_zoom(self):
        decision = choose_capture_roi(SCREEN, hint_point=(750, 620),
                                      confidence=0.90,
                                      previous_status="ambiguous")
        self.assertEqual(decision.mode, "zoom")


if __name__ == "__main__":
    unittest.main()
