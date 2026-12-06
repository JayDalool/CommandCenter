"""CC-122: the HQ QC section's card building, pass/fail and fail message, on synthetic data only."""
import unittest

from ccd import qc

UI = """# UI tests

- [ ] CC-200 · HQ budgets: move the sliders, save · http://127.0.0.1:7777/#/budgets
- [ ] CC-100 · HQ ticket page: edit criteria · http://127.0.0.1:7777/#/tasks/CC-100
- this prose line is not a checkbox
"""

SHIPPED = [
    {"key": "CC-100", "title": "Ticket page", "version": "1.4.0", "shippedAt": "2026-12-01T10:00:00Z",
     "changed": "criteria editing", "link": "https://example.invalid/t/CC-100"},
    {"key": "CC-200", "title": "Budgets", "version": "1.5.0", "shippedAt": "2026-12-03T09:00:00Z",
     "changed": "weekly budget", "link": "https://example.invalid/t/CC-200"},
    {"key": "CC-300", "title": "No UI line yet", "version": "1.6.0", "shippedAt": "2026-12-02T09:00:00Z"},
]


class CardBuilding(unittest.TestCase):
    def test_newest_first_from_synthetic_records(self):
        cards = qc.build_cards(SHIPPED, qc.ui_test_lines(UI), {})
        self.assertEqual([c["key"] for c in cards], ["CC-200", "CC-300", "CC-100"])

    def test_steps_come_from_the_ui_tests_line_and_prose_is_ignored(self):
        lines = qc.ui_test_lines(UI)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], {"ticket": "CC-200", "what": "HQ budgets: move the sliders, save",
                                    "link": "http://127.0.0.1:7777/#/budgets"})
        cards = qc.build_cards(SHIPPED, lines, {})
        self.assertEqual(cards[0]["steps"], "HQ budgets: move the sliders, save")

    def test_a_card_missing_its_ui_line_still_renders_and_says_so(self):
        cards = {c["key"]: c for c in qc.build_cards(SHIPPED, qc.ui_test_lines(UI), {})}
        self.assertIn("No UI_TESTS line", cards["CC-300"]["steps"])
        self.assertEqual(cards["CC-300"]["version"], "1.6.0")

    def test_a_card_with_no_release_link_falls_back_to_the_ui_line_link(self):
        shipped = [{"key": "CC-200", "title": "Budgets", "version": "1.5.0", "shippedAt": "2026-12-03"}]
        card = qc.build_cards(shipped, qc.ui_test_lines(UI), {})[0]
        self.assertEqual(card["link"], "http://127.0.0.1:7777/#/budgets")


class PassAndFail(unittest.TestCase):
    def test_a_pass_stays_closed_on_rebuild(self):
        verdicts = {"CC-200": {"result": "pass", "note": "", "at": "2026-12-03T10:00:00Z"}}
        first = {c["key"]: c for c in qc.build_cards(SHIPPED, qc.ui_test_lines(UI), verdicts)}
        again = {c["key"]: c for c in qc.build_cards(SHIPPED, qc.ui_test_lines(UI), dict(verdicts))}
        self.assertTrue(first["CC-200"]["closed"])
        self.assertTrue(again["CC-200"]["closed"])

    def test_a_fail_stays_open_and_keeps_its_note(self):
        verdicts = {"CC-100": {"result": "fail", "note": "sliders do not save", "at": "x"}}
        card = {c["key"]: c for c in qc.build_cards(SHIPPED, qc.ui_test_lines(UI), verdicts)}["CC-100"]
        self.assertFalse(card["closed"])
        self.assertEqual(card["note"], "sliders do not save")

    def test_fail_message_names_the_ticket_version_note_and_link(self):
        verdicts = {"CC-100": {"result": "fail", "note": "sliders do not save", "at": "x"}}
        card = {c["key"]: c for c in qc.build_cards(SHIPPED, qc.ui_test_lines(UI), verdicts)}["CC-100"]
        msg = qc.fail_message(card)
        # The ticket link and the feature link are both in the message; the lead can open either.
        for part in ("CC-100", "1.4.0", "sliders do not save", "#/tasks/CC-100", card["link"]):
            self.assertIn(part, msg)

    def test_an_overlong_note_is_refused_not_cut(self):
        with self.assertRaises(ValueError):
            qc.check_note("x" * (qc.MAX_NOTE + 1))
        self.assertEqual(qc.check_note("  short   note "), "short note")


if __name__ == "__main__":
    unittest.main()


class StableOrder(unittest.TestCase):
    def test_cards_in_one_release_keep_one_order_between_loads(self):
        same = [{"key": k, "shippedAt": "20261204T020958Z"} for k in ("CC-9", "CC-1", "CC-5")]
        first = [c["key"] for c in qc.build_cards(same, [], {})]
        self.assertEqual(first, ["CC-9", "CC-5", "CC-1"])
        self.assertEqual([c["key"] for c in qc.build_cards(list(reversed(same)), [], {})], first)

    def test_a_ticket_with_no_criteria_says_so(self):
        c = qc.build_cards([{"key": "CC-2", "shippedAt": "x"}], [], {})[0]
        self.assertEqual(c["expected"], "No acceptance criteria recorded on the ticket.")

