"""CC-179 PR 1: the lead raises a size up to Ready to Merge (never lowers it), and a raise to risky after the technical
review opens Jay's plan gate. The gate holds start, handoff and Ready to Merge until he answers; a block, a second
code-review send-back or a second failed user check must never clear it (confirm(failure) reopens it)."""
import json
import unittest
from unittest import mock

from ccd import flow
from ccd.tasks import TaskError
from tests import test_flow as tf
from tests.helpers import handoff_as, legacy_plan, seat_session, verify_as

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
        # CC-118: the ticket is risky now, so Ready to Merge also waits for a security pass at this head.
        self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.pl.role(k, "security-engineer", "agent:security-engineer", session="sec-1")
        self.pl.evidence(k, "note", "security-signoff", "pass: ok", "agent:security-engineer", session="sec-1",
                         head=tf.HEAD, result="pass")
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
        self.refused(409, self.pl.handoff, k, {"done": "x"}, "agent:implementer",
                         session=seat_session(self.pl, k, "agent:implementer"))     # CC-234: seated, so the gate speaks
        self.assertEqual(self.kinds_of(k, "pipeline.handoff"), 0)
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "IN_PROGRESS")
        handoff_as(self.pl, k, {"done": "x"}, "agent:implementer")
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

    # CC-199: Jay's raise of an UNSIZED blocked ticket skipped the sized-only refusal and recorded no gate, so
    # confirm(failure) let a risky ticket build with no plan approval. The gate is now kept inside `blocked`.
    def unsized_blocked(self, status="IN_PROGRESS", label=None):
        k = self.ticket(**({"labels": [label]} if label else {}))
        self.ts.update(k, {"status": status}, "system:automation", trigger="legacy row")
        self.pl.block(k, "stuck", LEAD)
        return k

    def jay_raise(self, k, size="risky"):
        return self.pl.define(k, "jay", size=size, developer=True)

    def test_unsized_blocked_raise_records_the_plan_gate_and_opens_it_when_the_block_clears(self):
        k = self.unsized_blocked()
        before = self.kinds_of(k, "pipeline.gate_opened")
        blocked_before = self.pl.work(k)["blocked"]
        self.jay_raise(k)
        w = self.pl.work(k)
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "risky")
        self.assertEqual((self.status(k), w["gate"]), ("BLOCKED", "failure"))
        self.assertTrue(w["blocked"]["planGate"])
        self.assertEqual({a: b for a, b in w["blocked"].items() if a != "planGate"}, blocked_before)
        self.assertIn("owner:plan", w["confirmed"])
        self.assertEqual(self.kinds_of(k, "pipeline.gate_opened"), before)
        self.assert_gate_survives(k, "IN_PROGRESS")

    def test_unsized_blocked_raise_by_status_the_block_came_from(self):
        with self.subTest("READY_TO_IMPLEMENT"):
            k = self.unsized_blocked("READY_TO_IMPLEMENT")
            self.jay_raise(k)
            self.pl.confirm(k, "failure", "jay")
            self.assertEqual(self.pl.work(k)["gate"], "plan")
            self.refused(409, self.pl.start, k, f"{k}-x", tf.WT + k, LEAD)
            self.assertEqual(self.status(k), "READY_TO_IMPLEMENT")
        with self.subTest("rework"):
            k = self.at_status("IN_REVIEW")          # a legacy ticket: an accepted plan, but no stored size
            self.pl._flow_set(self.ts._id_of(k), 0, size=None)
            self.pl.block(k, "stuck", LEAD)
            self.jay_raise(k)
            self.assertTrue(self.pl.work(k)["blocked"]["planGate"])
            self.pl.rework(k, "fix it", LEAD)
            self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("IN_PROGRESS", "plan"))
            self.refused(409, self.pl.handoff, k, {"done": "x"}, "agent:implementer",
                         session=seat_session(self.pl, k, "agent:implementer"))     # CC-234: seated, so the gate speaks
        # CC-199 tech review: a block from READY_TO_MERGE resumes in IN_REVIEW (stage MERGE), and an older block
        # with no fromStatus must still get its plan gate through the RESUME_STATUS fallback on the stage.
        with self.subTest("READY_TO_MERGE"):
            k = self.unsized_blocked("READY_TO_MERGE")
            self.jay_raise(k)
            self.assertTrue(self.pl.work(k)["blocked"]["planGate"])
            self.assert_gate_survives(k, "IN_REVIEW")
        with self.subTest("no fromStatus (review block, stage REVIEW)"):
            k = self.unsized_blocked("IN_REVIEW")
            tid = self.ts._id_of(k)
            rec = json.loads(self.ts.db.execute("SELECT blocked FROM ticket_work WHERE ticket_id=?", (tid,)).fetchone()[0])
            self.assertEqual(rec["stage"], "REVIEW")
            del rec["fromStatus"]
            self.ts.db.execute("UPDATE ticket_work SET blocked=? WHERE ticket_id=?", (json.dumps(rec), tid))
            self.jay_raise(k)
            self.assertTrue(self.pl.work(k)["blocked"]["planGate"])
            self.assert_gate_survives(k, "IN_REVIEW")

    def test_unsized_blocked_raise_boundaries_stay_as_before(self):
        for status in ("RESEARCHING", "VERIFYING"):
            with self.subTest(status):
                k = self.unsized_blocked(status)
                self.jay_raise(k)
                self.assertFalse(self.pl.work(k)["blocked"].get("planGate"))
                self.assertEqual(self.pl._flow(self.ts._id_of(k))["size"], "risky")
        with self.subTest("lead"):
            k = self.unsized_blocked()
            self.refused(409, self.pl.define, k, LEAD, size="risky")
            self.assertFalse(self.pl.work(k)["blocked"].get("planGate"))
        with self.subTest("jay without unlock"):
            k = self.unsized_blocked()
            self.refused(403, self.pl.define, k, "jay", size="risky")
            self.assertFalse(self.pl.work(k)["blocked"].get("planGate"))
        with self.subTest("sized"):
            k = self.at_status("IN_PROGRESS")
            self.pl.block(k, "stuck", LEAD)
            self.refused(409, self.pl.define, k, "jay", size="risky", developer=True)
            self.assertFalse(self.pl.work(k)["blocked"].get("planGate"))
        with self.subTest("policy risky"):
            k = self.unsized_blocked(label="security")
            self.jay_raise(k)
            self.assertFalse(self.pl.work(k)["blocked"].get("planGate"))
        with self.subTest("raise to standard"):
            k = self.unsized_blocked()
            self.jay_raise(k, "standard")
            self.assertFalse(self.pl.work(k)["blocked"].get("planGate"))
        with self.subTest("planGate already held"):
            k = self.unsized_blocked()
            self.jay_raise(k)
            reason = self.pl.work(k)["blocked"]["planGate"]
            self.pl.define(k, "jay", size="risky", developer=True)
            self.assertEqual(self.pl.work(k)["blocked"]["planGate"], reason)

    def test_a_hand_moved_blocked_ticket_owes_no_gate_so_the_raise_is_refused(self):
        k = self.ticket()
        self.ts.update(k, {"status": "BLOCKED"}, "jay")
        self.refused(409, self.pl.define, k, "jay", size="risky", developer=True)
        self.assertIsNone(self.pl._flow(self.ts._id_of(k))["size"])
        self.assertIsNone(self.pl.work(k)["gate"])

    # The tech review's requirement: a block must not clear a risky plan gate (one gate slot).
    def assert_gate_survives(self, k, status):
        self.assertEqual(self.status(k), "BLOCKED")
        self.assertEqual(self.pl.work(k)["gate"], "failure")
        self.pl.confirm(k, "failure", "jay")
        w = self.pl.work(k)
        self.assertEqual(w["gate"], "plan")
        self.assertEqual(self.status(k), status)
        self.refused(409, self.pl.handoff, k, {"done": "x"}, "agent:implementer",
                         session=seat_session(self.pl, k, "agent:implementer"))     # CC-234: seated, so the gate speaks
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
        self.refused(409, self.pl.handoff, k, {"done": "x"}, "agent:implementer",
                         session=seat_session(self.pl, k, "agent:implementer"))     # CC-234: seated, so the gate speaks
        t = self.ts.get(k)
        w = self.pl.work_row(self.ts._id_of(k))
        pr = self.pr()
        review = {"verdict": "APPROVE", "head": tf.HEAD, "pr": pr["ref"], "cycles": 0}
        self.assertEqual(self.pl._ready(dict(t, status="IN_REVIEW"), dict(w, review=review), pr), ({}, {}, []))
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual(self.status(k), "IN_PROGRESS")
        handoff_as(self.pl, k, {"done": "x"}, "agent:implementer")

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
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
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


