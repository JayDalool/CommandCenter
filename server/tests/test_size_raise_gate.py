"""CC-179 PR 1: the lead raises a size up to Ready to Merge (never lowers it), and a raise to risky after the technical
review opens Jay's plan gate. The gate holds start, handoff and Ready to Merge until he answers; a block, a second
code-review send-back or a second failed user check must never clear it (confirm(failure) reopens it)."""
import unittest

from ccd import flow
from ccd.tasks import TaskError
from tests import test_flow as tf
from tests.helpers import legacy_plan

LEAD = "agent:coordinator"


class SizeRaiseGate(tf.Base):
    def at_status(self, status):
        k = self.approved()
        if status == "READY_TO_IMPLEMENT":
            return k
        self.in_review(k) if status != "IN_PROGRESS" else self.pl.start(k, f"{k}-x", tf.WT + k, LEAD)
        if status == "READY_TO_MERGE":
            self.passed(k)
            self.pl.review(k, "APPROVE", tf.HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
            self.pl.confirm(k, "merge", "jay")
            self.assertEqual(self.status(k), "READY_TO_MERGE")
        return k

    def raised(self, status):
        k = self.at_status(status)
        self.pl.define(k, LEAD, size="risky")
        return k

    def kinds_of(self, k, kind):
        return self.pl.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind=?",
                                  (self.ts._id_of(k), kind)).fetchone()[0]

    def test_lead_raise_opens_the_plan_gate_and_keeps_the_review_at_every_open_stage(self):
        for status, after in (("READY_TO_IMPLEMENT", "READY_TO_IMPLEMENT"), ("IN_PROGRESS", "IN_PROGRESS"),
                              ("IN_REVIEW", "IN_REVIEW"), ("READY_TO_MERGE", "IN_REVIEW")):
            with self.subTest(status):
                k = self.at_status(status)
                before = self.kinds_of(k, "pipeline.gate_opened")
                reviews_before = self.pl.work(k)["planReviews"]
                self.pl.define(k, LEAD, size="risky")
                w = self.pl.work(k)
                self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "risky")
                self.assertEqual(w["gate"], "plan")
                self.assertEqual(self.status(k), after)
                self.assertEqual(w["planReview"]["verdict"], "APPROVE")
                self.assertEqual(w["planState"], "accepted")
                self.assertEqual(w["planReviews"], reviews_before)
                self.assertEqual(self.kinds_of(k, "pipeline.gate_opened"), before + 1)

    def test_a_raise_at_ready_to_merge_drops_the_merge_ok(self):
        k = self.raised("READY_TO_MERGE")
        self.assertFalse([g for g in self.pl.work(k)["confirmed"] if g.startswith("merge")])
        self.assertNotEqual(self.pl.work(k)["review"]["verdict"], "APPROVE")     # the code approval drops too
        self.assertEqual(self.pl.work(k)["gate"], "plan")

    def test_a_fresh_approval_does_not_overwrite_the_plan_gate_with_a_merge_gate(self):
        k = self.raised("READY_TO_MERGE")
        self.passed(k)
        self.pl.review(k, "APPROVE", tf.HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("IN_REVIEW", "plan"))

    def test_after_jay_confirms_the_poll_promotes_to_ready_to_merge_and_opens_the_merge_gate(self):
        k = self.raised("READY_TO_MERGE")
        self.passed(k)
        self.pl.review(k, "APPROVE", tf.HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.pl.sync_pr(k, self.pr())
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("IN_REVIEW", "plan"))
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.pl.sync_pr(k, self.pr())
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("READY_TO_MERGE", "merge"))

    def test_a_raise_in_researching_with_a_plan_awaiting_review_opens_no_gate_until_plan_review(self):
        k = self.planned()
        self.pl.define(k, LEAD, size="risky")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"]), ("RESEARCHING", None))
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "risky")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.assertEqual(self.pl.work(k)["gate"], "plan")

    def test_start_is_refused_while_the_gate_is_open_and_goes_after_jay_confirms(self):
        k = self.raised("READY_TO_IMPLEMENT")
        self.refused(409, self.pl.start, k, f"{k}-x", tf.WT + k, LEAD)
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertEqual(self.kinds_of(k, "pipeline.started"), 0)
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        self.assertEqual(self.pl.start(k, f"{k}-x", tf.WT + k, LEAD)[0]["status"], "IN_PROGRESS")

    def test_handoff_is_refused_while_the_gate_is_open_and_the_status_is_kept_after_confirm(self):
        k = self.raised("IN_PROGRESS")
        self.refused(409, self.pl.handoff, k, {"done": "x"}, "agent:implementer")
        self.assertEqual(self.kinds_of(k, "pipeline.handoff"), 0)
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "IN_PROGRESS")
        self.pl.handoff(k, {"done": "x"}, "agent:implementer")
        self.assertEqual(self.status(k), "IN_PROGRESS")

    def test_confirm_plan_keeps_in_review(self):
        k = self.raised("IN_REVIEW")
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "IN_REVIEW")

    def test_confirm_plan_keeps_a_later_status_and_only_clears_the_gate(self):
        # CC-179 review finding: a merge outside Merge ready leaves the ticket VERIFYING with the plan gate open;
        # Approve plan must not send it back to READY_TO_IMPLEMENT.
        for status in ("VERIFYING", "DONE"):
            with self.subTest(status=status):
                k = self.raised("IN_REVIEW")
                self.ts.update(k, {"status": status}, "system:automation", trigger="merged outside Merge ready")
                self.assertEqual(self.pl.work(k)["gate"], "plan")
                self.pl.confirm(k, "plan", "jay")
                self.assertEqual(self.status(k), status)
                self.assertIsNone(self.pl.work(k)["gate"])

    def test_jay_with_unlock_raises_the_same_way(self):
        k = self.at_status("READY_TO_IMPLEMENT")
        self.pl.define(k, "jay", size="risky", developer=True)
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.assertEqual(self.pl.work(k)["planReview"]["verdict"], "APPROVE")

    def test_no_op_raise_opens_nothing(self):
        k = self.ticket()
        self.pl.intake(k, "risky", ["Five comps show"], LEAD, priority="MEDIUM")
        self.pl.role(k, "planner", "agent:planner", session="inv-1")
        self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-1")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.pl.confirm(k, "plan", "jay")
        before = self.kinds_of(k, "pipeline.gate_opened")
        self.pl.define(k, LEAD, size="risky")
        self.assertIsNone(self.pl.work(k)["gate"])
        self.assertEqual(self.kinds_of(k, "pipeline.gate_opened"), before)

    def test_lead_cannot_lower_or_edit_scope_past_investigation_or_touch_a_merged_ticket(self):
        k = self.raised("IN_PROGRESS")
        self.pl.confirm(k, "plan", "jay")
        self.refused(403, self.pl.define, k, LEAD, size="standard")
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "risky")
        self.refused(409, self.pl.define, k, LEAD, criteria=["Only this"])
        k2 = self.at_status("IN_REVIEW")
        self.ts.update(k2, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        self.refused(409, self.pl.define, k2, LEAD, size="risky")

    def test_a_small_ticket_raised_to_risky_is_refused_and_pointed_to_replan(self):
        k = self.sized("small")
        self.pl.start(k, f"{k}-x", tf.WT + k, LEAD)
        msg = self.refused(409, self.pl.define, k, LEAD, size="risky")
        self.assertIn("replan", msg)
        self.assertIsNone(self.pl.work(k)["gate"])
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "small")

    def test_a_raise_on_a_blocked_ticket_is_refused(self):
        k = self.at_status("IN_PROGRESS")
        self.pl.block(k, "stuck", LEAD)
        self.refused(409, self.pl.define, k, LEAD, size="risky")
        self.refused(409, self.pl.define, k, "jay", size="risky", developer=True)
        self.assertEqual(self.pl.work(k)["gate"], "failure")

    # The tech review's requirement: a block must not clear a risky plan gate (one gate slot).
    def assert_gate_survives(self, k, status):
        self.assertEqual(self.status(k), "BLOCKED")
        self.assertEqual(self.pl.work(k)["gate"], "failure")
        self.pl.confirm(k, "failure", "jay")
        w = self.pl.work(k)
        self.assertEqual(w["gate"], "plan")
        self.assertEqual(self.status(k), status)
        self.refused(409, self.pl.handoff, k, {"done": "x"}, "agent:implementer")
        self.pl.confirm(k, "plan", "jay")
        self.assertIsNone(self.pl.work(k)["gate"])
        self.assertEqual(self.status(k), status)

    def test_the_plan_gate_survives_a_block(self):
        k = self.raised("IN_PROGRESS")
        self.pl.block(k, "stuck", LEAD)
        self.assert_gate_survives(k, "IN_PROGRESS")

    def test_the_plan_gate_survives_a_block_at_ready_to_implement_and_start_stays_refused(self):
        k = self.raised("READY_TO_IMPLEMENT")
        self.pl.block(k, "stuck", LEAD)
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.refused(409, self.pl.start, k, f"{k}-x", tf.WT + k, LEAD)
        self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")

    def test_the_plan_gate_survives_a_second_code_review_send_back(self):
        k = self.raised("IN_REVIEW")
        for i, head in enumerate((tf.HEAD, tf.HEAD2)):
            self.pl.review(k, "REQUEST_CHANGES", head, "agent:reviewer", [{"summary": "fix", "category": "code"}],
                           session=f"cr-{i}", pr=self.pr(head))
            self.assertEqual(self.pl.work(k)["gate"], "plan" if i == 0 else "failure")
            if i == 0:
                self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        self.assert_gate_survives(k, "IN_REVIEW")

    def test_the_plan_gate_survives_a_second_failed_user_check(self):
        k = self.raised("IN_REVIEW")
        self.pl.user_check(k, "fail", tf.HEAD, "agent:user-reviewer", "overlaps", ["c1=fail"], pr=self.pr(),
                           open_prs=[self.pr()], session="ur-1")
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        self.pl.user_check(k, "fail", tf.HEAD2, "agent:user-reviewer", "still", pr=self.pr(tf.HEAD2), session="ur-1")
        self.assert_gate_survives(k, "IN_PROGRESS")

    def assert_rework_keeps_gate(self, k):
        # CC-179: rework clears a block; it must not clear the plan gate the block replaced.
        self.assertEqual(self.status(k), "BLOCKED")
        self.pl.rework(k, "fix it", LEAD)
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("IN_PROGRESS", "plan"))
        self.refused(409, self.pl.handoff, k, {"done": "x"}, "agent:implementer")
        t = self.ts.get(k)
        w = self.pl.work_row(self.ts._id_of(k))
        pr = self.pr()
        review = {"verdict": "APPROVE", "head": tf.HEAD, "pr": pr["ref"], "cycles": 0}
        self.assertEqual(self.pl._ready(dict(t, status="IN_REVIEW"), dict(w, review=review), pr), ({}, {}, []))
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "IN_PROGRESS")
        self.pl.handoff(k, {"done": "x"}, "agent:implementer")

    def test_the_plan_gate_survives_a_block_then_rework(self):
        k = self.raised("IN_REVIEW")
        self.pl.block(k, "stuck", LEAD)
        self.assert_rework_keeps_gate(k)

    def test_the_plan_gate_survives_a_second_send_back_then_rework(self):
        k = self.raised("IN_REVIEW")
        for i, head in enumerate((tf.HEAD, tf.HEAD2)):
            self.pl.review(k, "REQUEST_CHANGES", head, "agent:reviewer", [{"summary": "fix", "category": "code"}],
                           session=f"cr-{i}", pr=self.pr(head))
            if i == 0:
                self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        self.assert_rework_keeps_gate(k)

    def test_a_block_with_no_plan_gate_still_clears_to_no_gate(self):
        k = self.at_status("IN_PROGRESS")
        self.pl.block(k, "stuck", LEAD)
        self.pl.confirm(k, "failure", "jay")
        self.assertIsNone(self.pl.work(k)["gate"])

    def test_a_plan_gate_reopened_in_researching_reopens_after_a_block_and_goes_on_after_jay(self):
        # CC-191 c2: the RESEARCHING case had no test. A risky plan awaiting Jay is blocked; clearing the block
        # gives the gate back in RESEARCHING (not READY_TO_IMPLEMENT), and only his approval moves it on.
        k = self.planned()
        self.pl.define(k, LEAD, size="risky")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("RESEARCHING", "plan"))
        self.pl.block(k, "stuck", LEAD)
        self.assertEqual(self.status(k), "BLOCKED")
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("RESEARCHING", "plan"))
        self.pl.confirm(k, "plan", "jay")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"], w["planState"]), ("READY_TO_IMPLEMENT", None, "accepted"))

    def test_a_raise_with_no_technical_review_on_record_says_so(self):
        # CC-191 c4: a legacy ticket (unsized plan accepted, no review) raised to risky must not claim a review.
        k = self.ticket()
        with legacy_plan():
            self.pl.role(k, "planner", "agent:planner", session="inv-1")
            self.pl.plan(k, tf.PLAN, "agent:planner", session="inv-1")
        self.assertIsNone(self.pl.work(k)["planReview"])
        self.pl.define(k, LEAD, size="risky")
        w = self.pl.work(k)
        self.assertEqual(w["gate"], "plan")
        self.assertIn("no technical review on record", w["gateReason"])
        self.assertIn("Jay approves the plan", w["gateReason"])

    def test_a_raise_after_a_technical_review_keeps_the_review_wording(self):
        k = self.raised("READY_TO_IMPLEMENT")
        self.assertEqual(self.pl.work(k)["gateReason"],
                         "size raised to risky after technical review: Jay approves the plan")

    def test_confirm_plan_at_in_progress_resumes_build_and_names_the_stage(self):
        # CC-191 c5: the history says where the ticket is, not "advanced to build" from a review stage.
        k = self.at_status("IN_PROGRESS")
        self.pl.role(k, "implementer", LEAD, session="dev-1")
        self.pl.define(k, LEAD, size="risky")
        self.pl.confirm(k, "plan", "jay")
        w = self.pl.work(k)
        last = [h for h in w["handoffs"] if h["by"] == "jay"][-1]
        self.assertEqual((last["stage"], last["to"], last["kind"]), ("build", "developer", "resumed"))
        self.assertEqual(w["flow"]["stage"], "build")
        # kind "resumed" restarts the stage clock (as confirm(failure) does), so the implementer seat taken before
        # Jay's approval is no longer "since the ticket entered the stage": nobody holds it until a seat re-registers.
        self.assertIsNone(w["flow"]["holder"])

    def test_confirm_plan_at_in_review_names_the_user_check_stage_not_build(self):
        k = self.raised("IN_REVIEW")
        stage = self.pl.work(k)["flow"]["stage"]
        self.pl.confirm(k, "plan", "jay")
        w = self.pl.work(k)
        last = [h for h in w["handoffs"] if h["by"] == "jay"][-1]
        self.assertEqual((last["stage"], last["kind"]), (stage, "resumed"))
        self.assertEqual(last["to"], flow.SEAT_OF[stage])
        self.assertIn("Jay approved the plan", last["note"])
        self.assertEqual(w["flow"]["stage"], stage)

    def test_confirm_plan_in_researching_still_advances_to_the_developer(self):
        k = self.planned()
        self.pl.define(k, LEAD, size="risky")
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-1")
        self.pl.confirm(k, "plan", "jay")
        last = [h for h in self.pl.work(k)["handoffs"] if h["by"] == "jay"][-1]
        self.assertEqual((last["kind"], last["to"]), ("advanced", "developer"))


