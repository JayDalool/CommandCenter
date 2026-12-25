"""CC-192: a new PR head that is only a merge of the base into the reviewed head keeps the user check and the code
approval (FLOW.md, the third rule), once CI is green on it. Every other new head drops them as before."""
import json
import os
import tempfile
import time
import unittest

from ccd import registry
from ccd.config import task_projects
from ccd.daemon import Daemon
from ccd.store import Store
from ccd.tasks import TaskStore

from .helpers import cfg, new_db
from .test_auto_merge import DOCS_ONLY, PLAN, REPO, FakeGh, checked
from .test_user_check_gate import Gate
from .test_flow import HEAD, HEAD2

B1 = "c" * 40
DIGEST = "d" * 64


def fact(h0=HEAD, h1=HEAD2, **over):
    out = {"ok": True, "from": h0, "to": h1, "base": B1, "reason": "base_merge_same_diff", "diff": DIGEST}
    out.update(over)
    return out


class Carry(Gate):
    """The pipeline half: sync_pr is handed the fact the daemon proved."""

    def poll_bm(self, k, bm, head=HEAD2, **over):
        return self.pl.sync_pr(k, dict(self.pr(head), baseMerge=bm, **over))

    def carried(self, k):
        return self.kinds(k, "pipeline.review_carried")

    def test_a_clean_base_merge_carries_everything_bound_to_the_old_head(self):
        k = self.ready()
        self.assertTrue(self.merge_ok(k))
        self.poll_bm(k, fact())
        w = self.pl.work(k)
        self.assertEqual((w["review"]["head"], w["review"]["verdict"]), (HEAD2, "APPROVE"))
        self.assertEqual((w["userCheck"]["head"], w["userCheck"]["carriedFrom"], w["userCheck"]["result"]), (HEAD2, HEAD, "pass"))
        self.assertTrue(all(c["head"] == HEAD2 for c in w["criteria"]), w["criteria"])
        t = self.ts.get(k)
        self.assertIsNone(self.pl._owed(self.ts._id_of(k), t, head=HEAD2))
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(w["gate"], "merge", "a new merge gate for Jay at the new head")
        self.assertFalse(self.merge_ok(k), "Jay's merge OK for the old head never carries")
        self.assertEqual(len(self.carried(k)), 1)
        self.assertEqual(self.kinds(k, "pipeline.review_stale"), [])
        self.assertEqual(self.kinds(k, "pipeline.user_check_stale"), [])

    def test_the_audit_event_names_both_heads_and_the_reason(self):
        k = self.ready()
        self.poll_bm(k, fact())
        e = self.carried(k)[0]
        self.assertEqual({x: e["data"][x] for x in ("from", "to", "base", "reason", "diff")},
                         {"from": HEAD, "to": HEAD2, "base": B1, "reason": "base_merge_same_diff", "diff": DIGEST})
        self.assertIn(HEAD[:7], e["text"] if "text" in e else e["trigger"])
        self.assertIn(HEAD2[:7], e["text"] if "text" in e else e["trigger"])
        self.assertEqual(sorted(e["data"]["records"]), ["approval", "user_check"])

    def test_a_second_poll_of_the_same_head_writes_nothing_more(self):
        k = self.ready()
        self.poll_bm(k, fact())
        before = len(self.ts.get(k)["timeline"])
        self.poll_bm(k, fact())
        self.assertEqual(len(self.carried(k)), 1)
        self.assertEqual(len(self.ts.get(k)["timeline"]), before)

    def test_a_conflict_edit_drops_as_today_and_says_why(self):
        k = self.ready()
        self.poll_bm(k, fact(ok=False, reason="PR diff changed", diff=None))
        self.assert_dropped(k, check=False)
        self.assertIsNone(self.pl.work(k)["userCheck"])
        self.assertEqual(self.carried(k), [])
        self.assertIn("PR diff changed", self.kinds(k, "pipeline.user_check_stale")[0]["trigger"])

    def test_no_fact_at_all_drops_as_today(self):
        k = self.ready()
        self.poll(k, HEAD2)
        self.assert_dropped(k, check=False)
        self.assertEqual(self.carried(k), [])

    def test_a_fact_for_other_heads_is_ignored(self):
        k = self.ready()
        self.poll_bm(k, fact(h0="1" * 40))                       # not the head the records are bound to
        self.assert_dropped(k, check=False)
        k2 = self.ready()
        self.poll_bm(k2, fact(h1="2" * 40))                      # not the head this poll is for
        self.assert_dropped(k2, check=False)
        self.poll_bm(self.ready(), fact(base=None, ok="yes"))    # not literally true
        self.assertEqual(self.carried(k) + self.carried(k2), [])

    def test_red_ci_holds_without_carrying_and_keeps_the_records(self):
        k = self.ready()
        self.poll_bm(k, fact(), ciGreen=False)
        w = self.pl.work(k)
        self.assertEqual(self.status(k), "IN_REVIEW")
        self.assertEqual((w["review"]["verdict"], w["review"]["head"]), ("APPROVE", HEAD), "the approval is kept at the old head")
        self.assertEqual(w["userCheck"]["head"], HEAD)
        self.assertFalse(self.merge_ok(k))
        self.assertNotEqual(w["gate"], "merge")
        self.assertEqual(self.carried(k), [])
        self.assertEqual(len(self.kinds(k, "pipeline.not_ready")), 1)
        self.assertIn("base merge", self.kinds(k, "pipeline.not_ready")[0]["trigger"])
        n = len(self.ts.get(k)["timeline"])
        self.poll_bm(k, fact(), ciGreen=False)
        self.assertEqual(len(self.ts.get(k)["timeline"]), n, "a second red poll writes nothing")
        self.poll_bm(k, fact())                                  # green now
        self.assertEqual(len(self.carried(k)), 1)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD2)

    def board_stage(self, k):
        t = self.ts.get(k)
        return self.pl.list_marks(t, self.pl.compact([t["id"]])[t["id"]])["stage"]

    def test_cc198_a_held_old_pass_does_not_show_the_new_head_as_checked(self):
        # CC-198 c1/c3: the hold keeps the pass at the old head on purpose, but the view must not call it done at
        # the new head the poll just stored.
        k = self.ready()
        before = self.pl.work(k)
        self.poll_bm(k, fact(), ciGreen=False)
        w = self.pl.work(k)
        fl = w["flow"]
        st = {x["stage"]: x["state"] for x in fl["stages"]}
        self.assertEqual((fl["stage"], st["userCheck"], st["codeReview"]), ("userCheck", "active", "todo"))
        self.assertIsNone(fl["holder"], "the reviewer who passed the old head does not hold the new one")
        self.assertEqual(fl["waitingOn"], "reviewer")
        self.assertEqual(self.board_stage(k), "userCheck")
        self.assertEqual(self.status(k), "IN_REVIEW")
        # Recording does not change: the pass and the approval stay at the old head, nothing is marked stale.
        self.assertEqual((w["userCheck"]["head"], w["review"]["verdict"], w["review"]["head"]),
                         (HEAD, "APPROVE", HEAD))
        self.assertEqual(w["userCheck"], before["userCheck"])
        self.assertEqual(self.kinds(k, "pipeline.user_check_stale"), [])

    def test_cc198_green_ci_after_the_hold_carries_and_the_check_is_done(self):
        k = self.ready()
        self.poll_bm(k, fact(), ciGreen=False)
        self.poll_bm(k, fact())
        fl = self.pl.work(k)["flow"]
        st = {x["stage"]: x["state"] for x in fl["stages"]}
        self.assertEqual(st["userCheck"], "done")
        self.assertNotEqual(fl["stage"], "userCheck")
        self.assertNotEqual(self.board_stage(k), "userCheck")

    def test_cc198_no_surface_read_or_another_prs_read_behaves_as_before(self):
        k = self.ready()
        self.poll_bm(k, fact(), ciGreen=False)
        tid = self.ts._id_of(k)
        rounds = self.pl._flow(tid)["rounds"]
        for label, surface in (("none", None), ("other PR", dict(rounds["surface"], ref="JayDalool/SamVisionAI#9"))):
            self.pl._flow_set(tid, time.time(), rounds=dict(rounds, surface=surface))
            self.assertNotEqual(self.pl.work(k)["flow"]["stage"], "userCheck", label)
            self.assertNotEqual(self.board_stage(k), "userCheck", label)

    def test_no_checks_and_a_draft_wait_for_green_instead_of_dropping(self):
        for over in ({"ciNone": True}, {"draft": True}):
            k = self.ready()
            self.poll_bm(k, fact(), **over)
            w = self.pl.work(k)
            self.assertEqual(self.carried(k), [], over)
            self.assertEqual(w["review"]["verdict"], "APPROVE", over)
            self.assertEqual(w["userCheck"]["head"], HEAD, over)
            self.assertEqual(self.kinds(k, "pipeline.review_stale"), [], over)
            self.assertEqual(self.kinds(k, "pipeline.user_check_stale"), [], over)
            self.poll_bm(k, fact())
            self.assertEqual(len(self.carried(k)), 1, over)

    def test_a_later_head_after_a_hold_drops_as_today(self):
        k = self.ready()
        self.poll_bm(k, fact(), ciGreen=False)
        h3 = "3" * 40
        self.poll_bm(k, fact(h0=HEAD, h1=h3, ok=False, reason="first parent is not the reviewed head"), head=h3)
        self.assertEqual(self.carried(k), [])
        self.assertIsNone(self.pl.work(k)["userCheck"])

    def test_an_approval_that_went_through_verifying_does_not_carry(self):
        k = self.ready()
        self.row_at(k, "IN_REVIEW")
        self.poll_bm(k, fact())
        self.assertEqual(self.carried(k), [])
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD)

    def test_an_approval_older_than_a_scope_edit_does_not_carry(self):
        k = self.ready()
        self.ts._audit(self.ts._id_of(k), "agent:coordinator", "pipeline.intake", data={}, at=time.time() + 5)
        self.poll_bm(k, fact())
        self.assertEqual(self.carried(k), [])
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD)

    def test_a_user_check_owed_for_another_reason_does_not_carry(self):
        k = self.ready()
        tid = self.ts._id_of(k)
        uc = self.pl.work(k)["userCheck"]
        self.pl._flow_set(tid, time.time(), user_check=dict(uc, scope="not-the-digest"))
        self.poll_bm(k, fact())
        self.assertEqual(self.carried(k), [])
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD)

    def test_a_user_check_owed_for_criteria_or_proof_does_not_carry(self):
        for label, change in (("proof", lambda uc, crit: (dict(uc, proof=None), crit)),
                              ("criteria", lambda uc, crit: (uc, [dict(c, state="open") for c in crit]))):
            k = self.ready()
            tid = self.ts._id_of(k)
            f = self.pl._flow(tid)
            uc, crit = change(f["userCheck"], f["criteria"])
            self.pl._flow_set(tid, time.time(), user_check=uc, criteria=crit)
            self.poll_bm(k, fact())
            self.assertEqual(self.carried(k), [], label)
            self.assertEqual(self.pl.work(k)["review"]["head"], HEAD, label)

    def test_after_a_carry_verifying_and_a_scope_edit_stop_the_next_carry(self):
        # The carry writes no pipeline.review, so _spent and _approval_predates_scope still measure from the real one.
        k = self.ready()
        self.poll_bm(k, fact())
        self.assertEqual(len(self.carried(k)), 1)
        h3 = "3" * 40
        self.row_at(k, "IN_REVIEW")
        self.poll_bm(k, fact(h0=HEAD2, h1=h3), head=h3)
        self.assertEqual(len(self.carried(k)), 1, "went through Verifying: no second carry")
        k2 = self.ready()
        self.poll_bm(k2, fact())
        self.ts._audit(self.ts._id_of(k2), "agent:coordinator", "pipeline.intake", data={}, at=time.time() + 5)
        self.poll_bm(k2, fact(h0=HEAD2, h1=h3), head=h3)
        self.assertEqual(len(self.carried(k2)), 1, "older than a scope edit: no second carry")

    def test_a_request_for_changes_and_a_failed_check_are_left_alone(self):
        k = self.approved()
        self.in_review(k)
        self.pl.review(k, "REQUEST_CHANGES", HEAD, "agent:reviewer", session="cr-1", pr=self.pr(), findings=[])
        self.poll_bm(k, fact())
        self.assertEqual(self.carried(k), [])
        self.assertEqual(self.pl.work(k)["review"]["verdict"], "REQUEST_CHANGES")

    def test_a_pr_that_is_not_the_reviewed_one_changes_nothing(self):
        k = self.ready()
        other = dict(self.pr(HEAD2), ref="JayDalool/SamVisionAI#9", baseMerge=fact())
        self.pl.sync_pr(k, other)
        self.assertEqual(self.carried(k), [])
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD)

    def test_the_history_shows_a_neutral_note(self):
        k = self.ready()
        self.poll_bm(k, fact())
        notes = [h.get("note", "") for h in self.pl.work(k)["handoffs"]]
        self.assertTrue(any("carried" in n for n in notes), notes)


