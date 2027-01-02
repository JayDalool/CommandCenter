"""CC-116 (CC-104's first slice): one function decides whether a user check counts (flow.user_check_owed); a pass marks
every criterion in that call; a real change of criteria, requirements or size drops the check, the code approval and
Jay's merge OK; a ticket that went through Verifying with no recorded merge of the reviewed PR loses its approval when
it returns to an earlier stage (probes H1 to H9). Pipeline level, on made-up tickets; the daemon-level cases (Merge
ready, Slack, hand moves over HTTP) are in test_control_room.py."""
import ast
import json
import pathlib
import unittest
from unittest import mock

from ccd import flow, pipeline, registry, security
from tests.helpers import handoff_as, legacy_plan, legacy_start, make_proof, pr as gh_pr, seat_session, seated, seen_marks, verify_as, wait_sync
from tests.test_api import AUTH, JSON, ApiBase
from tests.test_flow import HEAD, HEAD2, Base

PR_OTHER = "JayDalool/SamVisionAI#2"


def fcrit(head=HEAD, state="pass", n=2):
    return [{"id": f"c{i}", "text": f"criterion {i}", "state": state, "by": "x", "at": 1.0, "head": head}
            for i in range(1, n + 1)]


def fdoc(uc, crit=None, reqs=()):
    return {"userCheck": uc, "criteria": fcrit() if crit is None else crit, "requirements": list(reqs)}


PROOF = [{"ref": "out.txt", "kind": "file", "view": None, "bytes": 24, "sha256": "a" * 64}]
UI_PROOF = [{"ref": "d.png", "kind": "screenshot", "view": "desktop", "bytes": 90, "sha256": "b" * 64, "width": 1280,
             "height": 4},
            {"ref": "p.png", "kind": "screenshot", "view": "phone", "bytes": 80, "sha256": "c" * 64, "width": 375,
             "height": 4}]


def good_check(f, head=HEAD, pr="o/r#1"):
    """A pass as CC-104 writes it: scope, one distinct observation per criterion, and stored proof."""
    return {"result": "pass", "head": head, "pr": pr, "scope": flow.scope_digest(f), "proof": PROOF, "ui": False,
            "observations": {c["id"]: f"saw {c['id']} work" for c in f["criteria"]}}


class Owed(unittest.TestCase):
    """c1: the table of the one function."""

    def test_the_table(self):
        base = fdoc(None)
        good = good_check(base)
        rt = flow.STAGES
        for label, f, kw, want in (
            ("no row", {}, {}, "none"), ("empty", fdoc({}), {}, "none"), ("a list", fdoc([]), {}, "none"),
            ("a string", fdoc("x"), {}, "none"), ("fail", fdoc({"result": "fail", "head": HEAD}), {}, "none"),
            ("another head", fdoc(good), {"head": HEAD2}, "head"),
            ("short head", fdoc(good), {"head": HEAD[:7]}, "head"),
            ("empty head never matches", fdoc(good), {"head": ""}, "head"),
            ("wrong pin", fdoc(good), {"head": HEAD, "pin": "o/r#9"}, "pin"),
            ("scope null", fdoc(dict(good, scope=None)), {}, "scope"),
            ("scope number", fdoc(dict(good, scope=7)), {}, "scope"),
            ("scope other", fdoc(dict(good, scope="0" * 64)), {}, "scope"),
            ("scoped pass, a criterion open", fdoc(good, fcrit()[:1] + fcrit(state="open")[1:]), {}, "criteria"),
            ("scoped pass, marked at another head", fdoc(good, fcrit(HEAD2)), {}, "criteria"),
            ("good", fdoc(good), {"head": HEAD, "pin": "O/R#1"}, None),
            ("a pass written before CC-116 keeps its scope compatibility, but has no proof (CC-104 c8)",
             fdoc({"result": "pass", "head": HEAD, "pr": "o/r#1"}, fcrit()[:1], ["new"]), {"head": HEAD}, "proof"),
            ("scoped pass, no proof", fdoc(dict(good, proof=None)), {}, "proof"),
            ("scoped pass, empty proof", fdoc(dict(good, proof=[])), {}, "proof"),
            ("proof item without a hash", fdoc(dict(good, proof=[{"ref": "x", "bytes": 3, "view": None}])), {}, "proof"),
            ("the same bytes twice", fdoc(dict(good, proof=PROOF + PROOF)), {}, "proof"),
            ("a UI pass with one view", fdoc(dict(good, ui=True, proof=UI_PROOF[:1])), {}, "proof"),
            ("a UI pass with both views", fdoc(dict(good, ui=True, proof=UI_PROOF)), {}, None),
            ("a label now asks for views the pass lacks", fdoc(good), {"ui": True}, "proof"),
            ("no observations", fdoc({k: v for k, v in good.items() if k != "observations"}), {}, "observations"),
            ("one criterion without an observation",
             fdoc(dict(good, observations={"c1": "saw c1 work"})), {}, "observations"),
            ("two criteria with one sentence (case and punctuation folded)",
             fdoc(dict(good, observations={"c1": "Saw it work!", "c2": "saw  it work"})), {}, "observations"),
        ):
            with self.subTest(label):
                f = dict(f)
                if label == "good" or label.startswith("scoped"):
                    pass
                self.assertEqual(flow.user_check_owed(f, rt, **kw), want)

    def test_a_route_without_a_check_counts_and_the_order_is_head_pin_scope(self):
        f = fdoc({"result": "pass", "head": HEAD, "pr": "o/r#1", "scope": "bad"})
        self.assertIsNone(flow.user_check_owed({}, flow.LEGACY_ROUTE))
        self.assertEqual(flow.user_check_owed(f, flow.STAGES, head=HEAD2, pin="o/r#9"), "head")
        self.assertEqual(flow.user_check_owed(f, flow.STAGES, head=HEAD, pin="o/r#9"), "pin")
        self.assertEqual(flow.user_check_owed(f, flow.STAGES, head=HEAD, pin="o/r#1"), "scope")

    def test_a_scoped_pass_with_no_criteria_is_owed(self):
        f = fdoc(None, [])
        f["userCheck"] = good_check(f)
        self.assertEqual(flow.user_check_owed(f), "criteria")

    def test_marks_order_and_who_edited_never_change_the_digest(self):
        a = {"criteria": fcrit(), "requirements": ["x", "y"]}
        b = {"criteria": list(reversed([dict(c, state="open", by=None) for c in fcrit()])), "requirements": ["y", "x"]}
        self.assertEqual(flow.scope_digest(a), flow.scope_digest(b))
        self.assertNotEqual(flow.scope_digest(a), flow.scope_digest(dict(a, requirements=["x"])))
        c = [dict(fcrit()[0], text="changed")] + fcrit()[1:]
        self.assertNotEqual(flow.scope_digest(a), flow.scope_digest(dict(a, criteria=c)))

    def test_only_the_one_function_reads_a_checks_result(self):
        """c1: no function but the one reads a stored check's result (`uc.get("result")` and its kin) in server/ccd:
        a test, not a promise. user_check writes the result; it reads the caller's argument."""
        root = pathlib.Path(pipeline.__file__).parent
        found = set()
        for path in sorted(root.glob("*.py")):
            for fn in ast.walk(ast.parse(path.read_text())):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for n in ast.walk(fn):
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" \
                            and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value == "result":
                        who = ast.unparse(n.func.value)
                        if who.startswith("uc") or "userCheck" in who:
                            found.add((path.name, fn.name))
        self.assertEqual(found, {("flow.py", "user_check_owed")})


