"""CC-118: a risky ticket needs the security engineer's pass at its exact PR head whatever files it changes, and a pass
written under a developer or planner session never counts, however late the gate is read. The one rule is still
Pipeline.security_owed (CC-193); these tests drive it through the risky and session-bar cases."""
import asyncio

from ccd import flow
from ccd.daemon import ActionError, Daemon
from ccd.pipeline import TaskError
from ccd.store import Store

from .helpers import cfg
from .test_flow import HEAD, HEAD2
from .test_security_gate import HIT, SAFE, SEC, GateBase, h7, owed_text


B1 = "c" * 40


def fact(h0, h1):
    """The base-merge fact the daemon proves (as test_base_merge_carry.fact)."""
    return {"ok": True, "from": h0, "to": h1, "base": B1, "reason": "base_merge_same_diff", "diff": "d" * 64}


def risky_text(k, h, paths=None):
    more = f" and the PR changes protected paths ({paths})" if paths else ""
    return (f"no security sign-off at {h7(h)}: {k} is a risky ticket{more}; "
            f"the security engineer records a pass with --head {h7(h)}")


class RiskyBase(GateBase):
    def risky(self, files=SAFE, project="commandcenter", head=HEAD, labels=None, complete=True, size="risky"):
        """An approved, user-checked ticket at `head` that the board shows as risky, sitting wherever the rule puts it."""
        fields = {"labels": labels} if labels else {}
        k = self.planned(size=size, project=project, **fields)
        self.pl.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", blast="one view", tests=["unit"], session="tr-1")
        if self.pl.work(k)["gate"] == "plan":
            self.pl.confirm(k, "plan", "jay")
        self.in_review(k)
        self.files, self.complete = SAFE, True
        self.passed(k, head)
        self.files, self.complete = files, complete
        self.pl.review(k, "APPROVE", head, "agent:reviewer", session="cr-1", pr=self.pr(head))
        return k