class DaemonBase(unittest.IsolatedAsyncioTestCase):
    """The daemon half: GitHub's answers come from a stubbed gh, ccd's own reads decide."""

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bm-")
        self.config = cfg(auto_merge=True, task_projects=[{"key": "commandcenter"}, {"key": "zaylolabs"}])
        self.store = Store(new_db())
        self.tickets = TaskStore(os.path.join(self.tmp, "tasks.db"), task_projects(self.config))
        self.gh = BaseMergeGh()
        self.daemon = Daemon(dict(self.config), self.store, None, tasks=self.tickets, gh_cli=self.gh)
        self.daemon.auto_merge_stop = os.path.join(self.tmp, "stop")
        if not any(p["key"] == "commandcenter" for p in self.daemon.cfg["projects"]):
            self.daemon.cfg["projects"].append({"key": "commandcenter", "repo": REPO})
        self.pl = self.daemon.pipeline

    async def asyncTearDown(self):
        self.store.close()

    def ticket(self, check=True):
        t, _ = self.tickets.create("commandcenter", "Add tests")
        k = t["key"]
        ref = f"{registry.github_of('commandcenter')}#7"
        from .helpers import legacy_plan
        with legacy_plan():     # CC-191: an unsized ticket's plan is refused without the legacy hook
            self.pl.plan(k, PLAN, "agent:planner")
        if self.pl.work(k)["gate"] == "plan":
            self.pl.confirm(k, "plan", "jay")
        from .helpers import legacy_start
        with legacy_start():
            self.pl.start(k, f"{k}-tests", f"/srv/server/worktrees/x/{k}", "agent:coordinator")
        self.tickets.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #7 is open")
        self.tickets.link(k, "github", "pr", ref, None, "x", "system:automation")
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1",
                       pr=dict(DOCS_ONLY, ref=ref, head=HEAD, ciGreen=True, ciNone=False, draft=False))
        if check:
            checked(self.pl, k, head=HEAD)
        else:
            self.pl._flow_set(self.tickets._id_of(k), time.time(), size="small")
        return k

    def poll(self, head=HEAD2, ci="SUCCESS", seen=None):
        rollup = [{"state": ci}] if ci else []
        pr = {"number": 7, "title": "Add tests", "headRefName": "cc-7", "headRefOid": head, "baseRefName": "main",
              "statusCheckRollup": rollup, "isDraft": False, "reviewDecision": None, "files": DOCS_ONLY["files"],
              "filesComplete": True}
        self.daemon.gh["commandcenter"] = {"data": {"prs": [pr], "merged": [], "issues": [], "closed": [], "ci": []},
                                           "asOf": seen or time.time() + 1 + len(self.gh.calls) / 1000, "error": None}

    async def cycle(self, **kw):
        self.poll(**kw)
        await self.daemon._base_merge_facts()
        self.daemon._ticket_automation()
        self.daemon._auto_seen.clear()

    def carried_events(self):
        return [e for e in self.store.since(0) if e["kind"] == "task.pipeline"
                and (e.get("data") or {}).get("kind") == "pipeline.review_carried"]