class Gate(Base):
    def ready(self, confirm=True):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        w = self.pl.work(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        if confirm and w["gate"] == "merge":
            self.pl.confirm(k, "merge", "jay")
        return k

    def poll(self, k, head=HEAD):
        return self.pl.sync_pr(k, self.pr(head))

    def hand(self, k, status, actor="jay"):
        return self.ts.update(k, {"status": status}, actor)

    def state(self, k):
        w = self.pl.work(k)
        return {"status": self.status(k), "verdict": w["review"]["verdict"], "head": w["review"]["head"],
                "confirmed": w["confirmed"], "gate": w["gate"], "check": w["userCheck"]}

    def kinds(self, k, kind):
        return [e for e in self.ts.get(k)["timeline"] if e.get("kind") == kind]

    def merge_ok(self, k):
        return any(g.startswith("merge:") for g in self.pl.work(k)["confirmed"])

    def assert_dropped(self, k, status="IN_REVIEW", check=True):
        s = self.state(k)
        self.assertEqual(s["status"], status)
        self.assertIsNone(s["verdict"])
        self.assertFalse(self.merge_ok(k), s["confirmed"])
        self.assertNotEqual(s["gate"], "merge")
        self.assertEqual(s["head"], HEAD)                    # the head stays, so a new head and the poll work
        if check:
            self.assertIsNotNone(s["check"])                 # D2 keeps the user check
        return s

    def stage(self, k):
        return self.pl.work(k)["flow"]["stage"]

    def row_at(self, k, status):
        """What old code left: a row in `status` with its approval, and a Verifying move after its last review."""
        tid = self.ts._id_of(k)
        self.ts._audit(tid, "jay", "status", field="status", frm="READY_TO_MERGE", to="VERIFYING", trigger=None)
        self.ts.db.execute("UPDATE tickets SET status=? WHERE id=?", (status, tid))


class SpentApproval(Gate):
    """c4: probes H1 to H9, each with the status-changed gate on, then the way on."""

    def test_h1_verifying_by_hand_then_back_to_review_and_a_poll(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.hand(k, "IN_REVIEW")
        self.assert_dropped(k)
        for _ in range(3):
            self.poll(k)
        self.assert_dropped(k)
        self.assertEqual(self.stage(k), "codeReview")

    def test_h2_verifying_by_hand_then_straight_back_to_ready_to_merge(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        t, _ = self.hand(k, "READY_TO_MERGE")
        self.assertEqual(t["status"], "IN_REVIEW")           # returned in the same transaction
        self.assert_dropped(k)
        self.poll(k)
        self.assert_dropped(k)

    def test_h3_verifying_blocked_and_back_to_review(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.pl.block(k, "stuck", "agent:coordinator")
        self.hand(k, "IN_REVIEW")
        self.assert_dropped(k)
        self.poll(k)
        self.assert_dropped(k)

    def test_h4_blocked_then_verifying_by_hand_then_the_blocker_cleared(self):
        k = self.ready()
        self.pl.block(k, "stuck", "agent:coordinator")
        self.hand(k, "VERIFYING")
        self.assertTrue(self.merge_ok(k))                     # nothing yet: it is in Verifying
        t, _, _ = self.pl.confirm(k, "failure", "jay")
        self.assertEqual(t["status"], "IN_REVIEW")            # RESUME_STATUS["MERGE"]
        self.assert_dropped(k)
        self.poll(k)
        self.assert_dropped(k)

    def test_h5_done_and_reopened(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.hand(k, "DONE")
        self.hand(k, "IN_REVIEW")
        self.assert_dropped(k)

    def test_h6_back_to_build_inbox_or_blocked_by_hand(self):
        for to in ("IN_PROGRESS", "INBOX", "RESEARCHING", "READY_TO_IMPLEMENT"):
            with self.subTest(to):
                k = self.ready()
                self.hand(k, "VERIFYING")
                self.hand(k, to)
                s = self.state(k)
                self.assertEqual(s["status"], to)
                self.assertIsNone(s["verdict"])
                self.assertFalse(self.merge_ok(k))
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.hand(k, "BLOCKED")
        self.hand(k, "IN_REVIEW")                              # BLOCKED by hand, then back
        self.assert_dropped(k)

    def test_h7_a_merge_gate_confirmed_while_verifying(self):
        k = self.ready(confirm=False)
        self.assertEqual(self.pl.work(k)["gate"], "merge")
        self.hand(k, "VERIFYING")
        self.pl.confirm(k, "merge", "jay")                     # the gate is still open; Jay presses
        self.assertTrue(self.merge_ok(k))
        self.hand(k, "IN_REVIEW")
        self.assert_dropped(k)
        self.poll(k)
        self.assert_dropped(k)

    def test_h8_jays_own_move_to_verifying_and_the_way_back_end_to_end(self):
        """The one honest way back: Jay's drag to Verifying and back drops the approval and his merge OK; a fresh
        APPROVE at the same head promotes ONCE and opens a NEW merge gate (the old OK is not reused); Jay's new OK
        records merge:<head> again; the user check was never asked for again."""
        k = self.ready()
        old_ok = self.merge_ok(k)
        self.assertTrue(old_ok)
        checks = self.pl.work(k)["userCheck"]
        self.hand(k, "VERIFYING")
        t, _ = self.hand(k, "READY_TO_MERGE")
        self.assertEqual(t["status"], "IN_REVIEW")
        self.assert_dropped(k)
        self.poll(k)                                           # an old approval cannot promote it
        self.assert_dropped(k)
        self.assertEqual(self.stage(k), "codeReview")          # the check still counts: straight to code review
        t, _, _ = self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.assertEqual(t["status"], "READY_TO_MERGE")
        w = self.pl.work(k)
        self.assertEqual(w["gate"], "merge")                   # a new gate: Jay's old OK was dropped
        self.assertFalse(self.merge_ok(k))
        self.poll(k)
        self.assertEqual(self.state(k)["status"], "READY_TO_MERGE")
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(self.merge_ok(k))
        self.assertEqual(self.pl.work(k)["userCheck"], checks)
        self.assertEqual(len(self.kinds(k, "pipeline.ready_to_merge")), 2)

    def test_h9_another_prs_merge_recorded_does_not_exempt(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.pl.merged(k, PR_OTHER, "f" * 40)
        self.assertEqual(self.pl.work(k)["merge"]["pr"], PR_OTHER)
        self.hand(k, "IN_REVIEW")
        self.assert_dropped(k)

    def test_the_reviewed_prs_merge_recorded_exempts_even_in_other_case(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.pl.merged(k, self.pr()["ref"].lower(), "f" * 40)
        before = self.state(k)
        self.hand(k, "IN_REVIEW")
        after = self.state(k)
        self.assertEqual(after, dict(before, status="IN_REVIEW"))

    def test_a_review_with_no_pr_does_not_exempt(self):
        k = self.ready()
        self.ts.db.execute("UPDATE ticket_work SET review_pr=NULL WHERE ticket_id=?", (self.ts._id_of(k),))
        self.hand(k, "VERIFYING")
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        self.hand(k, "IN_REVIEW")
        self.assert_dropped(k)

    def test_a_poll_merge_then_verify_fail_and_resume_is_untouched(self):
        k = self.ready()
        self.hand(k, "VERIFYING")                              # the poll's own move
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        verify_as(self.pl, k, "fail", "health failed", "agent:verifier")
        self.assertEqual(self.status(k), "BLOCKED")
        before = self.state(k)
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual(self.status(k), "VERIFYING")
        self.assertEqual(self.state(k)["verdict"], "APPROVE")
        self.assertEqual(before["verdict"], "APPROVE")

    def test_the_way_on_a_fresh_approve_promotes_once_and_a_new_gate(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.hand(k, "IN_REVIEW")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["gate"], "merge")
        self.assertIsNotNone(self.pl.work(k)["userCheck"])
        for _ in range(3):
            self.poll(k)
        self.assertEqual(len(self.kinds(k, "pipeline.ready_to_merge")), 2)

    def test_a_legacy_in_review_row_loses_jays_spent_ok_on_a_fresh_same_head_approve(self):
        """CC-116 finding 1: an old build returned this row from Verifying and kept the approval and Jay's OK. Polls
        leave it alone (condition 1); the explicit fresh APPROVE consumes the spent OK, so the ticket promotes with
        a NEW merge gate instead of on the old authorization."""
        k = self.ready()
        self.row_at(k, "IN_REVIEW")
        self.assertTrue(self.merge_ok(k))
        for _ in range(3):
            self.poll(k)
        self.assertTrue(self.merge_ok(k))                      # a poll leaves the row alone
        t, _, _ = self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=self.pr())
        self.assertEqual(t["status"], "READY_TO_MERGE")
        self.assertFalse(self.merge_ok(k))                     # the old OK did not authorize this merge
        self.assertEqual(self.pl.work(k)["gate"], "merge")     # a new gate waits for Jay
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(self.merge_ok(k))

    def test_a_moved_back_recorded_merge_keeps_its_approval(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        self.hand(k, "READY_TO_MERGE")                         # moved back by hand after the merge: kept
        self.assertEqual(self.state(k)["verdict"], "APPROVE")
        self.assertTrue(self.merge_ok(k))

    def test_verifying_blocked_verifying_and_unreviewed_tickets_and_unrelated_moves_are_untouched(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.pl.block(k, "x", "agent:coordinator")
        self.hand(k, "VERIFYING")
        self.assertEqual(self.state(k)["verdict"], "APPROVE")   # it never went to an earlier stage
        k2 = self.approved()
        self.in_review(k2)
        self.hand(k2, "VERIFYING")
        self.hand(k2, "IN_REVIEW")                              # no review recorded: nothing to drop
        self.assertEqual(self.kinds(k2, "pipeline.not_ready"), [])
        k3 = self.ready()
        self.hand(k3, "IN_REVIEW")                              # never touched Verifying
        self.assertEqual(self.state(k3)["verdict"], "APPROVE")
        self.assertTrue(self.merge_ok(k3))


class StatusChangedGate(Gate):
    """Condition 1: the spent-approval drop runs only when THIS transaction changed the status. Rows old code left
    behind are not demoted by a poll, a restart, a handoff or any step (answer 291)."""

    def test_an_old_ready_to_merge_row_is_not_demoted_by_anything_that_leaves_its_status(self):
        k = self.ready()
        self.row_at(k, "READY_TO_MERGE")
        seat_session(self.pl, k, "agent:implementer")     # CC-234: the developer's role step is not one of the counted steps
        before = self.state(k)
        n = len(self.ts.get(k)["timeline"])
        for _ in range(5):
            self.poll(k)
        handoff_as(self.pl, k, {"done": "x"}, "agent:implementer")
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        self.pl.evidence(k, "screenshot", "a.png", "n", "agent:user-reviewer")
        self.assertEqual(self.state(k), before)
        self.assertEqual(self.kinds(k, "pipeline.not_ready"), [])
        self.assertEqual(len(self.ts.get(k)["timeline"]), n + 3)   # only the three steps above

    def test_an_old_in_review_row_is_not_promoted_and_writes_nothing_per_poll(self):
        k = self.ready()
        self.row_at(k, "IN_REVIEW")
        before = self.state(k)
        n = len(self.ts.get(k)["timeline"])
        for _ in range(3):
            self.poll(k)
        self.assertEqual(self.state(k), before)
        self.assertEqual(len(self.ts.get(k)["timeline"]), n)

    def test_an_old_row_that_a_step_moves_is_settled_then(self):
        k = self.ready()
        self.row_at(k, "READY_TO_MERGE")
        self.poll(k, HEAD2)                                    # a new head: the poll's own demotion
        self.assertEqual(self.status(k), "IN_REVIEW")

    def test_sync_pr_with_no_head_never_clears_a_pass_and_another_pr_is_ignored(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        for head in ("", None):
            self.pl.sync_pr(k, dict(self.pr(), head=head))
        self.assertIsNotNone(self.pl.work(k)["userCheck"])
        self.pl.sync_pr(k, dict(self.pr(HEAD2), ref="JayDalool/SamVisionAI#9"))
        self.assertIsNotNone(self.pl.work(k)["userCheck"])
        self.pl.sync_pr(k, self.pr(HEAD2))
        self.assertIsNone(self.pl.work(k)["userCheck"])


class SeatBar(Gate):
    """CC-234 c2: a code review reads the user reviewer's session as barred, from the user-check record and its events."""

    def test_the_session_that_ran_the_user_check_cannot_review_the_same_work(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)                                           # session ur-1, on the record and on its event
        self.assertEqual(self.pl.work(k)["userCheck"]["session"], "ur-1")
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            self.refused(409, self.pl.review, k, verdict, HEAD, "agent:reviewer", session="ur-1", pr=self.pr())
        # The record is cleared by a new head (the spent check), but the event keeps the session barred.
        self.pl._flow_set(self.ts._id_of(k), 0, user_check=None)
        self.refused(409, self.pl.review, k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="ur-1", pr=self.pr())
        self.assertEqual(self.pl.work(k)["review"]["cycles"], 0)
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())   # a fresh one may
        self.assertEqual(self.pl.work(k)["review"]["cycles"], 1)


class Settled(Gate):
    """Condition 6 and the history: the settle's own status row is ccd's, with a trigger."""

    def test_the_settle_status_row_is_automation_with_a_trigger_and_history_has_one_hand_row(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.hand(k, "READY_TO_MERGE")
        rows = [e for e in self.ts.get(k)["timeline"] if e.get("field") == "status"]
        last = rows[-1]
        self.assertEqual((last["from"], last["to"], last["actor"]), ("READY_TO_MERGE", "IN_REVIEW", "system:automation"))
        self.assertTrue(last["trigger"])                         # without one `_auto` reads it as Jay's own move
        self.assertEqual(rows[-2]["actor"], "jay")
        hs = self.pl.work(k)["handoffs"]
        at = rows[-2]["at"]
        self.assertEqual([(h["by"], h["note"]) for h in hs if h["at"] == at], [("jay", flow.NOTES["moved"])])
        self.assertFalse([h for h in hs if h["note"] == flow.NOTES["not_ready"]])
        self.assertEqual(hs[-1]["at"], at)


class MarkEveryCriterion(Gate):
    """c2: a pass marks every criterion in THIS call. Refused: nothing written, no round."""

    def at_check(self):
        k = self.approved()
        self.in_review(k)
        return k

    def call(self, k, marks, result="pass", head=HEAD):
        return self.pl.user_check(k, result, head, "agent:user-reviewer", "tried it", marks, pr=self.pr(head),
                                  session="ur-9")

    def refused_and_unchanged(self, k, status, marks, text=None):
        before = (self.pl.work(k)["userCheck"], self.pl.work(k)["criteria"], self.pl.work(k)["flow"]["rounds"],
                  len(self.ts.get(k)["timeline"]))
        msg = self.refused(status, self.call, k, marks)
        after = (self.pl.work(k)["userCheck"], self.pl.work(k)["criteria"], self.pl.work(k)["flow"]["rounds"],
                 len(self.ts.get(k)["timeline"]))
        self.assertEqual(before, after)
        if text:
            self.assertIn(text, msg)

    def test_cc223_a_head_with_a_trailing_newline_is_refused_and_spends_no_round(self):
        k = self.at_check()
        before = (self.pl.work(k)["userCheck"], self.pl.work(k)["flow"]["rounds"], len(self.ts.get(k)["timeline"]))
        self.assertIn("head", self.refused(400, self.call, k, self.marks(k), head=HEAD + "\n"))
        self.assertEqual(before, (self.pl.work(k)["userCheck"], self.pl.work(k)["flow"]["rounds"],
                                  len(self.ts.get(k)["timeline"])))

    def test_m1_a_second_pass_with_no_marks_after_a_full_one(self):
        k = self.at_check()
        self.passed(k)
        self.refused_and_unchanged(k, 409, None, "c1")

    def test_m2_a_pass_with_no_marks_after_a_requirements_edit(self):
        k = self.at_check()
        self.passed(k)
        self.pl.define(k, "jay", requirements=["a new requirement"], developer=True)
        self.assertIsNone(self.pl.work(k)["userCheck"])          # dropped by the edit
        self.refused_and_unchanged(k, 409, None, "c1")           # and the old marks do not carry it over

    def test_one_of_two_marked_or_one_marked_fail_or_the_same_id_twice(self):
        k = self.at_check()
        self.refused_and_unchanged(k, 409, {"c1": "pass"}, "c2")
        self.refused_and_unchanged(k, 409, {"c1": "pass", "c2": "fail"}, "c2")
        before = self.pl.work(k)["criteria"]
        msg = self.refused(400, self.call, k, ["c1=fail", "c1=pass", "c2=pass"])
        self.assertIn("twice", msg)
        self.assertEqual(self.pl.work(k)["criteria"], before)

    def test_the_unknown_id_400_comes_before_the_missing_mark_409(self):
        k = self.at_check()
        self.refused(400, self.call, k, {"c9": "pass"})

    def test_m6_a_ticket_with_no_criteria_cannot_pass_and_the_message_names_the_replan(self):
        k = self.at_check()
        self.pl._flow_set(self.ts._id_of(k), 1.0, criteria=[])
        msg = self.refused(409, self.call, k, {})
        self.assertIn("replan", msg)

    def test_all_marked_is_accepted_and_the_scope_is_stored(self):
        k = self.at_check()
        self.passed(k)
        w = self.pl.work(k)
        self.assertEqual(w["userCheck"]["scope"], flow.scope_digest(w))
        self.assertEqual({c["state"] for c in w["criteria"]}, {"pass"})
        self.assertEqual(w["flow"]["stage"], "codeReview")

    def test_a_failed_check_is_unchanged_partial_marks_a_round_and_back_to_build(self):
        k = self.at_check()
        t, _, _ = self.call(k, {"c1": "fail"}, result="fail")
        self.assertEqual(t["status"], "IN_PROGRESS")
        self.assertEqual(self.pl._flow(self.ts._id_of(k))["rounds"]["userCheck"], 1)
        self.assertNotIn("scope", self.pl.work(k)["userCheck"])


class ScopeEdits(Gate):
    """c3: a real change of criteria, requirements or size drops the check, the approval and Jay's merge OK."""

    EDITS = {
        "criterion edited": dict(criteria=["Five comps show", "Sold dates are USED"]),
        "criterion added": dict(criteria=["Five comps show", "Sold dates are used", "A third"]),
        "criterion removed": dict(criteria=["Five comps show"]),
        "removed and a new one added": dict(criteria=["Five comps show", "Something else"]),
        "requirements changed": dict(requirements=["a new requirement"]),
        "size raised": dict(size="risky"),
    }

    def edit(self, k, **kw):
        return self.pl.define(k, "jay", developer=True, **kw)

    def test_each_real_edit_from_in_review_and_ready_to_merge_drops_all_three(self):
        for label, kw in self.EDITS.items():
            for where in ("in review", "ready, gate open", "ready, merge OK given"):
                with self.subTest(label, where=where):
                    k = self.ready(confirm=where == "ready, merge OK given")
                    if where == "in review":
                        self.hand(k, "IN_REVIEW")
                    self.edit(k, **kw)
                    s = self.state(k)
                    self.assertEqual(s["status"], "IN_REVIEW")
                    self.assertIsNone(s["check"])
                    self.assertIsNone(s["verdict"])
                    self.assertFalse(self.merge_ok(k))
                    self.assertNotEqual(s["gate"], "merge")
                    self.assertEqual(self.stage(k), "userCheck")
                    ev = self.kinds(k, "pipeline.not_ready")
                    self.assertEqual(len(ev), 1)
                    self.assertTrue(ev[0]["data"]["scope"])
                    self.assertEqual(ev[0]["data"]["from"], "IN_REVIEW" if where == "in review" else "READY_TO_MERGE")
                    self.poll(k)                                    # and the poll does not bring it back
                    self.assertEqual(self.status(k), "IN_REVIEW")

    def test_a_scope_edit_in_verifying_or_blocked_from_verify_drops_check_approval_and_ok(self):
        """CC-104 plan 7: Jay's hand move to Verifying (or Blocked from it) with no recorded merge of the reviewed PR
        must not shelter the old pass: a real scope edit there drops all three, and a way back needs a fresh check."""
        for where in ("VERIFYING", "BLOCKED"):
            with self.subTest(where):
                k = self.ready()
                self.hand(k, "VERIFYING")
                if where == "BLOCKED":
                    self.hand(k, "BLOCKED")
                self.edit(k, requirements=["a new requirement"])
                self.hand(k, "IN_REVIEW")
                s = self.state(k)
                self.assertIsNone(s["check"])
                self.assertIsNone(s["verdict"])
                self.assertFalse(self.merge_ok(k))
                self.poll(k)
                self.assertEqual(self.status(k), "IN_REVIEW")
                self.assertEqual(self.stage(k), "userCheck")

    def test_an_unsized_ticket_that_gets_sized_drops_its_approval(self):
        k = self.ticket()
        with legacy_plan():     # CC-191: the old rule accepted an unsized plan; this ticket is the legacy case
            self.pl.plan(k, {"summary": "x"}, "agent:planner")
        with legacy_start():
            self.pl.start(k, f"{k}-x", "/srv/w/x", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl._flow_set(self.ts._id_of(k), 1.0, criteria=[{"id": "c1", "text": "x", "state": "open", "by": None,
                                                              "at": None, "head": None}])
        self.edit(k, size="standard")
        self.assertEqual(self.state(k)["status"], "IN_REVIEW")
        self.assertIsNone(self.state(k)["verdict"])

    def test_nothing_that_is_not_scope_drops_anything(self):
        k = self.ready()
        before = self.state(k)
        for label, kw in (("priority", dict(priority="HIGH")), ("due", dict(due="2030-01-01")),
                          ("both", dict(priority="LOW", due="2031-01-01")),
                          ("the same list", dict(criteria=["Five comps show", "Sold dates are used"])),
                          ("the same list reordered", dict(criteria=["Sold dates are used", "Five comps show"])),
                          ("the same list as ids", dict(criteria=[{"id": "c2", "text": "Sold dates are used"},
                                                                  {"id": "c1", "text": "Five comps show"}])),
                          ("the same size", dict(size="standard"))):
            with self.subTest(label):
                self.edit(k, **kw)
                self.assertEqual(self.state(k), before)
        self.pl.define(k, "jay", requirements=["x", "y"], developer=True)         # one real edit...
        self.hand(k, "IN_REVIEW")
        self.passed(k)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-3", pr=self.pr())
        before = self.state(k)
        self.edit(k, requirements=["y", "x"])                                      # ...then only a reorder
        self.assertEqual(self.state(k), before)
        self.assertEqual(self.kinds(k, "pipeline.not_ready")[1:], [])

    def test_a_refused_edit_drops_nothing(self):
        k = self.ready()
        before = self.state(k)
        self.refused(403, self.pl.define, k, "jay", criteria=["x"])                       # no Developer Unlock
        self.refused(409, self.pl.define, k, "agent:coordinator", criteria=["x"])         # past investigation
        self.refused(400, self.pl.define, k, "jay", criteria=[""], developer=True)
        self.assertEqual(self.state(k), before)

    def test_marks_evidence_role_ask_and_handoff_change_no_scope(self):
        k = self.ready()
        before = self.state(k)
        self.pl.evidence(k, "screenshot", "a.png", "n", "agent:user-reviewer")
        self.pl.role(k, "reviewer", "agent:reviewer", session="cr-1")
        handoff_as(self.pl, k, {"done": "x"}, "agent:implementer")
        self.assertEqual(self.state(k), before)
        self.assertEqual(self.kinds(k, "pipeline.not_ready"), [])

    def test_the_lead_on_a_ticket_jay_moved_back_early_and_a_new_intake_and_a_plan_review_size(self):
        for to in ("INBOX", "RESEARCHING"):
            with self.subTest(f"lead criteria from {to}"):
                k = self.ready()
                self.hand(k, to)
                self.pl.define(k, "agent:coordinator", criteria=["Entirely new thing"])
                s = self.state(k)
                self.assertEqual(s["status"], to)                           # the status is left alone
                self.assertIsNone(s["check"])
                self.assertIsNone(s["verdict"])
                self.assertFalse(self.merge_ok(k))
        with self.subTest("a new intake"):
            k = self.ready()
            self.hand(k, "INBOX")
            self.pl.intake(k, "standard", ["Other criteria"], "agent:coordinator", priority="HIGH")
            self.assertIsNone(self.state(k)["verdict"])
            self.assertFalse(self.merge_ok(k))
        with self.subTest("a plan review raising the size"):
            k = self.ready()
            self.hand(k, "RESEARCHING")
            self.pl.plan(k, {"summary": "x"}, "agent:planner")
            self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", session="tr-9", size="risky")
            s = self.state(k)
            self.assertIsNone(s["verdict"])
            self.assertFalse(self.merge_ok(k))
            self.assertIn("owner:plan", s["confirmed"])                      # the op's own write stayed

    def test_blocked_keeps_its_failure_gate_and_never_comes_back_ready(self):
        k = self.ready()
        self.pl.block(k, "stuck", "agent:coordinator")
        self.edit(k, requirements=["new"])
        s = self.state(k)
        self.assertEqual((s["status"], s["gate"]), ("BLOCKED", "failure"))
        self.assertIsNone(s["verdict"])
        self.assertFalse(self.merge_ok(k))
        self.pl.confirm(k, "failure", "jay")
        self.poll(k)
        self.assertNotEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.status(k), "IN_REVIEW")

    def test_verifying_with_the_reviewed_prs_merge_recorded_drops_nothing_otherwise_it_does(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        before = self.state(k)
        self.edit(k, requirements=["new"])
        self.assertEqual(self.state(k), before)
        k2 = self.ready()
        self.hand(k2, "VERIFYING")
        self.edit(k2, requirements=["new"])
        s = self.state(k2)
        self.assertEqual(s["status"], "VERIFYING")
        self.assertIsNone(s["verdict"])
        self.assertFalse(self.merge_ok(k2))
        k3 = self.ready()
        self.hand(k3, "VERIFYING")
        self.pl.merged(k3, PR_OTHER, "f" * 40)
        self.edit(k3, requirements=["new"])
        self.assertIsNone(self.state(k3)["verdict"])

    def test_edit_then_restore_brings_nothing_back_and_a_new_check_and_review_are_needed(self):
        k = self.ready()
        self.edit(k, requirements=["new"])
        self.edit(k, requirements=[])
        for _ in range(3):
            self.poll(k)
        s = self.state(k)
        self.assertEqual(s["status"], "IN_REVIEW")
        self.assertIsNone(s["verdict"])
        self.assertIsNone(s["check"])
        self.passed(k)
        self.poll(k)
        self.assertEqual(self.status(k), "IN_REVIEW")                      # still needs its code review
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-4", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["gate"], "merge")                  # Jay's old OK never counts

    def test_a_force_push_after_a_drop_needs_a_new_check_and_a_new_approve(self):
        for how in ("scope", "spent"):
            with self.subTest(how):
                k = self.ready()
                if how == "scope":
                    self.edit(k, requirements=["new"])
                else:
                    self.hand(k, "VERIFYING")
                    self.hand(k, "IN_REVIEW")
                self.poll(k, HEAD2)                                          # a force-push: the PR has a new head
                self.assertEqual(self.status(k), "IN_REVIEW")
                self.assertIsNone(self.pl.work(k)["userCheck"])
                self.passed(k, HEAD2)
                self.assertEqual(self.status(k), "IN_REVIEW")
                self.pl.review(k, "APPROVE", HEAD2, "agent:reviewer", session="cr-5", pr=self.pr(HEAD2))
                self.assertEqual(self.status(k), "READY_TO_MERGE")
                self.assertFalse(self.merge_ok(k))

    def test_replan_rework_changes_requested_and_a_failed_check_write_only_their_own_events(self):
        k = self.ready()
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-6", pr=self.pr())
        self.assertEqual(self.kinds(k, "pipeline.not_ready"), [])
        k = self.ready()
        self.pl.rework(k, "x", "agent:coordinator")
        self.assertEqual(self.kinds(k, "pipeline.not_ready"), [])
        k = self.ready()
        self.pl.replan(k, "x", "agent:coordinator")
        self.assertEqual(self.kinds(k, "pipeline.not_ready"), [])

    def test_a_database_without_the_flow_table_still_moves_and_hands_off(self):
        k = self.ticket()
        self.ts.db.execute("DROP TABLE ticket_flow")
        handoff_as(self.pl, k, {"done": "x"}, "agent:implementer")
        self.ts.update(k, {"status": "IN_REVIEW"}, "jay")
        self.assertEqual(self.status(k), "IN_REVIEW")


class Atomic(Gate):
    """Condition 5: the settle is part of the transaction, and `settled` is filled only after the COMMIT."""

    def test_a_failing_settle_rolls_back_the_edit_the_status_and_the_events(self):
        k = self.ready()
        before = (self.state(k), self.pl.work(k)["requirements"], len(self.ts.get(k)["timeline"]))
        with mock.patch.object(self.pl, "_drop", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.pl.define(k, "jay", requirements=["new"], developer=True)
        self.assertEqual((self.state(k), self.pl.work(k)["requirements"], len(self.ts.get(k)["timeline"])), before)

    def test_a_failing_hook_or_commit_in_update_leaves_the_move_undone_and_nothing_settled(self):
        k = self.ready()
        before = self.state(k)
        self.hand(k, "VERIFYING")
        with mock.patch.object(self.pl, "_settle", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.hand(k, "IN_REVIEW")
        self.assertEqual(self.status(k), "VERIFYING")
        self.assertEqual(self.pl.settled, [])
        real = self.ts.db
        calls = []

        class Db:
            def __getattr__(self, n):
                return getattr(real, n)

            def execute(self, sql, *a):
                if sql == "COMMIT":
                    calls.append(sql)
                    raise RuntimeError("commit failed")
                return real.execute(sql, *a)
        self.ts.db = Db()
        try:
            with self.assertRaises(RuntimeError):
                self.hand(k, "IN_REVIEW")
        finally:
            self.ts.db = real
        self.assertEqual((calls, self.pl.settled, self.status(k)), (["COMMIT"], [], "VERIFYING"))
        self.assertEqual(before["verdict"], "APPROVE")

    def test_two_tickets_settled_before_one_announce_each_keep_their_own_entry(self):
        a, b = self.ready(), self.ready()
        for k in (a, b):
            self.hand(k, "VERIFYING")
            self.hand(k, "IN_REVIEW")
        self.assertEqual([t["key"] for t, _c, _e in self.pl.settled], [a, b])
        for _t, ch, ev in self.pl.settled:
            self.assertEqual(ev[0][0], "pipeline.not_ready")


class UiLabelDeadEnd(Gate):
    """Condition 2: a Ready to Merge ticket that gets a `ui` label (a check on its route, none done) is refused, and the
    refusal names the ways out; each way out really reaches Ready to Merge again."""

    def small_ready(self):
        k = self.sized("small")
        self.pl.start(k, f"{k}-x", "/srv/w/x", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["gate"], "merge")
        self.ts.update(k, {"labels": ["ui"]}, "jay")
        return k

    def test_the_confirm_409_names_the_ways_out_and_writes_nothing(self):
        k = self.small_ready()
        before = self.state(k)
        n = len(self.ts.get(k)["timeline"])
        msg = self.refused(409, self.pl.confirm, k, "merge", "jay")
        for part in ("rework", "In Review", "label"):
            self.assertIn(part, msg)
        self.assertEqual((self.state(k), len(self.ts.get(k)["timeline"])), (before, n))
        self.poll(k)
        self.assertEqual(self.state(k), before)                         # not demoted; no gate opened either

    def test_zero_criteria_names_the_leads_replan(self):
        k = self.small_ready()
        self.pl._flow_set(self.ts._id_of(k), 1.0, criteria=[])
        self.assertIn("replan", self.refused(409, self.pl.confirm, k, "merge", "jay"))

    def test_way_out_one_the_label_comes_off(self):
        k = self.small_ready()
        self.ts.update(k, {"labels": []}, "jay")
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(self.merge_ok(k))

    def test_way_out_two_jay_moves_it_to_in_review_then_a_user_check_and_a_poll(self):
        k = self.small_ready()
        self.hand(k, "IN_REVIEW")
        self.assertEqual(self.stage(k), "userCheck")
        self.passed(k)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(self.merge_ok(k))

    def test_way_out_three_the_lead_reworks_and_a_new_commit_is_checked_and_reviewed(self):
        k = self.small_ready()
        self.pl.rework(k, "needs a check", "agent:coordinator", open_prs=[self.pr()])
        self.assertEqual(self.status(k), "IN_PROGRESS")
        self.assertTrue(self.pl.new_head(k, self.pr(HEAD2)))
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="new head")
        self.passed(k, HEAD2)
        self.pl.review(k, "APPROVE", HEAD2, "agent:reviewer", session="cr-7", pr=self.pr(HEAD2))
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(self.merge_ok(k))


class ReadyTicketWaitingForItsCheck(UiLabelDeadEnd):
    """CC-161: a Ready to Merge ticket whose user check is owed accepts the check there (c2); a small ticket whose PR
    changes a screen is held until one passes and a ticket with no screen is not (c1, c3, delivered by CC-112)."""

    def pr_files(self, *paths, head=HEAD):
        return dict(self.pr(head), files=[{"path": p, "changeType": "MODIFIED"} for p in paths])

    def small_in_review(self):
        k = self.sized("small")
        self.pl.start(k, f"{k}-x", "/srv/w/x", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        return k

    def test_cc161_a_small_screen_ticket_with_no_check_is_held_until_one_passes(self):
        k = self.small_in_review()
        screen = self.pr_files("web/app/src/Board.tsx")
        self.pl.sync_pr(k, screen)
        self.assertIn("user check", self.refused(409, self.pl.review, k, "APPROVE", HEAD, "agent:reviewer",
                                                 session="cr-1", pr=screen))
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertIsNone(self.pl.work(k)["userCheck"])
        self.pl.user_check(k, "pass", HEAD, "agent:user-reviewer", "tried both", self.marks(k), pr=screen,
                           session="ur-1", proof=self.proof(k, HEAD, True))
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=screen)
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_cc161_a_small_ticket_with_no_screen_is_not_held(self):
        k = self.small_in_review()
        docs = self.pr_files("docs/API.md", "server/tests/test_x.py")
        self.pl.sync_pr(k, docs)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=docs)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertIsNone(self.pl.work(k)["userCheck"])

    def test_cc161_a_ready_ticket_waiting_for_its_check_accepts_it(self):
        k = self.small_ready()
        self.assertIsNotNone(self.pl._owed(self.ts._id_of(k), self.ts.get(k), head=HEAD))
        self.passed(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertIsNone(self.pl._owed(self.ts._id_of(k), self.ts.get(k), head=HEAD))
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(self.merge_ok(k))

    def test_cc161_a_ready_row_promoted_before_the_file_rule_accepts_the_check(self):
        k = self.small_in_review()
        docs = self.pr_files("docs/API.md")
        self.pl.sync_pr(k, docs)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=docs)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        screen = self.pr_files("web/app/src/Board.tsx")
        self.pl.sync_pr(k, screen)       # the stored read now owes the check at the reviewed head
        self.pl.user_check(k, "pass", HEAD, "agent:user-reviewer", "tried both", self.marks(k), pr=screen,
                           session="ur-1", proof=self.proof(k, HEAD, True))
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["userCheck"]["result"], "pass")

    def test_cc161_a_failed_check_at_ready_to_merge_goes_back_to_build(self):
        k = self.small_ready()
        marks = {c["id"]: "fail" for c in self.pl.work(k)["criteria"]}
        self.pl.user_check(k, "fail", HEAD, "agent:user-reviewer", "broken", marks, pr=self.pr(), session="ur-1")
        self.assertEqual(self.status(k), "IN_PROGRESS")
        s = self.state(k)
        self.assertIsNone(s["verdict"])
        self.assertFalse(self.merge_ok(k))
        self.assertNotEqual(s["gate"], "merge")

    def test_cc161_a_ready_ticket_whose_check_counts_keeps_the_refusal(self):
        k = self.small_ready()
        self.passed(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertIn("needs IN_REVIEW", self.refused(409, self.passed, k))
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_cc161_a_ready_ticket_with_no_check_on_its_route_keeps_the_refusal(self):
        k = self.ready()
        self.ts.update(k, {"labels": []}, "jay")
        self.assertIn("needs IN_REVIEW", self.refused(409, self.passed, k))

    def test_cc161_a_pass_at_ready_to_merge_is_a_merge_event_not_an_advance_to_code_review(self):
        k = self.small_ready()
        self.passed(k)
        hs = self.pl.work(k)["handoffs"]
        self.assertNotEqual(hs[-1]["to"], "codeReviewer", hs[-1])
        self.assertEqual((hs[-1]["stage"], hs[-1]["note"]), ("merge", "User check passed"))
        self.assertEqual(self.stage(k), "merge")

    def test_cc161_a_pass_on_another_head_than_the_approved_one_never_opens_the_merge(self):
        k = self.small_ready()
        self.passed(k, HEAD2)                      # the PR moved on; the approval is for HEAD
        self.assertFalse(self.merge_ok(k))
        self.poll(k, HEAD2)
        s = self.state(k)
        self.assertNotEqual(s["gate"], "merge")
        self.assertFalse(self.merge_ok(k))
        self.assertNotEqual((s["status"], s["verdict"]), ("READY_TO_MERGE", "APPROVE"))
        self.refused(409, self.pl.confirm, k, "merge", "jay")

    def test_cc161_a_scope_edit_after_the_pass_at_ready_to_merge_drops_check_approval_and_ok(self):
        k = self.small_ready()
        self.passed(k)
        self.pl.define(k, "jay", developer=True, criteria=["Five comps show", "Sold dates are USED"])
        s = self.state(k)
        self.assertEqual(s["status"], "IN_REVIEW")
        self.assertIsNone(s["check"])
        self.assertIsNone(s["verdict"])
        self.assertFalse(self.merge_ok(k))

    def test_cc161_a_design_reviewer_records_the_owed_check_at_ready_to_merge(self):
        k = self.small_ready()
        self.pl.user_check(k, "pass", HEAD, "agent:design-reviewer", "tried both", self.marks(k), pr=self.pr(),
                           session="dr-1", proof=self.proof(k, HEAD, True))
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["userCheck"]["by"], "agent:design-reviewer")

    def test_cc161_the_proof_owed_text_no_longer_says_once_in_review(self):
        k = self.small_ready()
        t = self.ts.get(k)
        for code in ("proof", "observations"):
            msg = self.pl.owed_text(self.ts._id_of(k), t, code)
            self.assertNotIn("once the ticket is in In Review", msg)
            self.assertIn("proof", msg)

    def test_cc161_a_poll_never_promotes_an_approved_screen_ticket_without_a_check(self):
        k = self.small_in_review()
        docs = self.pr_files("docs/API.md")
        red = dict(docs, ciGreen=False)
        self.pl.sync_pr(k, red)
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=red)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.ts.update(k, {"labels": ["ui"]}, "jay")
        self.pl.sync_pr(k, docs)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertFalse(self.kinds(k, "pipeline.ready_to_merge"))

    def test_cc161_a_second_failed_check_at_ready_to_merge_is_blocked(self):
        k = self.small_ready()
        marks = {c["id"]: "fail" for c in self.pl.work(k)["criteria"]}
        self.pl.user_check(k, "fail", HEAD, "agent:user-reviewer", "broken", marks, pr=self.pr(), session="ur-1")
        self.assertEqual(self.status(k), "IN_PROGRESS")
        self.ts.update(k, {"status": "READY_TO_MERGE"}, "jay")
        self.pl.user_check(k, "fail", HEAD, "agent:user-reviewer", "still broken", marks, pr=self.pr(),
                           session="ur-1")
        self.assertEqual(self.status(k), "BLOCKED")

    def test_cc161_the_next_green_poll_after_the_pass_opens_the_merge_gate(self):
        k = self.small_ready()
        self.assertFalse(self.merge_ok(k))
        self.passed(k)
        self.poll(k)
        self.assertEqual(self.pl.work(k)["gate"], "merge")
        self.pl.confirm(k, "merge", "jay")
        self.assertTrue(self.merge_ok(k))


class LateMerge(Gate):
    """Condition 3 at the pipeline: a merge seen after a spent-approval drop is never stuck."""

    def dropped(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.hand(k, "IN_REVIEW")
        self.assert_dropped(k)
        return k

    def test_a_merge_seen_after_the_drop_is_recorded_with_one_unreviewed_note(self):
        k = self.dropped()
        self.hand(k, "VERIFYING")                                      # what the poll's _auto does for a merge
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        self.pl.merged(k, self.pr()["ref"], "f" * 40)                  # replayed: ignored
        self.assertEqual(len(self.kinds(k, "pipeline.unreviewed_merge")), 1)
        self.assertEqual(self.pl.work(k)["merge"]["pr"], self.pr()["ref"])
        t, _, _ = verify_as(self.pl, k, "pass", "health ok", "agent:verifier")
        self.assertEqual(t["status"], "VERIFYING")                     # standard: waits for the closing note
        self.pl.close(k, "closed", "agent:coordinator")
        self.assertEqual(self.status(k), "DONE")

    def test_a_pinned_ticket_main_moved_on_stays_in_review_until_jay_moves_it_to_verifying(self):
        k = self.dropped()
        self.ts.update(k, {"status": "IN_PROGRESS"}, "jay")
        with mock.patch.object(self.pl, "_pin_of", return_value=self.pr()["ref"]), \
                mock.patch.object(self.pl, "pins", return_value={self.pr()["ref"].lower(): k}):
            self.ts.update(k, {"status": "IN_REVIEW"}, "jay")
            self.pl.pin_merged(k, self.pr()["ref"], HEAD, "f" * 40)
            self.pl.pin_merged(k, self.pr()["ref"], HEAD, "f" * 40)
            self.assertEqual(self.status(k), "IN_REVIEW")                 # never VERIFYING on its own
            self.assertEqual(len(self.kinds(k, "pipeline.unreviewed_merge")), 1)
            self.hand(k, "VERIFYING")                                      # Jay's one move frees it
            self.pl.pin_merged(k, self.pr()["ref"], HEAD, "f" * 40)       # VERIFYING: never recorded here
            self.assertIsNone(self.pl.work(k)["merge"])
            verify_as(self.pl, k, "pass", "health ok", "agent:verifier")       # verify and close do not read it
            self.pl.close(k, "closed", "agent:coordinator")
            self.assertEqual(self.status(k), "DONE")

    def test_a_merge_seen_while_verifying_or_blocked_from_verifying_keeps_the_approval(self):
        k = self.ready()
        self.hand(k, "VERIFYING")
        self.pl.merged(k, self.pr()["ref"], "f" * 40)
        self.pl.block(k, "verify stuck", "agent:verifier")
        self.pl.confirm(k, "failure", "jay")
        self.assertEqual(self.status(k), "VERIFYING")
        s = self.state(k)
        self.assertEqual(s["verdict"], "APPROVE")
        self.assertEqual(self.kinds(k, "pipeline.not_ready"), [])


class HttpGate(ApiBase):
    """The same rule over HTTP and the daemon: hand moves, Merge ready, the send in the middle, Slack, the poll."""
    DEV = "d" * 43
    key = "SV-056"

    def equip(self, daemon):
        daemon.dev_gate = security.DeveloperGate(self.DEV)

    def dev(self):
        r = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON)
        return dict(JSON, **{"x-ccd-developer": r.json()["session"]})

    def poll(self):
        self.daemon._auto_seen.clear()
        self.client.portal.call(self.daemon.poll_github_once)
        self.settle()

    def step(self, op, body, actor="agent:coordinator", key=None):
        h = dict(JSON, **{"x-ccd-actor": actor})
        if actor == "jay":
            h.update(self.dev())
        body = seated(op, body, actor, lambda b: self.client.post(
            f"/api/tasks/{key or self.key}/work/role", content=json.dumps(b), headers=h))     # CC-234
        r = self.client.post(f"/api/tasks/{key or self.key}/work/{op}", content=json.dumps(body), headers=h)
        return r

    def work(self, key=None):
        return self.get(f"/api/tasks/{key or self.key}/work").json()

    def lane(self, number=56, no=56, label=None, check=False, confirm=False, pin=False):
        """A small ticket at Ready to Merge on its own PR, Jay's merge gate open (or his OK given)."""
        t, _ = self.tickets.create("samvision", "feature", number=no, status="INBOX", description="Comps are empty")
        k = t["key"]
        head = f"{no:02d}" * 20
        r = self.step("intake", {"size": "small", "criteria": ["It works", "It is tidy"], "priority": "MEDIUM"}, key=k)
        self.assertEqual(r.status_code, 200, r.text)
        if label:
            self.tickets.update(k, {"labels": [label]}, "jay")
        r = self.step("start", {"branch": f"{k}-feature", "worktree": f"/srv/w/{k}"}, key=k)
        self.assertEqual(r.status_code, 200, r.text)
        if pin:   # CC-071: the lead pinned the ticket to its PR, so only the pin (not the key) moves it
            r = self.step("link", {"pr": f"{registry.github_of('samvision')}#{number}"}, key=k)
            self.assertEqual(r.status_code, 200, r.text)
        prs = [x for x in self.gh.data["samvision"]["prs"] if x["number"] != number]
        self.gh.data["samvision"]["prs"] = prs + [dict(gh_pr(number, f"{k}: feature"), headRefName=f"{k}-feature",
                                                       headRefOid=head)]
        self.poll()
        self.assertEqual(self.tickets.get(k)["status"], "IN_REVIEW")
        if check:
            proof = make_proof(self.daemon.pipeline.evidence_root, "samvision", k, head, ui=label == "ui", seed=no)
            r = self.step("user-check", {"result": "pass", "head": head, "note": "tried it", "session": "ur-1",
                                         "criteria": seen_marks(["c1", "c2"], k), "proof": proof},
                          "agent:user-reviewer", key=k)
            self.assertEqual(r.status_code, 200, r.text)
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": f"review-{k}"}, "agent:reviewer", key=k)
        self.assertEqual(r.json()["status"], "READY_TO_MERGE", r.text)
        if confirm:
            r = self.step("confirm", {"gate": "merge"}, "jay", key=k)
            self.assertEqual(r.status_code, 200, r.text)
        return k, head

    def patch_status(self, key, status, headers=None):
        return self.client.patch(f"/api/tasks/{key}", content=json.dumps({"status": status}),
                                 headers=headers or self.dev())

    def test_a_hand_move_over_http_returns_the_ticket_settled_and_tells_everyone(self):
        k, head = self.lane()
        self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
        self.assertEqual(self.patch_status(k, "IN_REVIEW", JSON).status_code, 409)         # no unlock: as today
        with self.client.websocket_connect("/api/events", headers=AUTH) as ws:
            self.assertEqual(ws.receive_json()["type"], "hello")
            r = self.patch_status(k, "IN_REVIEW")
            self.assertEqual((r.status_code, r.json()["status"]), (200, "IN_REVIEW"), r.text)
            seen = []
            for _ in range(8):
                ev = ws.receive_json()["event"]
                seen.append((ev["kind"], (ev.get("data") or {}).get("kind")))
                if ("task.pipeline", "pipeline.not_ready") in seen:
                    break
        self.assertIn(("task.pipeline", "pipeline.not_ready"), seen)
        w = self.work(k)
        self.assertEqual((w["status"], w["review"]["verdict"], w["gate"]), ("IN_REVIEW", None, None))
        self.assertEqual(self.daemon.pipeline.settled, [])                                   # drained, not repeated
        tl = self.get(f"/api/tasks/{k}").json()["timeline"]
        self.assertTrue([e for e in tl if e["kind"] == "pipeline.not_ready" and e["actor"] == "system:automation"])
        for _ in range(2):
            self.poll()
        self.assertEqual(self.work(k)["status"], "IN_REVIEW")

    def test_a_hand_move_settled_back_announces_the_move_first_and_the_correction_last(self):
        """CC-116 finding 5: Verifying -> Ready to Merge by hand settles to In Review. Live activity must end with
        the true state, so the corrective event follows the original one."""
        k, head = self.lane()
        self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
        with self.client.websocket_connect("/api/events", headers=AUTH) as ws:
            self.assertEqual(ws.receive_json()["type"], "hello")
            r = self.patch_status(k, "READY_TO_MERGE")
            self.assertEqual((r.status_code, r.json()["status"]), (200, "IN_REVIEW"), r.text)
            moves, seen = [], []
            for _ in range(12):
                ev = ws.receive_json()["event"]
                d = ev.get("data") or {}
                seen.append((ev["kind"], d.get("kind")))
                if ev["kind"] == "task.updated" and d.get("kind") == "status":
                    moves.append(d["to"])
                if ("task.pipeline", "pipeline.not_ready") in seen and len(moves) >= 2:
                    break
        self.assertEqual(moves, ["READY_TO_MERGE", "IN_REVIEW"], seen)
        self.assertEqual(self.daemon.pipeline.settled, [])

    def test_cc104_a_refused_proof_over_http_writes_nothing_and_spends_no_round(self):
        """CC-104 c1/c3/c7 through the route: the files are opened by ccd, a bad submission is a 409 with nothing
        stored, and the pass that follows uses the head's own files."""
        t, _ = self.tickets.create("samvision", "feature", number=58, status="INBOX", description="Comps are empty")
        k, head = t["key"], "58" * 20
        self.assertEqual(self.step("intake", {"size": "small", "criteria": ["It works", "It is tidy"],
                                              "priority": "MEDIUM"}, key=k).status_code, 200)
        self.tickets.update(k, {"labels": ["ui"]}, "jay")
        self.assertEqual(self.step("start", {"branch": f"{k}-feature", "worktree": f"/srv/w/{k}"}, key=k).status_code, 200)
        self.gh.data["samvision"]["prs"] = [dict(gh_pr(58, f"{k}: feature"), headRefName=f"{k}-feature", headRefOid=head)]
        self.poll()
        body = {"result": "pass", "head": head, "note": "tried it", "session": "ur-1",
                "criteria": seen_marks(["c1", "c2"], k)}
        before = self.work(k)
        for proof, why in (([], "needs proof files"), ([{"view": None, "ref": "nope.txt"}], "no evidence folder"),
                           (["https://example.test/a.png"], "link")):
            r = self.step("user-check", dict(body, proof=proof), "agent:user-reviewer", key=k)
            self.assertIn(r.status_code, (400, 409), r.text)
            self.assertIn(why, r.json()["error"])
        pipeline = self.daemon.pipeline
        one = make_proof(pipeline.evidence_root, "samvision", k, head, ui=False, seed=58)      # ui label: one view short
        r = self.step("user-check", dict(body, proof=one), "agent:user-reviewer", key=k)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("desktop", r.json()["error"])
        after = self.work(k)
        for field in ("userCheck", "criteria", "flow"):
            self.assertEqual(after[field], before[field], field)
        self.assertEqual(after["flow"]["rounds"], before["flow"]["rounds"])
        both = make_proof(pipeline.evidence_root, "samvision", k, head, ui=True, seed=59)
        r = self.step("user-check", dict(body, proof=both), "agent:user-reviewer", key=k)
        self.assertEqual(r.status_code, 200, r.text)
        uc = self.work(k)["userCheck"]
        self.assertEqual(sorted(i["view"] for i in uc["proof"]), ["desktop", "phone"])
        self.assertEqual(sorted(uc["observations"]), ["c1", "c2"])

    def test_the_merge_text_follows_the_route_and_the_legacy_rule_the_code_applies(self):
        """CC-116 round 2: the coordinator instruction said every ticket needs a passed check with every criterion
        marked, but the code lets a route without a user check through and counts a pass stored before marks existed.
        Both tickets below are eligible by the code, so the text sent for them must not demand more."""
        a, ha = self.lane(56, 56)                                  # small: no user check on its route, none done
        b, hb = self.lane(57, 57, label="ui", check=True)          # ui: the check is on its route
        tid = self.daemon.pipeline.ts._id_of(b)
        ready, skipped = self.daemon.merge_batch("samvision")
        self.assertEqual(([r["key"] for r in ready], skipped), ([a, b], []))
        # CC-104 c8: the same ticket with a pass recorded before proof existed is held, with proof owed and the way out.
        kept = self.daemon.pipeline._flow(tid)["userCheck"]
        self.daemon.pipeline._flow_set(tid, 1.0, user_check={"result": "pass", "head": hb, "pr": None})  # legacy
        ready, skipped = self.daemon.merge_batch("samvision")
        self.assertEqual([r["key"] for r in ready], [a])
        self.assertEqual([s["key"] for s in skipped], [b])
        self.assertIn("proof owed", skipped[0]["reason"])
        self.daemon.pipeline._flow_set(tid, 1.0, user_check=kept)
        r = self.client.post("/api/jay/merge", content=json.dumps(
            {"project": "samvision", "items": [{"key": a, "head": ha}, {"key": b, "head": hb}]}), headers=self.dev())
        self.assertEqual(r.status_code, 200, r.text)
        text = [p for m, p in self.fake.calls if m == "agent.prompt"][-1]["text"]
        for phrase in ("flow.route", "no userCheck stage needs none", "recorded before proof", "proof owed",
                       # strict for a route that has the check, and the owed-again triggers stay:
                       "exactly the approved head", "every criterion marked pass", "label that puts a user check",
                       "stays valid", "absent scope key", "drops the approval", "Never rebase"):
            self.assertIn(phrase, text)
        self.assertNotIn("its user check passed at exactly", text)    # the old unconditional wording

    def test_a_failed_original_event_keeps_the_committed_settlements_and_runs_them_once(self):
        """CC-116 round 2: a hand move Verifying -> Ready to Merge settles back to In Review in the same commit. If
        publishing the move raises, the queue was already cleared and the corrections were lost."""
        k, head = self.lane()
        self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
        d, real_event, real_ledger = self.daemon, self.daemon._event, self.daemon._ledger_record
        published, ledger = [], []
        state = {"armed": True}

        def flaky(source, kind, text="", **kw):
            data = kw.get("data") or {}
            if state["armed"] and kind == "task.updated" and data.get("kind") == "status" \
                    and data.get("to") == "READY_TO_MERGE":
                state["armed"] = False
                raise RuntimeError("event store down")
            published.append((kind, data.get("kind"), data.get("to")))
            return real_event(source, kind, text, **kw)

        def led(ticket, events):
            ledger.append([e[0] for e in events])
            return real_ledger(ticket, events)
        d._event, d._ledger_record = flaky, led
        try:
            with self.assertRaises(RuntimeError):
                self.patch_status(k, "READY_TO_MERGE")                  # the error still reaches the caller
        finally:
            d._event, d._ledger_record = real_event, real_ledger
        self.assertEqual(self.tickets.get(k)["status"], "IN_REVIEW")    # committed and settled back
        self.assertEqual([p for p in published if p[1] == "status"], [("task.updated", "status", "IN_REVIEW")])
        self.assertEqual([p for p in published if p[0] == "task.pipeline"], [("task.pipeline", "pipeline.not_ready", None)])
        self.assertEqual(ledger, [["pipeline.not_ready"]])
        self.assertEqual(d.pipeline.settled, [])

    def test_one_failing_correction_does_not_lose_the_others(self):
        k, head = self.lane()
        self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
        d = self.daemon
        t = self.tickets.get(k)
        d.pipeline.settled[:] = [(t, [{"field": "status", "from": "READY_TO_MERGE", "to": "IN_REVIEW"}], []),
                                 (t, [], [("pipeline.not_ready", "second", {})])]
        real, seen = d._pipeline_result, []

        def boom(tk, ch, ev, actor=None):
            seen.append(ev)
            if len(seen) == 1:
                raise RuntimeError("first correction fails")
            return real(tk, ch, ev, actor)
        d._pipeline_result = boom
        try:
            with self.assertRaises(RuntimeError):
                d._announce(t, [])
        finally:
            d._pipeline_result = real
        self.assertEqual(len(seen), 2)
        self.assertEqual(d.pipeline.settled, [])

    def test_merge_ready_skips_an_owed_ticket_and_sends_nothing_while_another_still_goes(self):
        a, _ = self.lane(56, 56)
        b, hb = self.lane(57, 57)
        self.tickets.update(a, {"labels": ["ui"]}, "jay")                      # a check on its route, none done
        ready, skipped = self.daemon.merge_batch("samvision")
        self.assertEqual([r["key"] for r in ready], [b])
        self.assertEqual([x["key"] for x in skipped], [a])
        for part in ("user check", "rework", "In Review"):
            self.assertIn(part, skipped[0]["reason"])
        before = [p for m, p in self.fake.calls if m == "agent.prompt"]
        r = self.client.post("/api/jay/merge", content=json.dumps(
            {"project": "samvision", "items": [{"key": a, "head": "56" * 20}]}), headers=self.dev())
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual([p for m, p in self.fake.calls if m == "agent.prompt"], before)
        r = self.step("confirm", {"gate": "merge"}, "jay", key=a)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.work(a)["gate"], "merge")

    def test_cc112_a_ticket_owing_the_check_by_its_files_is_skipped_without_a_label_to_drop(self):
        a, ha = self.lane(56, 56)
        self.assertEqual([r["key"] for r in self.daemon.merge_batch("samvision")[0]], [a])
        app = {"files": [{"path": "web/app/src/App.tsx", "changeType": "MODIFIED"}], "filesComplete": True}
        ref = f"{registry.github_of('samvision')}#56"
        self.daemon.pipeline.sync_pr(a, dict(app, ref=ref, head=ha, ciGreen=True, draft=False))
        ready, skipped = self.daemon.merge_batch("samvision")
        self.assertEqual(([r["key"] for r in ready], [s["key"] for s in skipped]), ([], [a]))
        reason = skipped[0]["reason"]
        self.assertIn("a PR whose files are only docs, tests or server code outside the user-visible list needs no check", reason)
        self.assertNotIn("label", reason)

    def test_cc112_the_unpinned_poll_stores_the_read_the_gates_use(self):
        # A docs-only PR must show code review, an app PR a user check, from the key-led poll itself (no pin).
        for no, path, stage in ((58, "docs/API.md", "codeReview"), (59, "web/app/src/App.tsx", "userCheck")):
            with self.subTest(path=path):
                t, _ = self.tickets.create("samvision", "feature", number=no, status="INBOX", description="Comps")
                k = t["key"]
                self.step("intake", {"size": "small", "criteria": ["It works"], "priority": "MEDIUM"}, key=k)
                self.step("start", {"branch": f"{k}-feature", "worktree": f"/srv/w/{k}"}, key=k)
                node = dict(gh_pr(no, f"{k}: feature"), headRefName=f"{k}-feature", headRefOid=f"{no}" * 20,
                            files=[{"path": path, "changeType": "MODIFIED"}], filesComplete=True)
                self.gh.data["samvision"]["prs"] = self.gh.data["samvision"]["prs"] + [node]
                self.poll()
                self.assertEqual(self.work(k)["flow"]["stage"], stage)

    def test_a_scope_edit_during_the_send_is_an_error_for_gate_and_gateless_tickets_alike(self):
        a, ha = self.lane(56, 56)                              # merge gate open
        b, hb = self.lane(57, 57, confirm=True)                 # Jay's OK already given: no gate
        self.assertEqual((self.work(a)["gate"], self.work(b)["gate"]), ("merge", None))
        items = [{"key": a, "head": ha}, {"key": b, "head": hb}]
        real = self.daemon._to_coordinator

        async def send_then_edit(*args, **kw):
            name = await real(*args, **kw)
            for k in (a, b):
                self.daemon.pipeline.define(k, "jay", requirements=["changed while sending"], developer=True)
            return name
        self.daemon._to_coordinator = send_then_edit
        try:
            r = self.client.post("/api/jay/merge", content=json.dumps({"project": "samvision", "items": items}),
                                 headers=self.dev())
        finally:
            self.daemon._to_coordinator = real
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sorted(e["key"] for e in r.json()["errors"]), sorted([a, b]))
        for k in (a, b):
            w = self.work(k)
            self.assertEqual(w["status"], "IN_REVIEW")
            self.assertFalse([g for g in w["confirmed"] if g.startswith("merge:")])
        text = [p for m, p in self.fake.calls if m == "agent.prompt"][-1]["text"]
        self.assertIn("the ticket is still Ready to Merge", text)

    def test_a_ui_label_added_during_the_send_is_caught_and_the_instruction_says_to_recheck_eligibility(self):
        """CC-116 finding 2: the label leaves the ticket Ready to Merge, so only the eligibility recheck (the one
        function) sees the check owed; the sent instruction names it too."""
        a, ha = self.lane(56, 56)                              # merge gate open
        b, hb = self.lane(57, 57, confirm=True)                 # Jay's OK given: no gate
        real = self.daemon._to_coordinator

        async def send_then_label(*args, **kw):
            name = await real(*args, **kw)
            for k in (a, b):
                self.tickets.update(k, {"labels": ["ui"]}, "jay")
            return name
        self.daemon._to_coordinator = send_then_label
        try:
            r = self.client.post("/api/jay/merge", content=json.dumps(
                {"project": "samvision", "items": [{"key": a, "head": ha}, {"key": b, "head": hb}]}),
                headers=self.dev())
        finally:
            self.daemon._to_coordinator = real
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sorted(e["key"] for e in r.json()["errors"]), sorted([a, b]))
        self.assertIn("user check", r.json()["errors"][0]["error"])
        self.assertFalse([g for g in self.work(a)["confirmed"] if g.startswith("merge:")])   # never approved
        text = [p for m, p in self.fake.calls if m == "agent.prompt"][-1]["text"]
        self.assertIn("still eligible to merge", text)
        self.assertIn("label", text)

    def test_a_changed_review_head_during_the_send_is_an_error_for_a_gateless_ticket_too(self):
        b, hb = self.lane(57, 57, confirm=True)
        self.assertIsNone(self.work(b)["gate"])
        real = self.daemon._to_coordinator

        async def send_then_move(*args, **kw):
            name = await real(*args, **kw)
            self.daemon.pipeline.review_head = lambda key: "9" * 40
            return name
        self.daemon._to_coordinator = send_then_move
        try:
            r = self.client.post("/api/jay/merge", content=json.dumps(
                {"project": "samvision", "items": [{"key": b, "head": hb}]}), headers=self.dev())
        finally:
            self.daemon._to_coordinator = real
            del self.daemon.pipeline.review_head
        self.assertEqual([e["key"] for e in r.json()["errors"]], [b])
        self.assertIn("head or approval", r.json()["errors"][0]["error"])

    def test_a_slack_merge_reports_a_dropped_ticket_and_the_dm_never_says_merging(self):
        a, ha = self.lane(56, 56)
        real = self.daemon._to_coordinator

        async def send_then_edit(*args, **kw):
            name = await real(*args, **kw)
            self.daemon.pipeline.define(a, "jay", requirements=["changed while sending"], developer=True)
            return name
        self.daemon._to_coordinator = send_then_edit
        try:
            # Daemon.slack_merge's own body (it first needs Jay's Slack setting): the same act_merge call.
            m = self.client.portal.call(lambda: self.daemon.act_merge("samvision", [{"key": a, "head": ha}],
                                                                       actor="jay", via="slack"))
        finally:
            self.daemon._to_coordinator = real
        self.assertEqual([e["key"] for e in m["errors"]], [a])
        self.assertIn("no longer ready", m["errors"][0]["error"])

    def test_a_merge_seen_after_a_drop_through_the_real_poll_is_never_stuck(self):
        """Condition 3. Back to Ready to Merge (ccd settles it to In Review as itself): the next merge poll moves it to
        Verifying and records the merge, one unreviewed_merge. Back to In Review by Jay's own hand: ccd never undoes a
        status Jay set, so it waits for Jay's one move to Verifying, whose next poll records the merge."""
        for n, to in ((56, "READY_TO_MERGE"), (57, "IN_REVIEW")):
            with self.subTest(to):
                k, head = self.lane(n, n, confirm=True)
                self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
                self.assertEqual(self.patch_status(k, to).status_code, 200)
                self.assertEqual(self.work(k)["status"], "IN_REVIEW")
                self.assertIsNone(self.work(k)["review"]["verdict"])
                self.gh.fail = True
                self.poll()                                                    # the first poll after the drop failed
                self.gh.fail = False
                self.gh.data["samvision"]["prs"] = []
                self.gh.data["samvision"]["merged"] = [{"number": n, "title": f"{k}: feature", "url": "u",
                                                        "mergedAt": "2026-10-03T00:00:00Z",
                                                        # CC-076: a merge with an unknown base waits, so the fake says it.
                                                        "baseRefName": "main",
                                                        "mergeCommit": {"oid": "f" * 40}}]
                for _ in range(2):
                    self.poll()
                if to == "IN_REVIEW":
                    self.assertEqual(self.work(k)["status"], "IN_REVIEW")      # Jay's own move: never undone by ccd
                    self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
                    for _ in range(2):
                        self.poll()
                w = self.work(k)
                self.assertEqual((w["status"], w["merge"]["sha"]), ("VERIFYING", "f" * 40))
                tl = self.get(f"/api/tasks/{k}").json()["timeline"]
                self.assertEqual(len([e for e in tl if e["kind"] == "pipeline.unreviewed_merge"]), 1)
                r = self.step("verify", {"result": "pass", "evidence": "health ok"}, "agent:verifier", key=k)
                self.assertEqual(r.status_code, 200, r.text)
                # CC-116 (Codex): verifying a standard ticket closes it, and the daemon runs that close as a task
                # on its own thread with the same database connection. The next subtest's lane() calls
                # TaskStore.create/get directly, so without this wait the two used the connection at once (the
                # flaky class-8 / test-121 failures). Wait, bounded, until the scheduled close has finished.
                wait_sync(lambda: not self.daemon._closing, what="the scheduled close")


    def test_a_pinned_ticket_merge_seen_after_a_drop_through_the_real_poll(self):
        """CC-116 condition 3 for a PINNED ticket: after the spent-approval drop, a failed first poll, then a
        GitHub merge listed with its head and a squash sha. pin_merged never records into In Review, so: one
        alarm, never Verifying without a merge record, the row stays In Review (no approval, no OK)."""
        k, head = self.lane(58, 58, confirm=True, pin=True)
        ref = f"{registry.github_of('samvision')}#58"
        self.assertEqual(self.pipeline_pin(k), ref)
        self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
        self.assertEqual(self.patch_status(k, "READY_TO_MERGE").status_code, 200)
        self.assertEqual(self.work(k)["status"], "IN_REVIEW")
        self.gh.fail = True
        self.poll()                                                            # the first poll after the drop failed
        self.gh.fail = False
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 58, "title": "pinned work", "url": "u", "headRefOid": head,
                                                "mergedAt": "2026-10-03T00:00:00Z",
                                                "mergeCommit": {"oid": "f" * 40}}]
        for _ in range(3):
            self.poll()
        w = self.work(k)
        self.assertEqual((w["status"], w["merge"], w["review"]["verdict"]), ("IN_REVIEW", None, None))
        tl = self.get(f"/api/tasks/{k}").json()["timeline"]
        self.assertEqual(len([e for e in tl if e["kind"] == "pipeline.unreviewed_merge"]), 1)
        self.assertFalse([e for e in tl if e["kind"] == "pipeline.merged"])
        # Observed, and reported to the lead as a decision: Jay's one move to Verifying frees it, and verification
        # then works although pin_merged recorded no merge (it never records in Verifying). Not changed here.
        self.assertEqual(self.patch_status(k, "VERIFYING").status_code, 200)
        for _ in range(2):
            self.poll()
        self.assertIsNone(self.work(k)["merge"])
        r = self.step("verify", {"result": "pass", "evidence": "health ok"}, "agent:verifier", key=k)
        self.assertEqual(r.status_code, 200, r.text)

    def pipeline_pin(self, k):
        return self.daemon.pipeline.pin_of(k)


class SameAnswer(Gate):
    """c1: work(), the list, review, the poll's promotion, confirm and the merge reasons all say the same thing."""

    def in_review_passed(self):
        k = self.approved()
        self.in_review(k)
        self.passed(k)
        return k

    def poke(self, k, how):
        tid = self.ts._id_of(k)
        f = self.pl._flow(tid)
        if how == "scope key wrong":
            self.pl._flow_set(tid, 1.0, user_check=dict(f["userCheck"], scope="0" * 64))
        elif how == "criterion removed":
            self.pl._flow_set(tid, 1.0, criteria=f["criteria"][:1])
        elif how == "requirement changed":
            self.pl._flow_set(tid, 1.0, requirements=["something new"])
        elif how == "a criterion open":
            crit = [dict(f["criteria"][0], state="open")] + f["criteria"][1:]
            self.pl._flow_set(tid, 1.0, criteria=crit)
        elif how == "pass written before CC-116":
            self.pl._flow_set(tid, 1.0, user_check={x: v for x, v in f["userCheck"].items() if x != "scope"},
                              criteria=f["criteria"][:1])

    def list_stage(self, k):
        t = self.ts.get(k)
        return self.pl.list_marks(t, self.pl.compact([t["id"]])[t["id"]])["stage"]

    def test_every_reader_agrees_for_each_state(self):
        for how, owed in (("good", False), ("scope key wrong", True), ("criterion removed", True),
                          ("requirement changed", True), ("a criterion open", True),
                          ("pass written before CC-116", False)):
            with self.subTest(how):
                k = self.in_review_passed()
                if how != "good":
                    self.poke(k, how)
                want = "userCheck" if owed else "codeReview"
                self.assertEqual(self.pl.work(k)["flow"]["stage"], want)
                self.assertEqual(self.list_stage(k), want)
                if owed:
                    self.assertIn("user check", self.refused(409, self.pl.review, k, "APPROVE", HEAD, "agent:reviewer",
                                                             session="cr-1", pr=self.pr()))
                else:
                    self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
                    self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_an_owed_ready_ticket_stays_in_review_for_three_polls_with_no_gate_and_no_event(self):
        k = self.in_review_passed()
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        self.hand(k, "IN_REVIEW")                                  # back to review with its approval kept (no Verifying)
        self.pl.confirm(k, "merge", "jay") if self.pl.work(k)["gate"] else None
        self.poke(k, "scope key wrong")
        n = len(self.ts.get(k)["timeline"])
        for _ in range(3):
            self.poll(k)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(len(self.ts.get(k)["timeline"]), n)

    def test_an_owed_ready_to_merge_ticket_opens_no_gate_and_is_not_demoted(self):
        k = self.ready(confirm=False)
        self.pl.confirm(k, "merge", "jay")
        self.pl.db.execute("UPDATE ticket_work SET confirmed='[]' WHERE ticket_id=?", (self.ts._id_of(k),))
        self.poke(k, "scope key wrong")
        before = self.state(k)
        for _ in range(3):
            self.poll(k)
        self.assertEqual(self.state(k), before)
        self.assertIsNone(self.state(k)["gate"])

    def test_the_other_gates_still_close_for_an_owed_ticket_and_only_merge_is_refused(self):
        k = self.ready(confirm=False)
        self.poke(k, "scope key wrong")
        self.refused(409, self.pl.confirm, k, "merge", "jay")
        self.assertEqual(self.pl.work(k)["gate"], "merge")

    def test_a_pass_from_before_cc_116_counts_as_it_always_did_through_five_polls(self):
        k = self.in_review_passed()
        self.poke(k, "pass written before CC-116")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr())
        before = self.state(k)
        for _ in range(5):
            self.poll(k)
        self.assertEqual(self.state(k), before)
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_the_list_runs_the_same_queries_for_one_ticket_and_fifty(self):
        keys = [self.in_review_passed() for _ in range(3)]
        ids = [self.ts._id_of(k) for k in keys]

        def count(chunk):
            seen = []
            self.ts.db.set_trace_callback(seen.append)
            self.pl.compact(chunk)
            self.ts.db.set_trace_callback(None)
            return len(seen)
        one = count(ids[:1])
        self.assertEqual(count(ids), one)
        self.assertEqual(count(ids * 20), one)


class History(Gate):
    def test_a_scope_edit_adds_one_sent_back_row_from_review_or_ready_and_none_from_other_statuses(self):
        k = self.ready()
        self.pl.define(k, "jay", requirements=["new"], developer=True)
        last = self.pl.work(k)["handoffs"][-1]
        self.assertEqual((last["kind"], last["note"], last["to"]), ("sentBack", flow.NOTES["scope_changed"], "userReviewer"))
        k = self.ready()
        self.hand(k, "RESEARCHING")
        n = len(self.pl.work(k)["handoffs"])
        self.pl.define(k, "agent:coordinator", requirements=["new"])
        self.assertEqual(len(self.pl.work(k)["handoffs"]), n)
        self.assertEqual(self.kinds(k, "pipeline.not_ready")[0]["data"]["from"], "RESEARCHING")

    def test_both_notes_are_ccds_own_words(self):
        self.assertIn("scope_changed", flow.NOTES)
        self.assertIn("not_ready", flow.NOTES)
