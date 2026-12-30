"""CC-193: a PR that changes a protected path is held at In Review until the security engineer records a pass for the
PR's current head. The one rule is Pipeline.security_owed; _ready, the poll's late gate, work() and the merge presses
(Daemon._merge_hold) all ask it."""
import asyncio
import json
import unittest

from ccd import flow, hq, pipeline_cli, records
from ccd.daemon import ActionError, Daemon
from ccd.pipeline import Pipeline
from ccd.store import Store
from ccd.tasks import TaskStore

from .helpers import cfg, handoff_as
from .test_flow import HEAD, HEAD2, PROJECTS, Base

SEC = "agent:security-engineer"
PROTECTED = ["server/ccd/**", "scripts/**", "launcher/**", ".github/**", "policy/**", "web/app/src/**", ".claude/**",
             "AGENTS.md", "CLAUDE.md"]
SAFE = [{"path": "server/tests/test_x.py", "changeType": "MODIFIED"}, {"path": "docs/x.md", "changeType": "ADDED"}]
HIT = [{"path": "server/ccd/pipeline.py", "changeType": "MODIFIED"}]


def h7(h):
    return h[:7]


def owed_text(h, paths="server/ccd/pipeline.py"):
    return (f"no security sign-off at {h7(h)}: the PR changes protected paths ({paths}); "
            f"the security engineer records a pass with --head {h7(h)}")


def unread_text(h):
    return (f"no security sign-off at {h7(h)}: ccd has not read the PR's complete changed-file list, so protected "
            f"paths cannot be ruled out; the security engineer records a pass with --head {h7(h)}")


class GateBase(Base):
    def setUp(self):
        super().setUp()
        self.files, self.complete = SAFE, True
        self.ref = "JayDalool/CommandCenter#1"
        self.pl.protected_paths = lambda project: PROTECTED if project == "commandcenter" else []

    def pr(self, head=HEAD):
        return {"ref": self.ref, "head": head, "ciGreen": True, "draft": False,
                "files": self.files, "filesComplete": self.complete}

    def kinds(self, k, kind):
        return [e for e in self.ts.get(k)["timeline"] if e.get("kind") == kind]

    def reviewed(self, files=HIT, complete=True, project="commandcenter", head=HEAD):
        """An approved CC ticket at `head`: user check passed, APPROVE recorded, sitting wherever the rule puts it."""
        k = self.approved(project=project)
        self.in_review(k)
        # The user check is not what is under test and needs a readable file list; the rule's read is the review's.
        self.files, self.complete = SAFE, True
        self.passed(k, head)
        self.files, self.complete = files, complete
        self.pl.review(k, "APPROVE", head, "agent:reviewer", session="cr-1", pr=self.pr(head))
        return k

    def sign(self, k, head=HEAD, result="pass", note=None, session="sec-1"):
        self.pl.role(k, "security-engineer", SEC, session=session)
        return self.pl.evidence(k, "note", "security-signoff", note or f"{result}: scope, findings", SEC,
                                session=session, head=head, result=result)

    def poll(self, k, head=HEAD):
        return self.pl.sync_pr(k, self.pr(head))

    def gate(self, k):
        return self.pl.work(k)["securityGate"]