class BaseMergeGh(FakeGh):
    """gh api answers for repos/R/commits/H1 and repos/R/compare/...; a plain `pr view` is not used here."""
    DIFF0 = "diff --git a/docs/API.md b/docs/API.md\nindex 1..2 100644\n--- a/docs/API.md\n+++ b/docs/API.md\n@@ -1,2 +1,3 @@\n a\n+b\n"

    def __init__(self):
        super().__init__()
        self.parents = [HEAD, B1]
        self.status = "ahead"
        self.d1 = self.DIFF0.replace("@@ -1,2 +1,3 @@", "@@ -9,2 +9,3 @@")
        self.d0 = self.DIFF0
        self.fail = False
        self.added = self.basech = "diff --git a/lib.py b/lib.py\n--- a/lib.py\n+++ b/lib.py\n@@ -1 +1 @@\n-o\n+n\n"

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] != ["gh", "api"]:
            return 1, "", "unexpected gh call"
        if self.fail:
            return 1, "", "gh: down"
        path = next(a for a in args if a.startswith("repos/"))
        if "/commits/" in path:
            return 0, json.dumps(self.parents), ""
        if path.endswith("...main"):
            return 0, self.status + "\n", ""
        left, _, right = path.split("/compare/")[-1].partition("...")
        if left == HEAD:                       # what the merge adds to H0, and what the base changed: the same here
            return 0, self.added if right == HEAD2 else self.basech, ""
        return 0, self.d0 if right == HEAD else self.d1, ""