class NudgeText(unittest.TestCase):
    """CC-191 c3: the line typed into the ticket's Claude says what the button did, by status."""

    def nudge(self, op, body, work):
        from ccd.daemon import Daemon
        return Daemon._nudge_text(None, "CC-9", op, body, work)

    def test_an_approved_plan_at_ready_to_implement_says_start(self):
        t = self.nudge("confirm", {"gate": "plan"}, {"status": "READY_TO_IMPLEMENT"})
        self.assertIn("Start implementation", t)

    def test_a_raised_plan_approved_in_progress_or_review_never_says_start(self):
        for status in ("IN_PROGRESS", "IN_REVIEW", "READY_TO_MERGE", "VERIFYING"):
            with self.subTest(status):
                t = self.nudge("confirm", {"gate": "plan"}, {"status": status})
                self.assertNotIn("Start implementation", t)
                self.assertIn("stays", t)
        self.assertIn("handoff is open again", self.nudge("confirm", {"gate": "plan"}, {"status": "IN_PROGRESS"}))
        self.assertIn("user check and code review", self.nudge("confirm", {"gate": "plan"}, {"status": "IN_REVIEW"}))
        self.assertIn("it stays VERIFYING", self.nudge("confirm", {"gate": "plan"}, {"status": "VERIFYING"}))

    def test_a_cleared_block_that_gives_the_plan_gate_back_names_the_open_approval(self):
        t = self.nudge("confirm", {"gate": "failure"}, {"gate": "plan", "stage": "build"})
        self.assertIn("plan approval", t)
        self.assertIn("handoff", t)
        self.assertNotIn("Continue from", t)

    def test_a_plain_cleared_block_keeps_the_continue_text(self):
        t = self.nudge("confirm", {"gate": "failure"}, {"gate": None, "stage": "build"})
        self.assertEqual(t, "Jay cleared the blocker on CC-9. Continue from build.")


if __name__ == "__main__":
    unittest.main()