class Hold(GateBase):
    def test_c1_unsigned_protected_pr_stays_in_review_with_one_event(self):
        k = self.reviewed()
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.kinds(k, "pipeline.ready_to_merge"), [])
        ev = self.kinds(k, "pipeline.security_owed")
        self.assertEqual(len(ev), 1)
        self.assertIn(h7(HEAD), ev[0]["trigger"])
        self.assertTrue(ev[0]["trigger"].startswith(f"held at {h7(HEAD)}: "))
        self.poll(k)
        self.poll(k)
        self.assertEqual((self.status(k), len(self.kinds(k, "pipeline.security_owed"))), ("IN_REVIEW", 1))

    def test_c1_a_pass_at_the_head_promotes_on_the_next_poll(self):
        k = self.reviewed()
        self.sign(k)
        self.assertEqual(self.status(k), "IN_REVIEW")      # the seat's evidence never moves the status (CC-167)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(len(self.kinds(k, "pipeline.ready_to_merge")), 1)

    def test_c1_latest_sign_off_wins_and_fail_holds_with_reason_d(self):
        k = self.reviewed()
        self.sign(k, result="pass")
        self.sign(k, result="fail")
        self.poll(k)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.gate(k)["reason"],
                         f"the security sign-off at {h7(HEAD)} is a fail: the developer fixes it and the security "
                         f"engineer signs off again at the new head")
        self.sign(k, result="pass")
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")

    def test_c1_a_sign_off_without_a_head_never_counts(self):
        k = self.reviewed()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        self.pl.evidence(k, "note", "security-signoff", "pass: ok", SEC, session="sec-1")
        self.poll(k)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.gate(k)["reason"], owed_text(HEAD))

    def test_result_comes_from_the_explicit_result_not_the_note(self):
        k = self.reviewed()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        # The seat template reads "pass|fail: ..."; a regex on the note would call this a pass.
        self.pl.evidence(k, "note", "security-signoff", "pass|fail: scope, findings", SEC, session="sec-1",
                         head=HEAD, result="fail")
        self.poll(k)
        self.assertEqual(self.status(k), "IN_REVIEW")
        s = self.pl.work(k)["securitySignoffs"][-1]
        self.assertEqual((s["head"], s["result"]), (HEAD, "fail"))
        # A head-bound sign-off without a result, or with another word, is refused and nothing is written.
        before = len(self.pl.work(k)["securitySignoffs"])
        for bad in (None, "", "ok", "PASS "):
            self.refused(400, self.pl.evidence, k, "note", "security-signoff", "pass", SEC, session="sec-1",
                         head=HEAD, result=bad)
        self.assertEqual(len(self.pl.work(k)["securitySignoffs"]), before)

    def test_cc202_a_result_without_a_head_is_refused_and_writes_nothing(self):
        k = self.reviewed()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        before = len(self.pl.work(k)["securitySignoffs"])
        for res in ("pass", "fail"):
            self.refused(400, self.pl.evidence, k, "note", "security-signoff", "x", SEC, session="sec-1", result=res)
        self.assertEqual(len(self.pl.work(k)["securitySignoffs"]), before)

    def test_cc202_a_pinned_pr_in_another_repo_follows_its_own_repos_rule(self):
        seen = []
        self.pl.protected_paths = lambda project: (seen.append(project), PROTECTED)[1]
        k = self.reviewed()
        # A registered project's repo: that project's rule is read, and the reason names the repo.
        pr = dict(self.pr(), ref="JayDalool/GauzeMate#7")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=pr)
        why = self.pl.security_owed(self.ts._id_of(k), self.ts.get(k), HEAD)
        self.assertIn("gauzemate", seen)
        self.assertIn("JayDalool/GauzeMate: the PR changes protected paths", why)

    def test_cc202_a_pinned_pr_in_an_unregistered_repo_holds_and_says_so(self):
        k = self.reviewed()
        pr = dict(self.pr(), ref="JayDalool/jay-dev#3")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="cr-2", pr=pr)
        why = self.pl.security_owed(self.ts._id_of(k), self.ts.get(k), HEAD)
        self.assertIn("JayDalool/jay-dev, which is no registered project's repository", why)

    def test_cc202_a_stored_read_of_an_older_head_does_not_decide_the_repo_for_the_current_head(self):
        k = self.reviewed()
        tid = self.ts._id_of(k)
        # An older head's read named another registered repo, whose rule lists nothing protected. It must not choose
        # the repo for the current head; the ticket's own rule applies and the unread head is held.
        old = dict(ref="JayDalool/GauzeMate#7", head="e" * 40, paths=[], unknown=False)
        self.pl._flow_set(tid, 9.0, rounds=dict(self.pl._flow(tid)["rounds"] or {}, protected=old))
        why = self.pl.security_owed(tid, self.ts.get(k), HEAD)
        self.assertTrue(why)
        self.assertNotIn("GauzeMate", why)

    def test_head_must_be_a_commit_sha_and_other_seats_cannot_sign_off(self):
        k = self.reviewed()
        self.pl.role(k, "security-engineer", SEC, session="sec-1")
        for bad in ("abc", "x" * 40, HEAD[:39], HEAD + "\n"):
            self.refused(400, self.pl.evidence, k, "note", "security-signoff", "pass", SEC, session="sec-1",
                         head=bad, result="pass")
        for actor in ("agent:reviewer", "agent:coordinator", "agent:verifier"):
            self.pl.evidence(k, "note", "security-signoff", "pass", actor, head=HEAD, result="pass")
        self.poll(k)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.pl.work(k)["securitySignoffs"], [])

    def test_fail_closed_cases_each_hold(self):
        def f(path, change="MODIFIED"):
            return {"path": path, "changeType": change}
        cases = {
            "empty list": ([], True, unread_text(HEAD)),
            "list cut short": (SAFE, False, unread_text(HEAD)),
            "100 files": ([f(f"docs/{i}.md") for i in range(100)], True, unread_text(HEAD)),
            "renamed": (SAFE + [f("docs/y.md", "RENAMED")], True, unread_text(HEAD)),
            "copied": (SAFE + [f("docs/y.md", "COPIED")], True, unread_text(HEAD)),
            "deleted": (SAFE + [f("docs/y.md", "DELETED")], True, unread_text(HEAD)),
            "no change type": (SAFE + [{"path": "docs/y.md"}], True, unread_text(HEAD)),
            "plain string path": (SAFE + ["docs/y.md"], True, unread_text(HEAD)),
            "unsafe path": (SAFE + [f("docs/../x.md")], True, unread_text(HEAD)),
            "upper-case folder": ([f("Server/CCD/x.py")], True, owed_text(HEAD, "Server/CCD/x.py")),
            "lower-case file": ([f("agents.md")], True, owed_text(HEAD, "agents.md")),
        }
        for name, (files, complete, reason) in cases.items():
            with self.subTest(name):
                self.setUp()
                k = self.reviewed(files, complete)
                self.assertEqual(self.status(k), "IN_REVIEW")
                self.assertEqual(len(self.kinds(k, "pipeline.security_owed")), 1)
                self.assertEqual(self.gate(k)["reason"], reason)
                self.assertEqual(self.gate(k)["required"], True)

    def test_a_protected_paths_reader_that_raises_or_answers_unknown_holds(self):
        def boom(project):
            raise RuntimeError("policy broke")
        for name, reader in (("raises", boom), ("unknown", lambda project: None)):
            with self.subTest(name):
                self.setUp()
                self.pl.protected_paths = reader
                k = self.reviewed(SAFE)
                self.assertEqual(self.status(k), "IN_REVIEW")
                g = self.gate(k)             # work() must never raise: it feeds every board read
                self.assertEqual((g["required"], g["signed"]), (True, False))
                self.assertIn("policy profile is missing or invalid", g["reason"])
                self.assertIn(f"--head {h7(HEAD)}", g["reason"])

    def test_non_protected_prs_are_unaffected(self):
        k = self.reviewed(SAFE)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.kinds(k, "pipeline.security_owed"), [])
        self.assertEqual(self.gate(k)["required"], False)
        # SamVision's profile lists no protected paths: server/ccd/x.py means nothing there.
        self.ref = "JayDalool/SamVisionAI#1"      # CC-202: the PR must be in SamVision's own repo to follow its rule
        k2 = self.reviewed([{"path": "server/ccd/x.py", "changeType": "MODIFIED"}], project="samvision")
        self.assertEqual(self.status(k2), "READY_TO_MERGE")
        self.assertEqual(self.kinds(k2, "pipeline.security_owed"), [])

    def test_a_bare_pipeline_has_no_gate(self):
        self.pl.protected_paths = None
        k = self.reviewed()
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertIsNone(self.gate(k)["reason"])

    def test_c2_a_pass_at_an_older_head_does_not_count_for_a_newer_one(self):
        k = self.reviewed()
        self.sign(k, HEAD)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.poll(k, HEAD2)                            # a new commit: the approval and the user check go
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.passed(k, HEAD2)
        self.pl.review(k, "APPROVE", HEAD2, "agent:reviewer", session="cr-2", pr=self.pr(HEAD2))
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual(self.gate(k)["reason"], owed_text(HEAD2))
        ev = self.kinds(k, "pipeline.security_owed")
        self.assertIn(h7(HEAD2), ev[-1]["trigger"])
        self.sign(k, HEAD2)
        self.poll(k, HEAD2)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        tid = self.ts._id_of(k)
        self.assertEqual(self.pl._signoff_heads(tid, HEAD2), {HEAD2})

    def test_c3_the_board_shows_the_reason(self):
        k = self.reviewed()
        w = self.pl.work(k)
        self.assertEqual(w["securityGate"], {"required": True, "head": HEAD, "signed": False, "reason": owed_text(HEAD)})
        rows = [h for h in w["handoffs"] if h["note"] == flow.NOTES["security_owed"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["stage"], rows[0]["kind"], rows[0]["from"], rows[0]["to"]),
                         ("codeReview", "blocked", "codeReviewer", None))
        self.assertEqual(flow.NOTES["security_owed"],
                         "Approved; held for a security sign-off at this head (protected paths changed)")
        self.assertEqual(w["status"], "IN_REVIEW")
        self.assertEqual(hq.PIPELINE_HIGHLIGHTS["pipeline.security_owed"], "waiting for a security sign-off")
        self.assertEqual(records._SECTION["pipeline.security_owed"], "Review")
        self.sign(k)
        self.assertTrue(self.gate(k)["signed"])
        self.assertIsNone(self.gate(k)["reason"])

    def test_a_ticket_with_no_review_head_has_no_gate(self):
        k = self.approved(project="commandcenter")
        self.assertIsNone(self.pl.work(k)["securityGate"])