class Daemon192(DaemonBase):
    async def test_a_clean_base_merge_carries_on_the_first_poll(self):
        k = self.ticket()
        await self.cycle()
        w = self.pl.work(k)
        self.assertEqual((w["review"]["head"], w["userCheck"]["head"]), (HEAD2, HEAD2))
        self.assertEqual(self.tickets.get(k)["status"], "READY_TO_MERGE")
        self.assertEqual(len(self.carried_events()), 1, "one task.pipeline event in HQ")
        self.assertIn(HEAD2[:7], self.carried_events()[0]["text"])
        sections = [e for e in self.tickets.get(k)["timeline"] if e["kind"] == "pipeline.review_carried"]
        self.assertEqual(len(sections), 1)
        d = sections[0]["data"]     # the full record is on the ticket; HQ's feed carries the kind and the text
        self.assertEqual((d["from"], d["to"], d["baseBranch"], d["reason"]), (HEAD, HEAD2, "main", "base_merge_same_diff"))
        from ccd import records
        self.assertEqual(records._SECTION["pipeline.review_carried"], "Review")
        from ccd import hq
        self.assertIn("pipeline.review_carried", hq.PIPELINE_HIGHLIGHTS)

    async def test_a_small_ticket_with_no_user_check_carries_its_approval(self):
        # Code review of d02c6b9: the new head's file read made _owed(head=H0) put a check on a route with none.
        k = self.ticket(check=False)
        self.assertIsNone(self.pl.work(k)["userCheck"])
        await self.cycle()
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD2)
        self.assertEqual(self.carried_events()[0]["ref"], k)
        self.assertEqual(self.tickets.get(k)["status"], "READY_TO_MERGE")

    async def test_a_cr_hidden_index_line_in_a_hunk_body_does_not_carry_through_the_real_runner(self):
        # Security review of f97f797: gh read in text mode turned "line\rindex x" into two lines and normalize() dropped
        # the "index" one, so a merge could add code to a PR line and still match. A fake gh that writes real bytes
        # goes through ccd's own runner (the daemon built without an injected gh_cli).
        import stat
        import sys
        from unittest import mock
        gh_dir = tempfile.mkdtemp(prefix="fakegh-")
        d0 = BaseMergeGh.DIFF0
        d1 = d0.replace("+b\n", "+b\rindex 9..9\n")        # the added line now holds hidden bytes
        script = f"""#!{sys.executable}
import sys
a = sys.argv[1:]
path = [x for x in a if x.startswith("repos/")][0]
out = sys.stdout.buffer
if "/commits/" in path:
    out.write(b'["{HEAD}", "{B1}"]')
elif path.endswith("...main"):
    out.write(b"ahead\\n")
elif path.split("/compare/")[-1].startswith("{HEAD}..."):
    out.write(b"diff --git a/lib.py b/lib.py\\n--- a/lib.py\\n+++ b/lib.py\\n@@ -1 +1 @@\\n-o\\n+n\\n")
elif path.endswith("...{HEAD}"):
    out.write({d0.encode()!r})
else:
    out.write({d1.encode()!r})
"""
        gh = os.path.join(gh_dir, "gh")
        with open(gh, "w") as fh:
            fh.write(script)
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IXUSR)
        k = self.ticket()
        d = Daemon(dict(self.config), self.store, None, tasks=self.tickets)     # the real runner, as in production
        d.gh = self.daemon.gh
        d.cfg["projects"] = self.daemon.cfg["projects"]
        with mock.patch.dict(os.environ, {"PATH": gh_dir + os.pathsep + os.environ["PATH"]}):
            self.daemon = d
            self.pl = d.pipeline
            await self.cycle()
        self.assertEqual(self.carried_events(), [])
        self.assertIsNone(self.pl.work(k)["review"]["verdict"])
        fact = next(iter(d._bm_cache.values()))
        self.assertEqual(fact["reason"], "carriage return in the diff")

    async def test_the_result_is_cached_per_head_pair(self):
        self.ticket()
        await self.cycle()
        n = len(self.gh.calls)
        self.assertGreaterEqual(n, 6)
        await self.cycle()
        await self.cycle()
        self.assertEqual(len(self.gh.calls), n, "no new gh call for the same (repo, head, head)")

    async def test_a_conflict_edit_in_the_merge_drops(self):
        k = self.ticket()
        self.gh.d1 = self.gh.d0.replace("+b", "+B")
        await self.cycle()
        w = self.pl.work(k)
        self.assertEqual((w["review"]["verdict"], w["userCheck"]), (None, None))
        self.assertEqual(self.carried_events(), [])

    async def test_a_hidden_extra_change_drops_in_each_variant(self):
        for name, setup in {
            "extra hunk in the merge commit": lambda g: setattr(g, "d1", g.d1 + "@@ -50,1 +60,2 @@\n a\n+b\n"),
            "extra commit before the merge": lambda g: setattr(g, "parents", ["e" * 40, B1]),
            "merge of a non-base branch": lambda g: setattr(g, "status", "diverged"),
        }.items():
            with self.subTest(name):
                self.gh.__init__()
                self.daemon._bm_cache.clear()
                k = self.ticket()
                setup(self.gh)
                await self.cycle()
                self.assertIsNone(self.pl.work(k)["review"]["verdict"], name)
                self.tickets.update(k, {"status": "CANCELLED"}, "jay")

    async def test_a_merge_that_adds_more_than_the_base_changed_drops(self):
        k = self.ticket()
        self.gh.added = "diff --git a/api.py b/api.py\n--- a/api.py\n+++ b/api.py\n@@ -1 +1 @@\n-x\n+moved line\n"
        await self.cycle()
        self.assertIsNone(self.pl.work(k)["review"]["verdict"])
        self.assertEqual(next(iter(self.daemon._bm_cache.values()))["reason"], "merge adds more than the base")

    async def test_a_facts_error_or_timeout_is_cached_as_no_carry_and_the_board_keeps_refreshing(self):
        # The handler used to call basemerge.decide with too few arguments: a TypeError, nothing cached, every refresh
        # failed. An OSError from facts() and a read that outlives the wait must both end as a cached "no carry".
        from unittest import mock
        import time as _time
        for name, boom in (("error", mock.Mock(side_effect=OSError("gh gone"))),
                           ("timeout", lambda *a, **kw: _time.sleep(0.5))):
            with self.subTest(name):
                self.daemon._bm_cache.clear()
                k = self.ticket()
                self.daemon.BASE_MERGE_WAIT = 0.05
                with mock.patch("ccd.daemon.basemerge.facts", boom):
                    self.poll()
                    await self.daemon._base_merge_facts()          # rederive() awaits this: it must not raise
                    self.daemon._ticket_automation()
                fact = next(iter(self.daemon._bm_cache.values()))
                self.assertEqual((fact["ok"], fact["reason"]), (False, "diff unavailable"))
                self.assertEqual(self.carried_events(), [])
                self.assertIsNone(self.pl.work(k)["review"]["verdict"], "no carry: dropped as before")
                self.tickets.update(k, {"status": "CANCELLED"}, "jay")

    async def test_a_gh_error_drops_and_is_cached_too(self):
        k = self.ticket()
        self.gh.fail = True
        await self.cycle()
        self.assertIsNone(self.pl.work(k)["review"]["verdict"])
        n = len(self.gh.calls)
        self.gh.fail = False
        await self.cycle()
        self.assertEqual(len(self.gh.calls), n, "an error is cached for the pair, not retried every poll")

    async def test_red_ci_does_not_promote_and_green_later_carries(self):
        k = self.ticket()
        await self.cycle(ci="FAILURE")
        self.assertEqual(self.tickets.get(k)["status"], "IN_REVIEW")
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD)
        self.assertEqual(self.carried_events(), [])
        await self.cycle()
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD2)
        self.assertEqual(len(self.carried_events()), 1)

    async def test_no_checks_does_not_carry(self):
        k = self.ticket()
        await self.cycle(ci=None)
        self.assertEqual(self.carried_events(), [])
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD)
        self.assertEqual(self.pl.work(k)["review"]["verdict"], "APPROVE")

    async def test_three_hundred_files_do_not_carry(self):
        k = self.ticket()
        many = "".join(f"diff --git a/f{i} b/f{i}\n--- a/f{i}\n+++ b/f{i}\n@@ -1 +1 @@\n-a\n+b\n" for i in range(300))
        self.gh.d0 = self.gh.d1 = many
        await self.cycle()
        self.assertEqual(self.carried_events(), [])
        self.assertIsNone(self.pl.work(k)["review"]["verdict"])

    async def test_every_gh_call_is_a_gh_api_read_on_this_repo(self):
        self.ticket()
        await self.cycle()
        for c in self.gh.calls:
            self.assertEqual(c[:2], ["gh", "api"])
            self.assertTrue(any(a.startswith(f"repos/{REPO}/") for a in c), c)


