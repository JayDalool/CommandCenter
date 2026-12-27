"""CC-167: the security engineer is a sign-off seat. It may write only role (its own), evidence (kind note, its own
session) and finding (source review); no stage, verdict, PR link or merge, in the CLI, the daemon and Pipeline."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from ccd import pipeline_cli
from ccd.config import task_projects
from ccd.daemon import ActionError, Daemon
from ccd.pipeline import SIGNOFF_OPS, SECURITY_ENGINEER
from ccd.store import Store
from ccd.tasks import TaskError, TaskStore

from .helpers import cfg, new_db
from .test_flow import Base

SEC = "agent:security-engineer"


class Cli(unittest.TestCase):
    def test_a_role_accepted_and_session_sent(self):
        m, path, body, actor = pipeline_cli.build(["role", "CC-9", "--role", "security-engineer", "--session", "sec-1"])
        self.assertEqual((m, path, actor), ("POST", "/api/tasks/CC-9/work/role", SEC))
        self.assertEqual((body["role"], body["session"]), ("security-engineer", "sec-1"))
        _m, _p, body, _a = pipeline_cli.build(["evidence", "CC-9", "--role", "security-engineer", "--kind", "note",
                                               "--ref", "security-signoff", "--note", "pass: ok", "--session", "sec-1"])
        self.assertEqual((body["kind"], body["session"]), ("note", "sec-1"))
        with self.assertRaises(SystemExit):
            pipeline_cli.build(["role", "CC-9", "--role", "no-such-seat", "--session", "x"])


class SignOff(Base):
    def building(self):
        k = self.approved()
        self.pl.start(k, f"{k}-valuation", "/srv/server/worktrees/sv/" + k, "agent:coordinator")
        return k

    def counts(self, k):
        tid = self.ts._id_of(k)
        q = lambda t: self.ts.db.execute(f"SELECT COUNT(*) FROM {t} WHERE ticket_id=?", (tid,)).fetchone()[0]
        return tuple(q(t) for t in ("ticket_events", "ticket_questions", "ticket_evidence", "ticket_findings")), \
            self.ts.get(k)["status"], self.pl.work(k)["roles"]

    def sign(self, k, session="sec-1"):
        self.pl.role(k, "security-engineer", SEC, session=session)
        return self.pl.evidence(k, "note", "security-signoff", "pass: no findings", SEC)

    def test_b_signoff_is_stored_with_seat_and_session_and_leaves_status(self):
        k = self.building()
        before = self.ts.get(k)["status"]
        self.sign(k)
        w = self.pl.work(k)
        self.assertEqual(self.ts.get(k)["status"], before)
        self.assertEqual(w["roles"]["security-engineer"]["session"], "sec-1")
        s = w["securitySignoffs"][0]
        self.assertEqual((s["seat"], s["session"], s["ref"], s["note"]),
                         ("security-engineer", "sec-1", "security-signoff", "pass: no findings"))
        self.assertEqual(w["evidence"][-1]["actor"], SEC)

    def test_cc213_a_basic_credential_in_a_signoff_note_is_refused_and_a_plain_word_is_kept(self):
        """CC-213 (D-007): Authorization Basic with a credential-shaped value is refused like Bearer and Digest; Basic
        alone or with a plain word still stores. Values are placeholders: base64 of the letters A to H and A to L."""
        k = self.building()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        before = self.counts(k)
        for bad in ("pass: Authorization: Basic QUJDREVGR0g=", "pass: Authorization Basic QUJDREVGR0hJSktM"):
            self.refused(400, self.pl.evidence, k, "note", "security-signoff", bad, SEC)
        self.assertEqual(self.counts(k), before)
        for ok in ("pass: Authorization Basic", "pass: Authorization: Basic", "pass: Authorization Basic header",
                   "pass: Authorization: Basic Authentication is refused"):
            self.pl.evidence(k, "note", "security-signoff", ok, SEC)

    def test_b_a_review_finding_is_allowed(self):
        k = self.building()
        self.pl.finding(k, {"scope": "in", "category": "auth", "summary": "x"}, SEC, "review")
        self.refused(403, self.pl.finding, k, {"scope": "in", "category": "auth", "summary": "x"}, SEC, "owner")
        self.refused(403, self.pl.finding, k, {"scope": "in", "category": "auth", "summary": "x"}, SEC, "verifier")

    def test_c_missing_wrong_kind_and_own_sessions_are_refused(self):
        k = self.building()
        before = self.counts(k)
        self.refused(400, self.pl.evidence, k, "note", "s", "n", SEC)              # no session recorded or given
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        before = self.counts(k)
        self.refused(400, self.pl.evidence, k, "screenshot", "s", "n", SEC)         # wrong kind
        impl = self.pl.work(k)["roles"]["implementer"]["session"]
        for sess in (impl, k, k.lower(), "inv-1"):                                  # implementer, key, lowercased, planner
            self.refused(409, self.pl.evidence, k, "note", "s", "n", SEC, session=sess)
        self.assertEqual(self.counts(k), before)

    def test_c2_a_session_holding_any_other_seat_cannot_sign_off(self):
        # CC-201: the lead, the reviewers and the verifier hold seats too; a sign-off under their session is not independent.
        k = self.building()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        for role, sess in (("coordinator", "lead-1"), ("reviewer", "rev-1"), ("verifier", "ver-9"),
                           ("user-reviewer", "usr-1"), ("tech-reviewer", "tech-1")):
            self.pl.role(k, role, f"agent:{role}", session=sess)
            before = self.counts(k)
            self.refused(409, self.pl.evidence, k, "note", "s", "n", SEC, session=sess)
            self.assertEqual(self.counts(k), before, role)
        self.pl.evidence(k, "note", "security-signoff", "pass: ok", SEC, session="sec-fresh")  # a fresh session still signs

    def test_g_only_the_security_engineer_writes_its_role_and_only_that_role(self):
        k = self.building()
        before = self.counts(k)
        self.refused(403, self.pl.role, k, "security-engineer", "agent:planner", session="x")
        self.refused(403, self.pl.role, k, "security-engineer", "agent:coordinator", session="x")
        for r in ("implementer", "planner", "reviewer"):
            self.refused(403, self.pl.role, k, r, SEC, session="x")
        self.assertEqual(self.counts(k), before)

    def test_f_backstop_refuses_ask_stale_and_every_ticket_move_and_writes_nothing(self):
        k = self.building()
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")   # rework needs a review
        before = self.counts(k)
        calls = {
            "ask": lambda: self.pl.ask(k, ["Is it safe?"], SEC),
            "stale": lambda: self.pl.stale(k, "not needed", SEC),
            "block": lambda: self.pl.block(k, "stuck", SEC),
            "replan": lambda: self.pl.replan(k, "again", SEC),
            "rework": lambda: self.pl.rework(k, "defect", SEC),
            "handoff": lambda: self.pl.handoff(k, {"done": "x"}, SEC),
        }
        for name, call in calls.items():
            with self.subTest(op=name):
                with self.assertRaises(TaskError) as e:
                    call()
                self.assertEqual(e.exception.status, 403, e.exception.message)
                self.assertEqual(self.counts(k), before)      # no question row, no event, no status or role change

    def test_h_other_seats_keep_their_rules(self):
        k = self.building()
        self.pl.evidence(k, "screenshot", "a.png", None, "agent:planner", session="ignored")
        row = self.pl.work(k)["evidence"][-1]
        self.assertEqual((row["actor"], row["kind"]), ("agent:planner", "screenshot"))
        # the verifier case: a session is ignored and the event data keeps its two keys
        self.pl.evidence(k, "test", "suite", None, "agent:verifier", session="ver-1")
        ev = self.ts.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.evidence' "
                                "ORDER BY id DESC LIMIT 1", (self.ts._id_of(k),)).fetchone()[0]
        self.assertEqual(set(json.loads(ev)), {"kind", "stage"})
        self.pl.ask(k, ["Which?"], "agent:coordinator")
        self.assertEqual(self.pl.work(k)["securitySignoffs"], [])


class Daemon403(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(new_db())
        self.ts = TaskStore(os.path.join(tempfile.mkdtemp(prefix="se-"), "tasks.db"), task_projects(cfg()))
        self.d = Daemon(cfg(meter={"roots": []}), self.store, None, tasks=self.ts)
        self.k = self.d.task_create({"project": "samvision", "title": "x"}, "jay")["key"]

    async def asyncTearDown(self):
        self.store.close()

    def snapshot(self):
        q = lambda t: self.ts.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        return tuple(q(t) for t in ("ticket_events", "ticket_questions", "ticket_evidence", "usage_records")), \
            self.ts.get(self.k)["status"]

    def test_d_every_op_but_role_evidence_finding_is_refused_before_metering(self):
        before = self.snapshot()
        ops = [o for o in Daemon.PIPELINE_OPS if o not in SIGNOFF_OPS]
        self.assertGreater(len(ops), 20)
        for op in ops:
            with self.subTest(op=op):
                with self.assertRaises(ActionError) as e:
                    self.d.task_work_op(self.k, op, {"usage": {"model": "claude-opus-5-5", "inputTokens": 1,
                                                                "outputTokens": 1}}, SEC)
                self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.snapshot(), before)

    def test_d_the_403_comes_before_the_paused_check_budget_and_metering(self):
        with mock.patch.object(self.d, "_not_paused") as paused, mock.patch.object(self.d, "budget_gate") as gate, \
                mock.patch.object(self.d, "_meter_report") as meter:
            self.d.budget_holds_on = True
            for op in ("start", "rework", "replan", "plan"):
                with self.assertRaises(ActionError) as e:
                    self.d.task_work_op(self.k, op, {"usage": {}}, SEC)
                self.assertEqual(e.exception.status, 403)
        paused.assert_not_called()
        gate.assert_not_called()
        meter.assert_not_called()

    def test_e_patch_is_refused_on_a_pipeline_ticket(self):
        self.ts.update(self.k, {"description": "Check the sign-off seat is refused PATCH"}, "jay")
        self.d.task_work_op(self.k, "intake", {"size": "standard", "criteria": ["Works"], "priority": "HIGH"},
                            "agent:coordinator")
        self.assertTrue(self.d.pipeline.participating(self.k))
        before = self.snapshot()
        for body in ({"status": "DONE"}, {"labels": ["x"]}, {"title": "y"}):
            with self.assertRaises(ActionError) as e:
                self.d.task_update(self.k, body, SEC)
            self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.snapshot(), before)

    def test_d_the_signoff_ops_are_not_refused_by_the_new_check(self):
        self.d.task_work_op(self.k, "role", {"role": "security-engineer", "session": "sec-1"}, SEC)
        self.d.task_work_op(self.k, "evidence", {"kind": "note", "ref": "security-signoff", "note": "pass",
                                                 "session": "sec-1"}, SEC)
        self.assertEqual(self.d.task_work_op(self.k, "evidence", {"kind": "note", "ref": "r", "session": "sec-1"},
                                             SEC)["securitySignoffs"][0]["session"], "sec-1")

    def test_e_update_pr_link_and_merge_are_refused(self):
        before = self.snapshot()
        with self.assertRaises(ActionError) as e:
            self.d.task_update(self.k, {"status": "DONE"}, SEC)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            self.d.task_update(self.k, {"labels": ["x"]}, SEC)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            self.d.task_link(self.k, {"kind": "pr", "ref": "JayDalool/CommandCenter#1"}, SEC)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(ActionError) as e:
            asyncio.run(self.d.act_merge("samvision", None, SEC))
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.snapshot(), before)

    def test_h_other_actors_never_meet_the_new_refusal(self):
        for actor in ("agent:reviewer", "agent:implementer", "agent:coordinator"):
            for op in Daemon.PIPELINE_OPS:
                try:
                    self.d.task_work_op(self.k, op, {}, actor)
                except ActionError as e:
                    self.assertNotIn("security engineer", e.message, f"{actor} {op}")
                except TaskError:
                    pass


if __name__ == "__main__":
    unittest.main()