class Legacy(GateBase):
    """A row that was Ready before the gate existed stays Ready (answer 291); only the merge presses refuse it."""

    def legacy_ready(self):
        self.pl.protected_paths = None
        k = self.reviewed(HIT)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.protected_paths = lambda project: PROTECTED
        return k

    def test_first_poll_stores_the_read_and_keeps_the_row_ready_without_a_gate(self):
        k = self.legacy_ready()
        self.pl.sync_pr(k, self.pr())
        w = self.pl.work(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(w["securityGate"]["reason"], owed_text(HEAD))
        self.assertEqual(self.kinds(k, "pipeline.security_owed"), [])      # nothing demoted, nothing announced

    def test_the_late_gate_is_not_opened_for_an_unsigned_row(self):
        k = self.legacy_ready()
        self.ts.db.execute("UPDATE ticket_work SET gate=NULL, gate_reason=NULL WHERE ticket_id=?", (self.ts._id_of(k),))
        self.pl.sync_pr(k, self.pr())
        self.assertIsNone(self.pl.work(k)["gate"])
        self.sign(k)
        self.pl.sync_pr(k, self.pr())
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["securityGate"]["signed"], True)
        self.assertEqual(self.pl.work(k)["gate"], "merge")      # the gate opens once the pass is on record


class Merge(GateBase):
    """The merge presses read the same rule: merge_batch, act_merge and Slack's merge refuse an unsigned Ready row."""

    def setUp(self):
        super().setUp()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.d = Daemon(cfg(), self.store, None, tasks=self.ts)
        self.addCleanup(self.ts.close)
        self.d.pipeline = self.pl                     # the same ticket store and evidence folder
        self.pl.protected_paths = self.d._protected_paths
        self.d._open_prs = lambda t: [self.pr()]

    def ready_unsigned(self):
        self.pl.protected_paths = None
        k = self.reviewed(HIT)
        self.pl.protected_paths = self.d._protected_paths
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.pl.sync_pr(k, self.pr())               # stores the read, as the first poll after the upgrade does
        return k

    def test_merge_batch_skips_the_row_with_the_exact_sentence(self):
        k = self.ready_unsigned()
        ready, skipped = self.d.merge_batch("commandcenter")
        self.assertEqual([r["key"] for r in ready], [])
        self.assertEqual(skipped, [{"key": k, "reason": owed_text(HEAD)}])
        self.sign(k)
        ready, skipped = self.d.merge_batch("commandcenter")
        self.assertEqual(([r["key"] for r in ready], skipped), ([k], []))

    def test_act_merge_and_slack_merge_refuse_it(self):
        k = self.ready_unsigned()
        for call in (lambda: self.d.act_merge("commandcenter", [{"key": k, "head": HEAD}], developer=True),
                     # slack_merge is _reply_ticket plus exactly this call (Slack replies need a notifier here).
                     lambda: self.d.act_merge("commandcenter", [{"key": k, "head": HEAD}], via="slack")):
            with self.assertRaises(ActionError) as e:
                asyncio.run(call())
            self.assertEqual(e.exception.status, 409)
            self.assertIn(owed_text(HEAD), str(e.exception.message))
        self.assertNotIn(f"merge:{HEAD}", self.pl.work(k)["confirmed"])

    def test_a_reader_that_raises_refuses_with_a_reason(self):
        k = self.ready_unsigned()

        def boom(project):
            raise RuntimeError("x")
        self.pl.protected_paths = boom
        _ready, skipped = self.d.merge_batch("commandcenter")
        self.assertEqual([s["key"] for s in skipped], [k])
        self.assertIn("policy profile is missing or invalid", skipped[0]["reason"])