if __name__ == "__main__":
    unittest.main()


from .test_security_gate import GateBase as SecBase, HEAD as SHEAD, HEAD2 as SHEAD2   # noqa: E402


class SecurityCarry(SecBase):
    """CC-193 x CC-192: a security pass at H0 counts at H1 only through the review_carried event, in the same poll."""

    def go(self, k, bm, head=SHEAD2):
        return self.pl.sync_pr(k, dict(self.pr(head), baseMerge=bm))

    def carried(self, k):
        return self.kinds(k, "pipeline.review_carried")

    def owed(self, k, head):
        return self.pl.security_owed(self.ts._id_of(k), self.ts.get(k), head)

    def signed_ready(self):
        k = self.reviewed()
        self.sign(k, SHEAD)
        self.poll(k, SHEAD)
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        return k

    def test_a_pass_at_the_old_head_counts_at_the_new_one_in_the_same_poll(self):
        k = self.signed_ready()
        self.go(k, fact(SHEAD, SHEAD2))
        self.assertEqual(len(self.carried(k)), 1)
        self.assertIn("security", self.carried(k)[0]["data"]["records"])
        self.assertEqual(self.pl.work(k)["review"]["head"], SHEAD2)
        self.assertTrue(self.gate(k)["signed"], self.gate(k))
        self.assertEqual(self.status(k), "READY_TO_MERGE")
        self.assertEqual([e for e in self.kinds(k, "pipeline.security_owed") if e["data"]["head"] == SHEAD2], [],
                         "no false hold for one poll")
        self.assertEqual(self.pl.work(k)["securitySignoffs"][-1]["head"], SHEAD, "the sign-off record is not rewritten")

    def test_without_a_carry_the_old_pass_does_not_count_at_the_new_head(self):
        k = self.signed_ready()
        self.go(k, fact(SHEAD, SHEAD2, ok=False, reason="PR diff changed"))
        self.assertEqual(self.carried(k), [])
        self.assertIsNotNone(self.owed(k, SHEAD2))

    def test_a_fail_never_carries_as_a_pass_and_the_latest_sign_off_wins(self):
        k = self.signed_ready()
        self.sign(k, SHEAD, result="fail")
        self.go(k, fact(SHEAD, SHEAD2))
        self.assertFalse(self.gate(k)["signed"])
        self.assertIn("fail", self.gate(k)["reason"])
        self.assertNotEqual(self.pl.work(k)["gate"], "merge", "no merge gate for an unsigned head")

    def test_a_pass_recorded_at_the_old_head_after_the_carry_does_not_count(self):
        k = self.reviewed()
        self.go(k, fact(SHEAD, SHEAD2))                  # carried with no security record at H0
        self.assertEqual(len(self.carried(k)), 1)
        self.sign(k, SHEAD)                              # a late pass for the head the carry already left
        self.assertFalse(self.gate(k)["signed"])

    def test_a_fail_at_the_old_head_after_the_carry_still_holds(self):
        # Security review: a fail recorded after the carry event must not be skipped, or the earlier pass still counts.
        k = self.signed_ready()
        self.go(k, fact(SHEAD, SHEAD2))
        self.assertTrue(self.gate(k)["signed"])
        self.sign(k, SHEAD, result="fail")
        self.assertFalse(self.gate(k)["signed"])
        self.assertIn("fail", self.owed(k, SHEAD2))

    def test_a_carry_event_from_another_actor_widens_nothing(self):
        k = self.signed_ready()
        self.ts._audit(self.ts._id_of(k), "agent:developer", "pipeline.review_carried", data={
            "from": SHEAD, "to": SHEAD2, "records": ["approval"]})
        self.assertIsNotNone(self.owed(k, SHEAD2), "a forged carry does not bring the old pass over")
        self.assertEqual(self.pl._signoff_heads(self.ts._id_of(k), SHEAD2), {SHEAD2})