class RiskyRule(RiskyBase):
    def test_c1_a_risky_ticket_with_safe_files_is_held_until_a_pass_at_the_head(self):
        k = self.risky()
        self.assertEqual(self.pl.work(k)["size"], "risky")
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.kinds(k, "pipeline.ready_to_merge"), [])
        ev = self.kinds(k, "pipeline.security_owed")
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0]["data"]["risky"])
        self.poll(k)
        self.assertEqual(len(self.kinds(k, "pipeline.security_owed")), 1, "a poll adds nothing per tick")
        g = self.gate(k)
        self.assertEqual((g["required"], g["signed"], g["reason"]), (True, False, risky_text(k, HEAD)))
        self.sign(k)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertTrue(self.gate(k)["signed"])
        rows = [h for h in self.pl.work(k)["handoffs"] if h["note"] == flow.NOTES["security_owed_risky"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual(flow.NOTES["security_owed_risky"],
                         "Approved; held for a security sign-off at this head (risky ticket)")

    def test_c1_the_same_holds_for_a_label_risky_ticket_a_samvision_ticket_and_a_broken_reader(self):
        def boom(project):
            raise RuntimeError("policy broke")
        cases = {
            "label": dict(size="standard", labels=["security"]),
            "samvision": dict(project="samvision"),
            "no reader": dict(),
            "raising reader": dict(),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.setUp()
                if name == "no reader":
                    self.pl.protected_paths = None
                if name == "raising reader":
                    self.pl.protected_paths = boom
                k = self.risky(**kw)
                self.assertEqual(self.pl.work(k)["size"], "risky")
                self.assertEqual(self.status(k), "IN_REVIEW")
                g = self.gate(k)
                self.assertEqual((g["required"], g["signed"]), (True, False))
                if name != "raising reader":
                    self.assertEqual(g["reason"], risky_text(k, HEAD))
                self.sign(k)
                self.poll(k)
                self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_c1_a_risky_ticket_that_also_hits_a_protected_path_names_both(self):
        k = self.risky(HIT)
        self.assertEqual(self.gate(k)["reason"], risky_text(k, HEAD, "server/ccd/pipeline.py"))

    def test_requirement_1_a_standard_ticket_with_safe_files_still_reaches_ready_unsigned(self):
        k = self.reviewed(SAFE)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.kinds(k, "pipeline.security_owed"), [])
        self.assertEqual(self.gate(k)["required"], False)
        # A standard ticket on a protected path keeps today's CC-193 sentence, not the risky one.
        k2 = self.reviewed(HIT)
        self.assertEqual(self.gate(k2)["reason"], owed_text(HEAD))

    def test_c4_a_pass_at_one_head_does_not_cover_a_new_non_base_head(self):
        k = self.risky()
        self.sign(k, HEAD)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.poll(k, HEAD2)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.passed(k, HEAD2)
        self.pl.review(k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=self.pr(HEAD2))
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.gate(k)["reason"], risky_text(k, HEAD2))

    def test_c4_a_proven_base_merge_carry_keeps_the_pass_for_a_risky_ticket(self):
        # Q1 = B (Jay): the CC-192 carry applies to risky tickets too; only a proven base-only merge carries.
        k = self.risky()
        self.sign(k, HEAD)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.sync_pr(k, dict(self.pr(HEAD2), baseMerge=fact(HEAD, HEAD2)))
        self.assertEqual(len(self.kinds(k, "pipeline.review_carried")), 1)
        self.assertIn("security", self.kinds(k, "pipeline.review_carried")[0]["data"]["records"])
        self.assertTrue(self.gate(k)["signed"])
        self.assertEqual(self.status(k), "READY_TO_MERGE")


class SessionBar(RiskyBase):
    def test_c2_a_pass_written_before_the_same_session_becomes_implementer_does_not_count(self):
        k = self.risky()
        self.sign(k, session="dev-1")
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")           # nobody has taken the seat yet
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        g = self.gate(k)
        self.assertFalse(g["signed"])
        self.assertEqual(g["reason"], f"the security sign-off at {h7(HEAD)} was written under the developer's or "
                                      f"planner's session and does not count; a fresh session signs off at {h7(HEAD)}")
        self.sign(k, session="sec-2")
        self.assertTrue(self.gate(k)["signed"])

    def test_c2_a_replaced_implementer_session_and_a_planner_session_stay_barred(self):
        k = self.risky()
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        self.pl.role(k, "implementer", "agent:implementer", session="dev-2")     # dev-1 is no longer on the roles row
        self.sign(k, session="dev-1")
        self.assertFalse(self.gate(k)["signed"])
        self.pl.role(k, "planner", "agent:planner", session="inv-9")
        self.pl.role(k, "planner", "agent:planner", session="inv-10")
        self.sign(k, session="inv-9")
        self.assertFalse(self.gate(k)["signed"])
        self.sign(k, session="sec-2")
        self.assertTrue(self.gate(k)["signed"])

    def test_cc234_c2_a_pass_reads_unsigned_once_its_session_later_took_reviewer_or_coordinator(self):
        # CC-234 c2: the gate read barred only the implementer and planner seats, so a pass under a session that later
        # took the reviewer or the lead's seat still counted.
        for seat in ("reviewer", "coordinator", "verifier", "tech-reviewer", "user-reviewer", "design-reviewer"):
            with self.subTest(seat=seat):
                self.setUp()
                k = self.risky()
                self.sign(k, session="late-1")
                self.poll(k)
                self.assertEqual(self.status(k), "READY_TO_MERGE")         # nobody had taken another seat yet
                self.pl.role(k, seat, f"agent:{seat}", session="late-1")
                g = self.gate(k)
                self.assertFalse(g["signed"])
                self.assertIn("does not count", g["reason"])
                self.sign(k, session="sec-2")
                self.assertTrue(self.gate(k)["signed"])

    def test_cc234_a_security_sign_off_after_approve_leaves_the_review_verdict_head_and_cycles_alone(self):
        k = self.risky()
        before = self.pl.work(k)["review"]
        self.assertEqual((before["verdict"], before["head"]), ("APPROVE", HEAD))
        self.sign(k, session="sec-2")
        self.sign(k, session="sec-3", result="fail")
        after = self.pl.work(k)["review"]
        for field in ("verdict", "head", "cycles"):
            self.assertEqual(after[field], before[field], field)

    def test_c2_the_role_event_carries_the_cleaned_session(self):
        k = self.risky()
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        self.assertEqual(self.kinds(k, "pipeline.role")[-1]["data"], {"role": "implementer", "session": "dev-1"})

    def test_c2_the_bar_covers_a_cc_193_sign_off_on_a_standard_protected_path_ticket(self):
        k = self.reviewed(HIT)
        self.sign(k, session="dev-1")
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        self.assertFalse(self.gate(k)["signed"])

    def test_c2_a_fail_from_a_barred_session_still_holds(self):
        k = self.risky()
        self.sign(k, session="sec-2")
        self.sign(k, session="dev-1", result="fail")        # written before dev-1 took the implementer seat
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        g = self.gate(k)
        self.assertFalse(g["signed"])
        self.assertIn("is a fail", g["reason"])

    def test_c2_the_write_time_refusal_stays(self):
        k = self.risky()
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        self.pl.role(k, "security-engineer", SEC, session="dev-1")
        with self.assertRaises(TaskError) as e:
            self.pl.evidence(k, "note", "security-signoff", "pass", SEC, session="dev-1", head=HEAD, result="pass")
        self.assertEqual(e.exception.status, 409)


class MergePresses(RiskyBase):
    """merge_batch, act_merge, Slack's merge and confirm(merge) read the same rule for a risky Ready row."""

    def setUp(self):
        super().setUp()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.d = Daemon(cfg(), self.store, None, tasks=self.ts)
        self.addCleanup(self.ts.close)
        self.d.pipeline = self.pl
        self.pl.protected_paths = self.d._protected_paths
        self.d._open_prs = lambda t: [self.pr()]

    def ready_unsigned(self):
        """A risky row that is Ready to Merge without a pass: signed to get there, then the pass is barred."""
        k = self.risky()
        self.sign(k, session="dev-1")
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.role(k, "implementer", "agent:implementer", session="dev-1")
        return k

    def check_refused(self, k, want):
        ready, skipped = self.d.merge_batch("commandcenter")
        self.assertEqual(([r["key"] for r in ready], skipped), ([], [{"key": k, "reason": want}]))
        for call in (lambda: self.d.act_merge("commandcenter", [{"key": k, "head": HEAD}], developer=True),
                     lambda: self.d.act_merge("commandcenter", [{"key": k, "head": HEAD}], via="slack")):
            with self.assertRaises(ActionError) as e:
                asyncio.run(call())
            self.assertEqual(e.exception.status, 409)
            self.assertIn(want, str(e.exception.message))
        self.assertIn(want, self.refused(409, self.pl.confirm, k, "merge", "jay"))
        self.assertNotIn(f"merge:{HEAD}", self.pl.work(k)["confirmed"])

    def test_c3_a_barred_pass_on_a_ready_row_is_refused_by_every_press(self):
        k = self.ready_unsigned()
        self.check_refused(k, f"the security sign-off at {h7(HEAD)} was written under the developer's or planner's "
                              f"session and does not count; a fresh session signs off at {h7(HEAD)}")

    def test_c3_an_unsigned_risky_ready_row_names_the_risky_sentence_on_every_press(self):
        # Ready before the ticket was raised to risky (as a row that is Ready when this goes live): nothing demotes it.
        k = self.reviewed(SAFE)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        # Set straight in the flow row: define() would demote the row, and this one models a row already Ready.
        self.ts._begin()
        self.pl._flow_set(self.ts._id_of(k), 1.0, size="risky")
        self.ts.db.commit()
        self.assertEqual(self.pl.work(k)["size"], "risky")
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.check_refused(k, risky_text(k, HEAD))
        self.sign(k, session="sec-2")
        ready, skipped = self.d.merge_batch("commandcenter")
        self.assertEqual(([r["key"] for r in ready], skipped), ([k], []))

    def test_confirm_merge_on_a_standard_protected_path_ticket_without_a_pass_is_refused(self):
        self.pl.protected_paths = None
        k = self.reviewed(HIT)
        self.pl.protected_paths = self.d._protected_paths
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.sync_pr(k, self.pr())
        self.assertIn(owed_text(HEAD), self.refused(409, self.pl.confirm, k, "merge", "jay"))
        self.sign(k)
        self.pl.confirm(k, "merge", "jay")
        self.assertIn(f"merge:{HEAD}", self.pl.work(k)["confirmed"])