HEAD3 = "fedcba0987654321fedcba0987654321fedcba09"
HEAD4 = "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567"


class GateHead(GateBase):
    """CC-210: securityGate.head is the newest of the latest review or carry, the latest handoff that names a head and
    ccd's last poll head change; a merge press still judges the approved head."""

    def review_at(self, k, head, verdict="APPROVE", session="cr-2"):
        """A review at `head`, which needs the user check passed at that head first (the PR's files are safe then)."""
        files, complete = self.files, self.complete
        self.files, self.complete = SAFE, True
        self.passed(k, head)
        self.files, self.complete = files, complete
        self.pl.review(k, verdict, head, "agent:reviewer", session=session, pr=self.pr(head))

    def seen(self, k):
        return (self.pl._flow(self.ts._id_of(k))["rounds"] or {}).get("headSeen")

    def test_c3_pass_at_the_old_head_poll_to_a_new_head_pass_at_the_new_head(self):
        k = self.reviewed()
        self.sign(k)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        g = self.gate(k)
        self.assertEqual((g["head"], g["signed"]), (HEAD, True))
        self.poll(k, HEAD2)
        self.assertEqual(self.status(k), "IN_REVIEW")
        g = self.gate(k)
        self.assertEqual((g["head"], g["required"], g["signed"]), (HEAD2, True, False))
        self.assertIn(h7(HEAD2), g["reason"])
        self.sign(k, head=HEAD2)
        g = self.gate(k)
        self.assertEqual((g["head"], g["signed"], g["reason"]), (HEAD2, True, None))
        self.assertEqual(self.status(k), "IN_REVIEW")           # no new APPROVE: the pass alone releases nothing

    def go(self, k, head, **over):
        bm = {"ok": True, "from": HEAD, "to": head, "base": "c" * 40, "reason": "base_merge_same_diff", "diff": "d" * 64}
        return self.pl.sync_pr(k, dict(self.pr(head), baseMerge=bm, **over))

    def test_base_merge_hold_shows_h1_unsigned_then_the_carry_signs_it_from_the_h0_pass(self):
        # Review cycle 1: a held base merge (red CI) must show the new head as unsigned, and the carry that follows
        # must make the same head signed through the H0 pass, with no new sign-off row.
        k = self.reviewed()
        self.sign(k, HEAD)
        self.poll(k)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.go(k, HEAD2, ciGreen=False)
        self.assertEqual(self.kinds(k, "pipeline.review_carried"), [])
        g = self.gate(k)
        self.assertEqual((g["head"], g["required"], g["signed"]), (HEAD2, True, False))
        self.assertIn(h7(HEAD2), g["reason"])
        self.go(k, HEAD2)
        self.assertEqual(len(self.kinds(k, "pipeline.review_carried")), 1)
        g = self.gate(k)
        self.assertEqual((g["head"], g["signed"], g["reason"]), (HEAD2, True, None))

    def test_a_handoff_naming_h0_before_the_carry_leaves_the_gate_at_h1_and_the_h0_pass_counts(self):
        # The handoff names the reviewed head, which is older than the carry head: the newest by time wins, so the gate
        # stays at H1 and the carried H0 pass counts there.
        k = self.reviewed()
        self.sign(k, HEAD)
        self.poll(k)
        handoff_as(self.pl, k, {"done": "pushed", "head": HEAD}, "agent:implementer")
        self.go(k, HEAD2)
        self.assertEqual(len(self.kinds(k, "pipeline.review_carried")), 1)
        g = self.gate(k)
        self.assertEqual((g["head"], g["signed"], g["reason"]), (HEAD2, True, None))

    def test_a_review_at_a_newer_head_than_the_stored_poll_shows_the_review_head(self):
        k = self.reviewed()
        self.poll(k, HEAD2)
        self.review_at(k, HEAD3)
        self.assertEqual(self.gate(k)["head"], HEAD3)

    def test_a_handoff_head_shows_at_once_and_a_later_poll_wins_over_it(self):
        k = self.reviewed()
        self.poll(k, HEAD2)
        handoff_as(self.pl, k, {"done": "pushed", "head": HEAD3}, "agent:implementer")
        self.assertEqual(self.gate(k)["head"], HEAD3)
        self.poll(k, HEAD4)
        self.assertEqual(self.gate(k)["head"], HEAD4)

    def test_a_handoff_without_a_head_changes_nothing_and_one_before_the_review_is_ignored(self):
        k = self.reviewed()
        handoff_as(self.pl, k, {"done": "no head here"}, "agent:implementer")
        self.assertEqual(self.gate(k)["head"], HEAD)
        k2 = self.approved(project="commandcenter")
        self.in_review(k2)
        handoff_as(self.pl, k2, {"done": "pushed", "head": HEAD2}, "agent:implementer")
        self.files, self.complete = SAFE, True
        self.passed(k2, HEAD)
        self.files, self.complete = HIT, True
        self.pl.review(k2, "APPROVE", HEAD, "agent:reviewer", session="cr-1", pr=self.pr(HEAD))
        self.assertEqual(self.gate(k2)["head"], HEAD)

    def test_a_handoff_head_the_poll_has_not_read_holds_as_unread(self):
        k = self.reviewed()
        handoff_as(self.pl, k, {"done": "pushed", "head": HEAD2}, "agent:implementer")
        g = self.gate(k)
        self.assertEqual((g["head"], g["required"], g["signed"], g["reason"]), (HEAD2, True, False, unread_text(HEAD2)))

    def test_a_poll_head_left_from_before_a_rework_never_beats_the_next_review(self):
        k = self.reviewed()
        self.poll(k, HEAD2)
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-3", pr=self.pr(HEAD))
        handoff_as(self.pl, k, {"done": "fixed", "head": HEAD3}, "agent:implementer")
        self.review_at(k, HEAD3, session="cr-4")
        self.assertEqual(self.gate(k)["head"], HEAD3)

    def test_a_poll_for_another_pr_or_outside_review_does_not_move_the_gate(self):
        k = self.reviewed()
        other = dict(self.pr(HEAD2), ref="JayDalool/CommandCenter#2")
        self.pl.sync_pr(k, other)
        self.assertIsNone(self.seen(k))
        self.assertEqual(self.gate(k)["head"], HEAD)
        self.poll(k, HEAD2)
        self.ts.update(k, {"status": "BLOCKED"}, "system:automation", trigger="x")
        self.assertEqual(self.gate(k)["head"], HEAD)

    def test_a_project_without_protected_paths_shows_the_polled_head_not_required(self):
        k = self.reviewed()
        self.pl.protected_paths = lambda project: []
        self.poll(k, HEAD2)
        g = self.gate(k)
        self.assertEqual((g["head"], g["required"]), (HEAD2, False))

    def test_head_seen_is_written_on_a_change_only_and_again_after_an_older_review(self):
        k = self.reviewed()
        self.poll(k, HEAD2)
        first = self.seen(k)
        self.assertEqual((first["head"], first["ref"]), (HEAD2, self.ref))
        self.poll(k, HEAD2)
        self.assertEqual(self.seen(k), first)                    # same head and ref: no new write
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-5", pr=self.pr(HEAD))
        self.assertEqual(self.gate(k)["head"], HEAD)             # the review is newer than the poll
        self.poll(k, HEAD2)                                      # the push the review missed is seen again
        again = self.seen(k)
        self.assertGreater(again["at"], first["at"])
        self.assertEqual(self.gate(k)["head"], HEAD2)
        self.poll(k, HEAD2)
        self.assertEqual(self.seen(k), again)                    # once more, not on every poll

    def test_a_review_head_with_no_review_event_does_not_raise_and_a_newer_head_wins(self):
        k = self.approved(project="commandcenter")
        self.in_review(k)
        # A legacy row: a review head on the work record and no review event behind it.
        self.ts.db.execute("UPDATE ticket_work SET review_head=?, review_verdict='APPROVE' WHERE ticket_id=?",
                           (HEAD, self.ts._id_of(k)))
        self.assertEqual(self.gate(k)["head"], HEAD)
        self.poll(k, HEAD2)
        self.assertEqual(self.gate(k)["head"], HEAD2)