# CC-211: a chain of base merges between two polls, or a first merge held on CI and a second one on top of it.
HEAD3 = "3" * 40
B2 = "d" * 40


class ChainGh(BaseMergeGh):
    """HEAD <- HEAD2 (merge of B1) <- HEAD3 (merge of B2): what the daemon reads for a two-hop chain."""

    def __init__(self):
        super().__init__()
        self.commits = {HEAD2: [HEAD, B1], HEAD3: [HEAD2, B2]}
        self.changed = set()                 # heads whose own PR diff differs from the reviewed one

    def __call__(self, args):
        self.calls.append(list(args))
        if self.fail:
            return 1, "", "gh: down"
        path = next(a for a in args if a.startswith("repos/"))
        if "/commits/" in path:
            return 0, json.dumps(self.commits.get(path.rsplit("/", 1)[-1], [HEAD])), ""
        if path.endswith("...main"):
            return 0, self.status + "\n", ""
        left, _, right = path.split("/compare/")[-1].partition("...")
        if left in (B1, B2):                 # the PR's own diff at a head, read against a base
            return 0, self.d0 if right == HEAD else (self.d1 + "x\n" if right in self.changed else self.d1), ""
        return 0, self.added, ""


class Daemon211(DaemonBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.gh = ChainGh()
        self.daemon.gh_cli = self.gh
        self.daemon.gh_raw_cli = self.gh

    def event(self, k):
        return [e for e in self.tickets.get(k)["timeline"] if e["kind"] == "pipeline.review_carried"]

    async def test_c1_a_second_merge_on_a_pending_first_one_carries_once_green(self):
        k = self.ticket()
        await self.cycle(head=HEAD2, ci="PENDING")
        self.assertEqual((self.carried_events(), self.pl.work(k)["review"]["head"]), ([], HEAD), "held, nothing moved")
        await self.cycle(head=HEAD3)
        w = self.pl.work(k)
        d = self.event(k)[0]["data"]
        self.assertEqual((len(self.event(k)), d["from"], d["to"], d["via"]), (1, HEAD, HEAD3, [HEAD2]))
        self.assertEqual((w["review"]["head"], w["userCheck"]["head"]), (HEAD3, HEAD3))
        self.assertEqual(self.tickets.get(k)["status"], "READY_TO_MERGE")
        self.assertIn("2 merges", self.carried_events()[0]["text"])

    async def test_c1_red_ci_on_the_second_merge_holds_both_records_then_green_carries(self):
        k = self.ticket()
        await self.cycle(head=HEAD2, ci="PENDING")
        await self.cycle(head=HEAD3, ci="FAILURE")
        self.assertEqual((self.carried_events(), self.pl.work(k)["review"]["head"], self.pl.work(k)["userCheck"]["head"]),
                         ([], HEAD, HEAD))
        await self.cycle(head=HEAD3)
        self.assertEqual(len(self.event(k)), 1)
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD3)

    async def test_c2_two_merges_between_polls_on_a_ready_row_carry_without_a_stale_event(self):
        k = self.ticket()
        await self.cycle(head=HEAD)
        self.tickets.update(k, {"status": "READY_TO_MERGE"}, "system:automation", trigger="ready")
        await self.cycle(head=HEAD3)
        self.assertEqual(len(self.event(k)), 1)
        self.assertEqual(self.event(k)[0]["data"]["via"], [HEAD2])
        names = [e["kind"] for e in self.tickets.get(k)["timeline"]]
        self.assertNotIn("pipeline.review_stale", names)
        self.assertNotIn("pipeline.user_check_stale", names)
        self.assertEqual(self.pl.work(k)["review"]["head"], HEAD3)

    async def test_a_hop_that_changes_the_pr_diff_drops_as_today_and_names_the_hop(self):
        k = self.ticket()
        self.gh.changed = {HEAD3}
        await self.cycle(head=HEAD3)
        self.assertEqual(self.event(k), [])
        w = self.pl.work(k)
        self.assertEqual((w["review"]["verdict"], w["userCheck"]), (None, None))
        fact = self.daemon._bm_cache[(REPO, HEAD, HEAD3)]
        self.assertEqual((fact["ok"], fact["reason"]), (False, "base merge 2 of 2: PR diff changed"))

    async def test_a_chain_that_outlives_the_wait_is_a_cached_refusal(self):
        from unittest import mock
        import time as _time
        k = self.ticket()
        calls = []

        def slow(*a, **kw):
            calls.append(a)
            _time.sleep(0.5)
        self.daemon.BASE_MERGE_WAIT = 0.05
        with mock.patch("ccd.daemon.basemerge.chain", slow):
            await self.cycle(head=HEAD3)
            await self.cycle(head=HEAD3)
        fact = self.daemon._bm_cache[(REPO, HEAD, HEAD3)]
        self.assertEqual((fact["ok"], fact["reason"]), (False, "diff unavailable"))
        self.assertEqual((len(calls), self.event(k)), (1, []), "cached: the chain is not read again")
        self.assertIsNone(self.pl.work(k)["review"]["verdict"])


