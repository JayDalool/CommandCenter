"""CC-207: a ticket whose plan once needed Jay keeps needing him. The sticky "owner:plan" mark opens the plan gate on
every later technical-review approval, so clearing the label and lowering the size (Developer Unlock) no longer lets
a new plan reach READY_TO_IMPLEMENT without Jay's press."""
import pathlib
import shutil
import unittest

from tests import test_flow as tf
from tests.helpers import legacy_plan

LEAD = "agent:coordinator"
ROOT = pathlib.Path(__file__).resolve().parents[2]


class StickyPlanGate(tf.Base):
    def approve(self, k):
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-%d" % self.n)
        self.n += 1

    def setUp(self):
        super().setUp()
        # CC-207: tf.Base opens a TaskStore and never closes it; left to the garbage collector its ResourceWarning
        # fires later, inside test_proof's stderr capture, and fails that test. Close it here, in this file only.
        self.addCleanup(self.ts.close)
        self.addCleanup(shutil.rmtree, self.pl.evidence_root, True)
        self.n = 10

    def replan_and_approve(self, k):
        self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-%d" % self.n)
        self.approve(k)

    def gated_by_label(self):
        k = self.planned(labels=["security"])      # risky by policy: the first approval opens the plan gate
        self.approve(k)
        w = self.pl.work(k)
        self.assertEqual((w["gate"], self.status(k)), ("plan", "RESEARCHING"))
        self.assertIn("owner:plan", w["confirmed"])
        return k

    def jay_clears_label_and_lowers(self, k):
        self.ts.update(k, {"labels": []}, "jay", trigger="test")
        self.pl.define(k, "jay", size="standard", developer=True)
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "standard")

    def assert_gated_again(self, k):
        w = self.pl.work(k)
        self.assertEqual((w["gate"], w["planState"], self.status(k)), ("plan", "proposed", "RESEARCHING"))
        self.assertIn("needed Jay before", w["gateReason"])
        # The event log must say the sticky mark, not size or labels, opened the gate (the board's reason stays as is).
        row = self.pl.db.execute("SELECT trigger, to_value, data FROM ticket_events WHERE ticket_id=? AND "
                                 "kind='pipeline.plan_reviewed' ORDER BY id DESC LIMIT 1",
                                 (self.ts._id_of(k),)).fetchone()
        self.assertIn("plan approved", " ".join(str(c) for c in row))
        self.assertIn("sticky owner:plan mark", " ".join(str(c) for c in row))
        self.refused(409, self.pl.start, k, f"{k}-x", tf.WT + k, LEAD)

    def test_c1_label_gate_then_label_removed_and_size_lowered_gates_the_next_approval(self):
        k = self.gated_by_label()
        self.jay_clears_label_and_lowers(k)
        self.replan_and_approve(k)
        self.assert_gated_again(k)
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertEqual(self.pl.start(k, f"{k}-x", tf.WT + k, LEAD)[0]["status"], "IN_PROGRESS")

    def test_c2_same_path_after_jay_confirmed_and_the_ticket_was_replanned(self):
        k = self.gated_by_label()
        self.pl.confirm(k, "plan", "jay")
        self.jay_clears_label_and_lowers(k)
        self.pl.replan(k, "scope changed", LEAD)
        self.replan_and_approve(k)
        self.assert_gated_again(k)

    def test_c3_size_raise_gate_then_jay_lowers_and_a_new_plan_is_gated(self):
        k = self.approved()
        self.pl.define(k, LEAD, size="risky")
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.pl.define(k, "jay", size="standard", developer=True)
        self.pl.replan(k, "scope changed", LEAD)
        self.replan_and_approve(k)
        self.assert_gated_again(k)

    def test_c4_a_standard_ticket_is_never_gated_and_send_back_is_unchanged(self):
        k = self.planned()
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "no", session="tr-1")
        self.assertIsNone(self.pl.work(k)["gate"])
        self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-2")
        self.approve(k)
        w = self.pl.work(k)
        self.assertEqual((w["gate"], self.status(k)), (None, "READY_TO_IMPLEMENT"))
        self.assertNotIn("owner:plan", w["confirmed"])

    def test_c4b_a_replanned_ticket_holding_owner_accept_is_not_gated(self):
        # owner:accept is a different mark; only owner:plan is sticky.
        k = self.approved()
        self.pl.replan(k, "scope changed", LEAD)       # replan() records owner:accept
        self.assertIn("owner:accept", self.pl.work(k)["confirmed"])
        self.replan_and_approve(k)
        w = self.pl.work(k)
        self.assertEqual((w["gate"], self.status(k)), (None, "READY_TO_IMPLEMENT"))
        self.assertNotIn("owner:plan", w["confirmed"])

    def test_c4c_send_back_keeps_the_sticky_mark_and_the_next_approval_is_still_gated(self):
        k = self.gated_by_label()
        self.pl.confirm(k, "plan", "jay")
        self.jay_clears_label_and_lowers(k)
        self.pl.replan(k, "scope changed", LEAD)
        self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-a")
        self.pl.plan_review(k, "SEND_BACK", "agent:tech-reviewer", "no", session="tr-a")
        self.assertIn("owner:plan", self.pl.work(k)["confirmed"])     # a send-back never clears the mark
        self.assertIsNone(self.pl.work(k)["gate"])
        self.replan_and_approve(k)
        self.assert_gated_again(k)

    def test_c5_an_unsized_ticket_gated_once_stays_gated_after_the_label_goes(self):
        k = self.ticket(labels=["security"])
        with legacy_plan():                            # CC-191: today an unsized plan is PROPOSED, so gate it the old way
            self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-1")
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.ts.update(k, {"labels": []}, "jay", trigger="test")
        self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-2")
        w = self.pl.work(k)
        self.assertEqual((w["gate"], w["planState"], self.status(k)), (None, "proposed", "RESEARCHING"))
        self.assertIn("owner:plan", w["confirmed"])    # sticky: sizing goes through the owner policy
        self.pl.define(k, LEAD, criteria=["Five comps show"], size="standard", priority="MEDIUM")
        self.replan_and_approve(k)
        self.assert_gated_again(k)

    def test_c6_the_api_and_flow_docs_name_the_sticky_rule(self):
        for rel in ("docs/API.md", "docs/flow/FLOW.md"):
            with self.subTest(rel):
                self.assertIn("owner:plan", (ROOT / rel).read_text())
                self.assertIn("CC-207", (ROOT / rel).read_text())


if __name__ == "__main__":
    unittest.main()