class GateHeadMerge(Merge):
    """c2: the merge presses judge the approved head, never the gate head (CC-210)."""

    def test_c2a_a_pass_at_a_newer_head_does_not_release_the_row_unsigned_at_its_approved_head(self):
        k = self.ready_unsigned()
        self.sign(k, head=HEAD2)
        handoff_as(self.pl, k, {"done": "pushed", "head": HEAD2}, "agent:implementer")
        w = self.pl.work(k)
        self.assertEqual((w["securityGate"]["head"], w["securityGate"]["signed"]), (HEAD2, True))
        self.assertEqual(self.d._merge_hold(self.ts.get(k), w), owed_text(HEAD))
        _ready, skipped = self.d.merge_batch("commandcenter")
        self.assertEqual(skipped, [{"key": k, "reason": owed_text(HEAD)}])
        # c2d: both presses refuse it, and no merge confirmation is written.
        for kw in ({"developer": True}, {"via": "slack"}):
            with self.assertRaises(ActionError) as e:
                asyncio.run(self.d.act_merge("commandcenter", [{"key": k, "head": HEAD}], **kw))
            self.assertEqual(e.exception.status, 409)
            self.assertIn(owed_text(HEAD), str(e.exception.message))
        self.assertNotIn(f"merge:{HEAD}", self.pl.work(k)["confirmed"])

    def test_c2b_a_pass_at_the_approved_head_holds_nothing_while_a_newer_head_is_unsigned(self):
        k = self.ready_unsigned()
        self.sign(k, head=HEAD)
        handoff_as(self.pl, k, {"done": "pushed", "head": HEAD2}, "agent:implementer")
        w = self.pl.work(k)
        self.assertEqual((w["securityGate"]["head"], w["securityGate"]["signed"]), (HEAD2, False))
        self.assertIsNone(self.d._merge_hold(self.ts.get(k), w))

    def test_c2c_a_fail_at_the_approved_head_holds_despite_a_pass_at_a_newer_head(self):
        k = self.ready_unsigned()
        self.sign(k, head=HEAD, result="fail")
        self.sign(k, head=HEAD2, result="pass")
        handoff_as(self.pl, k, {"done": "pushed", "head": HEAD2}, "agent:implementer")
        w = self.pl.work(k)
        self.assertEqual(self.d._merge_hold(self.ts.get(k), w),
                         f"the security sign-off at {h7(HEAD)} is a fail: the developer fixes it and the security "
                         f"engineer signs off again at the new head")