class ChainSecurity(SecurityCarry):
    """CC-211: the heads a chain carry crosses all count toward the security gate at the last head."""

    def chain(self, k, via=(SHEAD2,), head=None):
        head = head or "9" * 40
        return self.go(k, dict(fact(SHEAD, head), via=list(via)), head=head)

    def test_a_pass_at_h0_counts_at_h2_in_the_same_poll_and_later(self):
        k = self.signed_ready()
        self.chain(k)
        self.assertEqual(len(self.carried(k)), 1)
        self.assertEqual(self.carried(k)[0]["data"]["via"], [SHEAD2])
        self.assertTrue(self.gate(k)["signed"], self.gate(k))
        self.assertEqual(self.pl._signoff_heads(self.ts._id_of(k), "9" * 40), {"9" * 40, SHEAD, SHEAD2})
        self.assertIsNone(self.owed(k, "9" * 40), "and on the next read")

    def test_a_fail_at_h1_before_the_carry_holds_h2(self):
        k = self.signed_ready()
        self.sign(k, SHEAD2, result="fail")
        self.chain(k)
        self.assertFalse(self.gate(k)["signed"])
        self.assertIn("fail", self.gate(k)["reason"])
        self.assertIn("fail", self.owed(k, "9" * 40))
        self.assertNotEqual(self.pl.work(k)["gate"], "merge")

    def test_a_fail_at_h1_after_the_carry_holds_and_a_late_pass_at_h1_does_not_count(self):
        k = self.signed_ready()
        self.chain(k)
        self.assertTrue(self.gate(k)["signed"])
        self.sign(k, SHEAD2, result="fail")
        self.assertFalse(self.gate(k)["signed"])
        k2 = self.reviewed()
        self.chain(k2)                                   # no sign-off anywhere when it carried
        self.sign(k2, SHEAD2)                            # a pass for a head the carry already crossed
        self.assertFalse(self.gate(k2)["signed"])

    def test_a_forged_or_malformed_via_widens_nothing(self):
        k = self.signed_ready()
        tid, h2 = self.ts._id_of(k), "9" * 40
        self.ts._audit(tid, "agent:developer", "pipeline.review_carried", data={"from": SHEAD, "to": h2, "via": [SHEAD2]})
        self.assertEqual(self.pl._signoff_heads(tid, h2), {h2})
        for via in ("x", [1], [SHEAD2, SHEAD2, SHEAD2], {"a": 1}):
            self.ts._audit(tid, "system:automation", "pipeline.review_carried", data={"from": SHEAD, "to": h2, "via": via})
            self.assertEqual(self.pl._signoff_heads(tid, h2), {h2}, via)
