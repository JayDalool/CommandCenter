"""CC-191 c1 (CC-179 c3, option a): a plan recorded on a ticket nobody sized stays proposed and asks the lead for a
size. It is never accepted (READY_TO_IMPLEMENT) until it is sized and technically reviewed (GYST-117 started unsized
with no review). No legacy hook here: these tests run the real rule."""
import unittest

from tests import test_flow as tf
from tests.helpers import legacy_plan

LEAD = "agent:coordinator"


class UnsizedPlan(tf.Base):
    def at(self, status, **fields):
        """An unsized ticket in INBOX, PROPOSED, RESEARCHING or READY_TO_IMPLEMENT (the last two through the old rule)."""
        k = self.ticket(**fields)
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        if status == "READY_TO_IMPLEMENT":
            with legacy_plan():
                self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-1")
        elif status == "RESEARCHING":
            self.ts.update(k, {"status": "RESEARCHING"}, "system:automation", trigger="test")
        elif status == "PROPOSED":
            self.ts.update(k, {"status": "PROPOSED"}, "system:automation", trigger="test")
        self.assertEqual(self.status(k), status)
        return k

    def count(self, k, kind):
        return self.pl.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind=?",
                                  (self.ts._id_of(k), kind)).fetchone()[0]

    def events(self, k, kind):
        return [r[0] for r in self.pl.db.execute("SELECT trigger FROM ticket_events WHERE ticket_id=? AND kind=?",
                                                 (self.ts._id_of(k), kind))]

    def record(self, k):
        return self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-2")

    def test_a_plan_on_an_unsized_ticket_stays_proposed_and_asks_for_a_size(self):
        want = {"INBOX": ("INBOX", "intake"), "PROPOSED": ("PROPOSED", "intake"),
                "RESEARCHING": ("RESEARCHING", "criteria --size"),
                "READY_TO_IMPLEMENT": ("RESEARCHING", "criteria --size")}
        for status, (after, step) in want.items():
            with self.subTest(status):
                k = self.at(status)
                accepted = self.count(k, "pipeline.plan_accepted")
                self.record(k)
                w = self.pl.work(k)
                self.assertEqual((self.status(k), w["planState"], w["gate"]), (after, "proposed", None))
                self.assertNotEqual(self.status(k), "READY_TO_IMPLEMENT")
                self.assertEqual(self.count(k, "pipeline.plan_accepted"), accepted)
                self.assertEqual(self.count(k, "pipeline.size_needed"), 1)
                self.assertIn(step, self.events(k, "pipeline.size_needed")[0])
                self.assertEqual(w["flow"]["waitingOn"], "lead")
                self.refused(409, self.pl.start, k, f"{k}-x", tf.WT + k, LEAD)

    def test_the_plan_event_says_a_size_is_needed(self):
        # Slack shows only pipeline.plan (notify TEAM_KINDS has no size_needed), so its own text must ask.
        k = self.at("INBOX")
        self.record(k)
        self.assertIn("size needed", self.events(k, "pipeline.plan")[-1])

    def test_a_security_label_opens_no_gate_and_a_legacy_open_plan_gate_is_cleared(self):
        k = self.at("INBOX", labels=["security"])
        with legacy_plan():
            self.record(k)
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.record(k)
        w = self.pl.work(k)
        self.assertEqual((w["gate"], w["planState"], self.status(k)), (None, "proposed", "RESEARCHING"))
        self.assertIn("owner:plan", w["confirmed"])         # sticky: sizing goes through the owner policy

    def test_sizing_in_researching_is_accepted_and_the_next_plan_goes_to_technical_review(self):
        k = self.at("RESEARCHING")
        self.record(k)
        self.pl.define(k, LEAD, criteria=["Five comps show"], size="standard", priority="MEDIUM")
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "standard")
        self.record(k)
        f = self.pl._flow(self.ts._id_of(k))
        self.assertIsNotNone(f["reviewDue"])
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "techReview")

    def test_after_sizing_from_inbox_the_reviewed_plan_is_accepted_and_start_works(self):
        k = self.at("INBOX")
        self.record(k)
        self.pl.intake(k, "standard", ["Five comps show"], LEAD, priority="MEDIUM")
        self.record(k)
        self.assertEqual(self.pl.work(k)["flow"]["stage"], "techReview")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["planState"]), ("READY_TO_IMPLEMENT", "accepted"))
        self.assertEqual(self.pl.start(k, f"{k}-x", tf.WT + k, LEAD)[0]["status"], "IN_PROGRESS")

    def test_a_risky_size_opens_jays_gate_at_approval_and_start_waits_for_him(self):
        k = self.at("RESEARCHING")
        self.record(k)
        self.pl.define(k, LEAD, criteria=["Five comps show"], size="risky", priority="MEDIUM")
        self.record(k)
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.refused(409, self.pl.start, k, f"{k}-x", tf.WT + k, LEAD)
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.pl.start(k, f"{k}-x", tf.WT + k, LEAD)[0]["status"], "IN_PROGRESS")

    def test_a_security_labelled_unsized_ticket_is_sized_risky_and_needs_jay_after_review(self):
        k = self.at("RESEARCHING", labels=["security"])
        with legacy_plan():
            self.record(k)
        self.record(k)
        self.pl.define(k, LEAD, criteria=["Five comps show"], size="standard", priority="MEDIUM")
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "risky")     # the owner policy decides, not the lead
        self.record(k)
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.refused(409, self.pl.start, k, f"{k}-x", tf.WT + k, LEAD)
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.pl.start(k, f"{k}-x", tf.WT + k, LEAD)[0]["status"], "IN_PROGRESS")


class LegacyPlanHook(tf.Base):
    def test_legacy_plan_patches_a_real_attribute_and_only_inside_its_block(self):
        k = self.ticket()
        with legacy_plan():
            self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-1")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        k2 = self.ticket()
        self.pl.plan(k2, tf.PLAN, "agent:planner", session="inv-1")
        self.assertNotEqual(self.status(k2), "READY_TO_IMPLEMENT")
        from ccd.pipeline import Pipeline
        self.assertTrue(hasattr(Pipeline, "_unsized_plan"))


if __name__ == "__main__":
    unittest.main()