class VerifyAndDeployKeepThePlanGate(tf.Base):
    """CC-187: a risky plan gate raised after review (CC-179) survives the verify, deploy and auto-deploy outcomes, and a
    merge while it is open names it. Same ticket shape as SizeRaiseGate: raise at IN_REVIEW, then the daemon moves it."""

    def verifying(self):
        k = self.approved()
        self.in_review(k)
        self.pl.define(k, LEAD, size="risky")
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="merged outside Merge ready")
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        return k

    def flags(self, k):
        return [json.loads(d or "{}") for (d,) in self.pl.db.execute(
            "SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.unreviewed_merge' ORDER BY id",
            (self.ts._id_of(k),))]

    def count(self, k, kind):
        return self.pl.db.execute("SELECT COUNT(*) FROM ticket_events WHERE ticket_id=? AND kind=?",
                                  (self.ts._id_of(k), kind)).fetchone()[0]

    def assert_failure_restores(self, k):
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"]), ("BLOCKED", "failure"))
        self.assertTrue(w["blocked"].get("planGate"))
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("VERIFYING", "plan"))

    def test_1_a_failed_verify_keeps_the_plan_gate_and_confirm_failure_restores_it(self):
        k = self.verifying()
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        verify_as(self.pl, k, "fail", "broke", "agent:verifier")
        self.assert_failure_restores(k)

    def test_2_a_failed_live_deploy_keeps_the_plan_gate(self):
        k = self.verifying()
        # deploy_request refuses while a plan gate is open, so seed an approved request the way a later gate would leave it.
        self.pl._tx(k, "system:automation", lambda tid, t, w, at: ({}, {"deploy": {
            "env": "live", "what": "x", "verification": "y", "requestedAt": at, "requestedBy": "agent:verifier",
            "approvedAt": at, "approvedBy": "jay", "result": None}}, []))
        self.pl.deployed(k, "live", "fail", "health check red", "agent:verifier")
        self.assert_failure_restores(k)

    def test_4_rework_from_that_verify_block_reopens_the_plan_gate(self):
        k = self.verifying()
        verify_as(self.pl, k, "fail", "broke", "agent:verifier")
        self.pl.rework(k, "fix it", LEAD)
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("IN_PROGRESS", "plan"))

    def test_5_a_key_linked_merge_with_the_plan_gate_open_keeps_it_and_names_it_once(self):
        k = self.verifying()
        self.pl.merged(k, self.pr()["ref"], "f" * 40, head=tf.HEAD)
        self.assertEqual(self.pl.work(k)["gate"], "plan")
        (e,) = self.flags(k)
        self.assertTrue(e["planGate"])
        text = [x["trigger"] for x in self.ts.get(k)["timeline"] if x["kind"] == "pipeline.unreviewed_merge"]
        self.assertIn("plan gate", text[0])
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="reopened")
        self.pl._tx(k, "system:automation", lambda tid, t, w, at: ({"status": "VERIFYING"}, {"merge": None}, []))
        self.pl.merged(k, self.pr()["ref"], "f" * 40, head=tf.HEAD)
        self.assertEqual(len(self.flags(k)), 1)

    def test_6_a_pinned_merge_approved_at_the_head_with_the_plan_gate_open_names_the_gate(self):
        k = self.approved()
        self.in_review(k)
        self.pl.define(k, LEAD, size="risky")
        self.passed(k)
        self.pl.review(k, "APPROVE", tf.HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        ref = self.pr()["ref"]
        with mock.patch.object(self.pl, "_pin_of", return_value=ref), \
                mock.patch.object(self.pl, "pins", return_value={ref.lower(): k}):
            self.pl.pin_merged(k, ref, tf.HEAD, "f" * 40)
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("VERIFYING", "plan"))
        (e,) = self.flags(k)
        self.assertTrue(e["planGate"])
        self.assertIn("plan gate", [x["trigger"] for x in self.ts.get(k)["timeline"] if x["kind"] == "pipeline.unreviewed_merge"][0])

    def test_6b_a_pinned_merge_with_no_approval_names_the_gate_once(self):
        k = self.approved()
        self.in_review(k)
        self.pl.define(k, LEAD, size="risky")
        ref = self.pr()["ref"]
        for _ in range(2):
            with mock.patch.object(self.pl, "_pin_of", return_value=ref), \
                    mock.patch.object(self.pl, "pins", return_value={ref.lower(): k}):
                self.pl.pin_merged(k, ref, tf.HEAD, "f" * 40)
        (e,) = self.flags(k)
        self.assertTrue(e["planGate"])
        self.assertIn("plan gate", [x["trigger"] for x in self.ts.get(k)["timeline"] if x["kind"] == "pipeline.unreviewed_merge"][0])
        self.assertEqual(self.status(k), "IN_REVIEW")

    def test_7_a_verify_pass_with_the_plan_gate_open_waits_then_confirm_plan_opens_the_deploy_gate(self):
        k = self.verifying()
        opened = self.count(k, "pipeline.gate_opened")
        verify_as(self.pl, k, "pass", "all good", "agent:verifier")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("VERIFYING", "plan"))
        self.assertEqual(self.count(k, "pipeline.gate_opened"), opened)
        self.pl.confirm(k, "plan", "jay")
        w = self.pl.work(k)
        self.assertEqual((self.status(k), w["gate"]), ("VERIFYING", "deploy"))

    def test_7b_confirm_plan_before_any_verification_opens_nothing(self):
        k = self.verifying()
        self.pl.confirm(k, "plan", "jay")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("VERIFYING", None))

    def test_8_a_deployed_pass_keeps_the_plan_gate(self):
        k = self.verifying()
        verify_as(self.pl, k, "pass", "all good", "agent:verifier")
        self.pl._tx(k, "system:automation", lambda tid, t, w, at: ({}, {"deploy": {
            "env": "live", "what": "x", "verification": "y", "requestedAt": at, "requestedBy": "agent:verifier",
            "approvedAt": at, "approvedBy": "jay", "result": None}}, []))
        self.pl.deployed(k, "live", "pass", "live and healthy", "agent:verifier")
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("VERIFYING", "plan"))

    def test_9_close_keeps_the_plan_gate_and_deploy_request_stays_refused(self):
        k = self.verifying()
        verify_as(self.pl, k, "pass", "all good", "agent:verifier")
        self.pl.close(k, "note", LEAD)
        self.assertEqual((self.status(k), self.pl.work(k)["gate"]), ("VERIFYING", "plan"))
        self.refused(409, self.pl.deploy_request, k, "live", "x", "y", "agent:verifier")


if __name__ == "__main__":
    unittest.main()