class Wiring(unittest.TestCase):
    def test_the_daemon_reads_the_profiles_protected_list(self):
        d = Daemon(cfg(), Store(":memory:"), None, tasks=TaskStore(":memory:", PROJECTS))
        self.addCleanup(d.store.close)
        got = d.pipeline.protected_paths("commandcenter")
        self.assertIn("server/ccd/**", got)
        self.assertEqual(got, d.policy.profile("commandcenter")["target"]["self_protection"]["require_jay_for_paths"])
        self.assertEqual(d.pipeline.protected_paths("samvision"), [])

    def test_a_missing_invalid_or_odd_value_is_unknown(self):
        class P:
            def __init__(self, prof):
                self.prof = prof

            def profile(self, key):
                return self.prof
        for prof in (None, {"target": {"self_protection": {"require_jay_for_paths": "server/ccd/**"}}},
                     {"target": {"self_protection": {"require_jay_for_paths": ["ok", 3]}}},
                     {"target": "x"}, {"target": {"self_protection": []}}):
            with self.subTest(prof=prof):
                d = Daemon(cfg(), Store(":memory:"), None, tasks=TaskStore(":memory:", PROJECTS), policy=P(prof))
                self.addCleanup(d.store.close)
                self.assertIsNone(d.pipeline.protected_paths("commandcenter"))
        # A profile with no self_protection at all lists nothing: unaffected.
        d = Daemon(cfg(), Store(":memory:"), None, tasks=TaskStore(":memory:", PROJECTS), policy=P({"target": {}}))
        self.addCleanup(d.store.close)
        self.assertEqual(d.pipeline.protected_paths("samvision"), [])

    def test_the_cli_sends_head_and_result_and_the_route_table_is_unchanged(self):
        _m, _p, body, _a = pipeline_cli.build(["evidence", "CC-9", "--role", "security-engineer", "--kind", "note",
                                               "--ref", "security-signoff", "--note", "scope", "--session", "sec-1",
                                               "--head", HEAD, "--result", "pass"])
        self.assertEqual((body["head"], body["result"]), (HEAD, "pass"))
        _m, _p, body, _a = pipeline_cli.build(["evidence", "CC-9", "--role", "verifier", "--kind", "screenshot",
                                               "--ref", "a.png"])
        self.assertNotIn("head", body)
        self.assertNotIn("result", body)
        json.dumps(body)


if __name__ == "__main__":
    unittest.main()
