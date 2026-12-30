"""ccd's auto-merge (daemon._auto_merge, Pipeline.hold_merge): the exact gh commands, the switches, the holds."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from ccd import registry
from ccd.daemon import Daemon
from ccd.config import task_projects, DEFAULTS
from ccd.store import Store
from ccd.tasks import TaskStore

from .helpers import cfg, handoff_as, legacy_plan, legacy_start, new_db
from .test_merge_policy import GREEN, HEAD, REF, f, run, view
from .test_notify import ReplyBase, need

PLAN = {"summary": "add tests", "requirements": [], "approach": "tests", "affected": [], "risk": "low",
        "tests": ["unit"], "questions": []}
REPO = "JayDalool/CommandCenter"


class FakeGh:
    """The `gh` the daemon would run. Records every argv; answers `pr view` and `pr merge`."""

    def __init__(self, pr=None):
        self.calls = []
        self.pr = pr if pr is not None else view()
        self.merge = (0, "", "")
        self.delay = 0
        self.on_view = None

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:3] == ["gh", "pr", "view"]:
            if self.delay:
                time.sleep(self.delay)
            if self.on_view:
                self.on_view()
            return 0, json.dumps(self.pr), ""
        if args[:3] == ["gh", "pr", "merge"]:
            return self.merge
        return 1, "", "unexpected gh call"

    def of(self, verb):
        return [c for c in self.calls if c[:3] == ["gh", "pr", verb]]


# CC-112: the changed files ccd read with the PR head; only a complete docs-and-tests list exempts a small ticket from
# the user check, so a ticket these tests mean to be mergeable carries one.
DOCS_ONLY = {"files": [{"path": "docs/API.md", "changeType": "MODIFIED"}], "filesComplete": True}


def size_ticket(pl, key, size):
    """Size a ticket as the lead's intake would have (its flow row), whatever stage it is in now."""
    if size is not None:
        pl._flow_set(pl.ts._id_of(key), time.time(), size=size)


def checked(pl, key, head=HEAD):
    """CC-116: record a passed user check for `key` as the user reviewer's pass would have (every criterion marked in
    that call, scope stored). A ticket whose route has a user check needs one before Jay's merge OK counts."""
    from ccd import flow
    tid = pl.ts._id_of(key)
    crit = [{"id": "c1", "text": "it works", "state": "pass", "by": "agent:user-reviewer", "at": 1.0, "head": head}]
    # CC-104: and the proof and observation a pass now carries (a stored record is all eligibility reads); a ui
    # label asks for the desktop and phone views.
    from ccd import pipeline as pipeline_mod
    ui = bool(pipeline_mod.policy(pl.ts.get(key)).get("ui"))
    proof = ([{"ref": "d.png", "kind": "screenshot", "view": "desktop", "bytes": 90, "sha256": "e" * 64},
              {"ref": "p.png", "kind": "screenshot", "view": "phone", "bytes": 80, "sha256": "f" * 64}] if ui else
             [{"ref": "out.txt", "kind": "file", "view": None, "bytes": 24, "sha256": "d" * 64}])
    pl._flow_set(tid, time.time(), criteria=crit, user_check={
        "result": "pass", "head": head, "pr": None, "scope": flow.scope_digest({"criteria": crit, "requirements": []}),
        "ui": ui, "observations": {"c1": "clicked through it and saw it work"}, "proof": proof})


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(legacy_plan())    # CC-191: the fixtures here plan unsized tickets and need them accepted
        self.tmp = tempfile.mkdtemp(prefix="am-")
        # CC-105: zaylolabs holds tickets here, or the owner-projects loop below skips it and proves nothing.
        self.config = cfg(auto_merge=True, task_projects=[{"key": "commandcenter"}, {"key": "zaylolabs"}])
        self.store = Store(new_db())
        self.tickets = TaskStore(os.path.join(self.tmp, "tasks.db"), task_projects(self.config))
        self.gh = FakeGh()
        self.daemon = self.make()

    def make(self, **over):
        d = Daemon(dict(self.config, **over), self.store, None, tasks=self.tickets, gh_cli=self.gh)
        d.auto_merge_stop = os.path.join(self.tmp, "auto-merge.stop")
        return d

    async def asyncTearDown(self):
        self.store.close()

    def ready(self, project="commandcenter", number=7, head=HEAD, cache=True, size="small", pin=False, **fields):
        """A ticket in READY_TO_MERGE: planned, started, its PR linked, an approving review recorded at `head`,
        sized `size` (CC-080: only a small ticket merges by itself)."""
        d, pl = self.daemon, self.daemon.pipeline
        t, _ = self.tickets.create(project, "Add tests", **fields)
        k = t["key"]
        repo = registry.github_of(project)
        ref = f"{repo}#{number}"
        pl.plan(k, PLAN, "agent:planner")
        if pl.work(k)["gate"] == "plan":
            pl.confirm(k, "plan", "jay")
        if pin is True:    # CC-071: the lead pinned the ticket to this PR
            pl.link(k, ref, "agent:coordinator")
        elif pin == "jay":
            pl.link(k, ref, "jay")
        elif pin == "replaced":    # CC-216: a lead's pin that a developer's pin row later replaced (pre-CC-217 data)
            pl.link(k, f"{repo}#8", "agent:coordinator")
            pl._tx(k, "agent:implementer", lambda tid, t, w, at: ({}, {}, [("pipeline.linked", "pinned", {"pr": ref})]))
        elif pin == "unknown":     # CC-216: a pin row from an actor that is not the implementer fails safe as a lead's
            pl._tx(k, "agent:somebody", lambda tid, t, w, at: ({}, {}, [("pipeline.linked", "pinned", {"pr": ref})]))
        with legacy_start():
            pl.start(k, f"{k}-tests", f"/srv/server/worktrees/x/{k}", "agent:coordinator")
        if pin in ("handoff", "lead-handoff"):    # CC-216: handoff --pr pins, after the handoff's own CC-194 checks
            handoff_as(pl, k, {"done": "PR open", "pr": ref, "head": head},
                       "agent:implementer" if pin == "handoff" else "agent:coordinator",
                       pr_seen={"state": "OPEN", "headRefOid": head, "headRefName": f"{k}-tests",
                                "title": "t", "isCrossRepository": False})
        self.tickets.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger=f"PR #{number} is open")
        self.tickets.link(k, "github", "pr", ref, None, "x", "system:automation")
        if pl._is_risky(self.tickets._id_of(k), self.tickets.get(k)):
            # CC-118: a ticket the labels make risky waits for a security pass at its head before it is Ready.
            pl.role(k, "security-engineer", "agent:security-engineer", session="sec-fixture")
            pl.evidence(k, "note", "security-signoff", "pass: fixture", "agent:security-engineer",
                        session="sec-fixture", head=head, result="pass")
        pl.review(k, "APPROVE", head, "agent:reviewer", session="review-1",
                  pr=dict(DOCS_ONLY, ref=ref, head=head, ciGreen=True, ciNone=True, draft=False))
        if cache:
            if not (d.gh.get(project) or {}).get("data"):
                d.gh[project] = {"data": {"prs": []}, "asOf": 1, "error": None}
            d.gh[project]["data"]["prs"].append({"number": number, "headRefOid": head, "statusCheckRollup": [],
                                                 "isDraft": False})
            if pin:    # CC-216: a pinned PR counts only from a poll made in this process (_ticket_prs)
                d.gh[project]["asOf"] = d.started + 1
        size_ticket(pl, k, size)
        return k

    def kinds(self, key):
        return [e["kind"] for e in self.tickets.get(key)["timeline"]]

    def events(self, kind):
        return [e for e in self.store.since(0) if e["kind"] == kind]


class Merges(Base):
    async def test_a_qualifying_pr_is_merged_with_exactly_these_arguments(self):
        k = self.ready()
        self.assertEqual((self.tickets.get(k)["status"], self.daemon.pipeline.work(k)["gate"]), ("READY_TO_MERGE", None))
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("view"), [["gh", "pr", "view", "7", "--repo", REPO, "--json",
                                               "state,isDraft,mergeable,baseRefName,headRefOid,isCrossRepository,files,"
                                               "additions,deletions,statusCheckRollup"]])
        self.assertEqual(self.gh.of("merge"), [["gh", "pr", "merge", "7", "--repo", REPO, "--merge",
                                                "--match-head-commit", HEAD]])
        self.assertEqual(len(self.gh.calls), 2)
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], None)
        merged = [e for e in self.tickets.get(k)["timeline"] if e["kind"] == "pipeline.auto_merged"]
        # CC-080: only a PR whose required checks passed merges (no checks at all is now a hold, Holds below).
        self.assertEqual([(e["actor"], e["data"]["head"], e["data"]["ci"]) for e in merged],
                         [("system:auto-merge", HEAD, "green")])
        sec = self.events("merge.auto")
        self.assertEqual([(e["source"], e["ref"]) for e in sec], [("security", k)])

    async def test_green_ci_is_said_as_green(self):
        k = self.ready()
        self.gh.pr = view(statusCheckRollup=GREEN)
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)
        text = [e["trigger"] for e in self.tickets.get(k)["timeline"] if e["kind"] == "pipeline.auto_merged"][0]
        self.assertIn("CI green", text)

    async def test_no_gh_call_ever_carries_a_dangerous_flag(self):
        self.ready()
        self.ready(number=8, head="cd" * 20)
        self.gh.merge = (1, "", "boom")
        await self.daemon._auto_merge()
        for argv in self.gh.calls:
            for bad in ("--admin", "--auto", "--squash", "--rebase", "--delete-branch", "-d", "-s", "-r"):
                self.assertNotIn(bad, argv)
        self.assertTrue(self.gh.of("merge"))

    async def test_the_second_pass_does_not_merge_again(self):
        self.ready()
        await self.daemon._auto_merge()
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)
        self.assertEqual(len(self.gh.of("view")), 1)

    async def test_already_merged_by_jay_is_left_to_the_poll(self):
        k = self.ready()
        self.gh.pr = view(state="MERGED")
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertEqual((self.daemon.pipeline.work(k)["gate"], self.tickets.get(k)["status"]), (None, "READY_TO_MERGE"))

    async def test_the_poll_still_moves_a_merged_ticket_to_verifying(self):
        k = self.ready()
        await self.daemon._auto_merge()
        self.tickets.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR #7 merged")   # what the poll does
        self.daemon._pipeline_result(*self.daemon.pipeline.merged(k, f"{REPO}#7", "f" * 40))
        self.assertEqual(self.tickets.get(k)["status"], "VERIFYING")
        self.assertIn("pipeline.merged", self.kinds(k))

    async def test_every_derive_runs_it_after_the_ticket_automation(self):
        order = []
        self.daemon._ticket_automation = lambda: order.append("automation")

        async def am():
            order.append("auto-merge")
        self.daemon._auto_merge = am
        await self.daemon.rederive()
        self.assertEqual(order, ["automation", "auto-merge"])


class Pinned(Base):
    """CC-071: a PR the lead pinned is merged by Jay, never by ccd; an unpinned merge is dropped if the ticket's PR
    changed during the awaited gh call."""
    async def test_a_pinned_ticket_is_held_and_gh_is_never_called(self):
        k = self.ready(pin=True)
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.calls, [])
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertIn("linked by hand; Jay merges it", w["gateReason"])

    async def _decided_elsewhere(self, k, change):
        self.gh.on_view = change
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertEqual(self.tickets.get(k)["status"], "READY_TO_MERGE")

    async def test_a_pin_added_while_gh_view_runs_stops_the_merge(self):
        k = self.ready()
        ref = f"{REPO}#7"
        await self._decided_elsewhere(k, lambda: self.daemon.pipeline._tx(
            k, "agent:coordinator", lambda tid, t, w, at: ({}, {}, [("pipeline.linked", "pinned", {"pr": ref})])))

    # CC-216: a developer's handoff --pr pin is judged by the low-risk policy; every lead or Jay pin stays held.
    def _linked(self, k, actor, ref=None):
        ref = ref or f"{REPO}#7"
        return lambda: self.daemon.pipeline._tx(
            k, actor, lambda tid, t, w, at: ({}, {}, [("pipeline.linked", "pinned", {"pr": ref})]))

    async def _held_without_gh(self, k):
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.calls, [])
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertIn("linked by hand; Jay merges it", w["gateReason"])

    async def test_a_developer_handoff_pin_reaches_the_low_risk_merge(self):
        k = self.ready(pin="handoff")
        self.assertEqual(self.daemon.pipeline.pin_record(k), (f"{REPO}#7", "agent:implementer", False))
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("view")), 1)
        self.assertEqual(self.gh.of("merge"), [["gh", "pr", "merge", "7", "--repo", REPO, "--merge",
                                                "--match-head-commit", HEAD]])
        merged = [e for e in self.tickets.get(k)["timeline"] if e["kind"] == "pipeline.auto_merged"]
        self.assertEqual([e["data"].get("pr") for e in merged], [f"{REPO}#7"])

    async def test_a_developer_handoff_pin_is_judged_by_the_policy(self):
        k = self.ready(pin="handoff")
        self.gh.pr = view(statusCheckRollup=[run("backend", "FAILURE"), run("web")])
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertNotIn("linked by hand", w["gateReason"])

    async def test_a_developer_pin_merge_moves_to_verifying(self):
        k = self.ready(pin="handoff")
        await self.daemon._auto_merge()
        self.tickets.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR #7 merged")
        self.daemon._pipeline_result(*self.daemon.pipeline.merged(k, f"{REPO}#7", "f" * 40, head=HEAD))
        self.assertEqual(self.tickets.get(k)["status"], "VERIFYING")
        self.assertEqual(self.daemon.pipeline.work(k)["merge"]["allowedBy"], "ccd:low-risk")

    async def test_a_lead_handoff_pin_is_still_held(self):
        k = self.ready(pin="lead-handoff")
        await self._held_without_gh(k)

    async def test_a_jay_pin_is_held(self):
        k = self.ready(pin="jay")
        await self._held_without_gh(k)

    async def test_a_developer_pin_that_replaced_a_lead_pin_is_held(self):
        k = self.ready(pin="replaced")
        self.assertEqual(self.daemon.pipeline.pin_record(k), (f"{REPO}#7", "agent:implementer", True))
        await self._held_without_gh(k)

    async def test_a_pin_row_from_an_unknown_actor_is_held(self):
        k = self.ready(pin="unknown")
        self.assertTrue(self.daemon.pipeline.pin_record(k)[2])
        await self._held_without_gh(k)

    async def test_a_lead_link_of_a_developer_pinned_pr_needs_needs_jay(self):
        # The lead's link of the PR a developer pinned writes no event (CC-217's same-PR test), so the pin stays the
        # developer's; the lead keeps Jay's merge with needs:jay.
        k = self.ready(pin="handoff")
        self.tickets.update(k, {"needs_jay": True}, "agent:coordinator")
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])

    async def test_a_lead_pin_added_while_gh_view_runs_stops_a_developer_pinned_merge(self):
        k = self.ready(pin="handoff")
        await self._decided_elsewhere(k, self._linked(k, "agent:coordinator", f"{REPO}#8"))

    async def test_a_developer_pin_added_while_gh_view_runs_stops_the_merge(self):
        k = self.ready()
        await self._decided_elsewhere(k, self._linked(k, "agent:implementer"))

    async def test_auto_merge_off_with_a_developer_pin_does_nothing(self):
        self.ready(pin="handoff")
        d = self.make(auto_merge=False)
        d.pipeline = self.daemon.pipeline
        await d._auto_merge()
        self.assertEqual(self.gh.calls, [])

    async def test_a_review_on_another_pr_while_gh_view_runs_stops_the_merge(self):
        k = self.ready()
        await self._decided_elsewhere(k, lambda: self.daemon.pipeline._tx(
            k, "agent:reviewer", lambda tid, t, w, at: ({}, {"review_pr": f"{REPO}#8"}, [])))

    async def test_a_second_link_added_while_gh_view_runs_stops_the_merge(self):
        k = self.ready()
        d = self.daemon
        d.gh["commandcenter"]["data"]["prs"].append({"number": 8, "headRefOid": "cd" * 20, "statusCheckRollup": [],
                                                     "isDraft": False})
        await self._decided_elsewhere(k, lambda: self.tickets.link(k, "github", "pr", f"{REPO}#8", None, "x", "jay"))


class Skips(Base):
    async def assertQuiet(self, k, daemon=None):
        await (daemon or self.daemon)._auto_merge()
        self.assertEqual(self.gh.calls, [])
        self.assertEqual((self.daemon.pipeline.work(k)["gate"], self.tickets.get(k)["status"]), (None, "READY_TO_MERGE"))

    async def test_config_off(self):
        d = self.make(auto_merge=False)
        self.assertFalse(d.pipeline.auto_merge)
        k = self.ready()
        self.daemon.pipeline.auto_merge = True   # the ticket is ready ungated; only the config switch is under test
        await self.assertQuiet(k, d)

    async def test_config_must_be_exactly_true(self):
        for v in (None, "true", 1, "yes"):
            d = self.make(auto_merge=v)
            self.assertFalse(d.auto_merge_on, v)
        self.assertIs(DEFAULTS["auto_merge"], False)

    async def test_the_stop_file(self):
        k = self.ready()
        open(self.daemon.auto_merge_stop, "w").close()
        await self.assertQuiet(k)
        os.remove(self.daemon.auto_merge_stop)
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)

    async def test_a_ui_label_added_while_gh_view_runs_holds_the_merge(self):
        k = self.ready()
        self.gh.on_view = lambda: self.tickets.update(k, {"labels": ["ui"]}, "jay")
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        w = self.daemon.pipeline.work(k)
        self.assertEqual((w["gate"], self.tickets.get(k)["status"]), ("merge", "READY_TO_MERGE"))
        self.assertIn("ui label", w["gateReason"])
        self.assertIn("pipeline.auto_merge_held", self.kinds(k))

    async def test_cc112_app_files_read_while_gh_view_runs_hold_the_merge(self):
        # The ticket was approved on a docs-only read; a poll then reads app code at the same head. The late guard
        # sees the route owe a user check and ccd merges nothing.
        k = self.ready()
        pl = self.daemon.pipeline
        app = {"files": [{"path": "web/app/src/App.tsx", "changeType": "MODIFIED"}], "filesComplete": True}
        self.gh.on_view = lambda: pl.sync_pr(k, dict(app, ref=REF, head=HEAD, ciGreen=True, draft=False))
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertIn("pipeline.auto_merge_held", self.kinds(k))
        self.assertIn("user check", pl.work(k)["gateReason"])

    async def test_a_needs_jay_flag_set_while_gh_view_runs_holds_the_merge(self):
        k = self.ready()
        self.gh.on_view = lambda: self.tickets.update(k, {"needs_jay": True}, "jay")
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertIn("needs Jay", w["gateReason"])

    async def test_a_scope_edit_while_gh_view_runs_merges_nothing_and_writes_no_hold(self):
        # CC-116: Jay edits the requirements (or drags the ticket to Verifying and back) while `gh pr view` runs: the
        # edit drops the approval in its own transaction, so the late re-read sees a ticket that is not ready.
        for label, edit in (("scope edit", lambda k: self.daemon.pipeline.define(k, "jay", requirements=["new"],
                                                                                 developer=True)),
                            ("hand move through Verifying", lambda k: (self.tickets.update(k, {"status": "VERIFYING"}, "jay"),
                                                                       self.tickets.update(k, {"status": "READY_TO_MERGE"},
                                                                                           "jay")))):
            with self.subTest(label):
                self.gh.calls.clear()
                k = self.ready(number=20 + len(label))
                self.gh.on_view = lambda k=k, edit=edit: edit(k)
                await self.daemon._auto_merge()
                self.assertEqual(self.gh.of("merge"), [])
                self.assertEqual(self.tickets.get(k)["status"], "IN_REVIEW")
                self.assertNotIn("pipeline.auto_merge_held", self.kinds(k))
                self.assertIsNone(self.daemon.pipeline.work(k)["review"]["verdict"])
                self.gh.on_view = None

    async def test_the_stop_file_is_checked_right_before_the_merge(self):
        k = self.ready()
        self.gh.on_view = lambda: open(self.daemon.auto_merge_stop, "w").close()   # appears while gh view runs
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("view")), 1)
        self.assertEqual(self.gh.of("merge"), [])
        self.assertEqual((self.daemon.pipeline.work(k)["gate"], self.tickets.get(k)["status"]), (None, "READY_TO_MERGE"))

    async def test_policy_owner(self):
        k = self.ready()
        with mock.patch.dict(registry.PROJECTS["commandcenter"], {"pipeline": {"merge": "owner"}}):
            await self.assertQuiet(k)
        with mock.patch.dict(registry.PROJECTS["commandcenter"], {"pipeline": {"merge": "auto"}}):
            await self.assertQuiet(k)

    async def test_owner_projects_never_reach_gh(self):
        self.assertEqual(self.daemon._auto_merge_projects(), ["commandcenter"])
        for project in ("gyst", "mfe", "gauzemate", "samvision", "zaylolabs"):
            if project not in {p["key"] for p in task_projects(self.config)}:
                continue
            k = self.ready(project)
            self.tickets.db.execute("UPDATE ticket_work SET gate=NULL WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)", (k,))
            self.assertEqual(self.tickets.get(k)["status"], "READY_TO_MERGE")
        self.ready()
        self.gh.calls.clear()
        # the commandcenter ticket merges; nothing else is looked at
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)
        self.assertTrue(all(c[5] == REPO for c in self.gh.calls))

    async def test_a_project_without_an_allowlist_is_not_a_candidate_even_if_low_risk(self):
        with mock.patch.dict(registry.PROJECTS["gyst"], {"pipeline": {"merge": "low-risk"}}):
            self.assertEqual(self.daemon._auto_merge_projects(), ["commandcenter"])

    async def test_zaylolabs_is_never_a_candidate_even_if_its_registry_value_says_low_risk(self):
        with mock.patch.dict(registry.PROJECTS["zaylolabs"], {"pipeline": {"merge": "low-risk"}}):
            self.assertEqual(self.daemon._auto_merge_projects(), ["commandcenter"])

    async def test_a_stale_head_is_skipped_without_a_gate(self):
        k = self.ready()
        self.gh.pr = view(headRefOid="cd" * 20)
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertEqual((self.daemon.pipeline.work(k)["gate"], self.tickets.get(k)["status"]), (None, "READY_TO_MERGE"))
        self.assertEqual(self.events("merge.auto"), [])

    async def test_an_open_gate_is_never_touched_or_retried(self):
        k = self.ready()
        self.daemon.pipeline.hold_merge(k, HEAD, "Jay wants to look")
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.calls, [])

    async def test_pending_ci_and_unknown_mergeability_wait_without_a_gate(self):
        k = self.ready()
        self.gh.pr = view(statusCheckRollup=[run("backend"), run("web", "", status="IN_PROGRESS")])
        await self.daemon._auto_merge()
        await self.daemon._auto_merge()      # looked at once, then left alone for a minute
        self.assertEqual((len(self.gh.of("view")), self.gh.of("merge")), (1, []))
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], None)
        self.daemon._am_next.clear()
        self.gh.pr = view()
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)

    async def test_gh_down_changes_nothing(self):
        k = self.ready()
        self.daemon.gh_cli = lambda args: (1, "", "gh: not logged in")
        await self.daemon._auto_merge()
        self.assertEqual((self.daemon.pipeline.work(k)["gate"], self.tickets.get(k)["status"]), (None, "READY_TO_MERGE"))
        self.assertEqual([e["data"].get("kind") for e in self.events("task.pipeline")][-1:], ["pipeline.auto_merge_unreadable"])


class Holds(Base):
    async def test_a_pr_that_does_not_qualify_opens_a_merge_gate_with_the_reason(self):
        k = self.ready()
        self.gh.pr = view([f("server/ccd/daemon.py"), f("server/tests/test_a.py", "ADDED")])
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertIn("server/ccd/daemon.py is never auto-merged", w["gateReason"])
        self.assertIn("auto-merge held", w["gateReason"])
        self.assertEqual(w["visibleStage"], "Needs Jay")
        self.assertEqual([n["gate"] for n in self.daemon.pipeline.needs()], ["merge"])
        self.assertIn("pipeline.auto_merge_held", self.kinds(k))
        self.assertIn("pipeline.gate_opened", self.kinds(k))
        held = [e for e in self.tickets.get(k)["timeline"] if e["kind"] == "pipeline.auto_merge_held"][0]
        self.assertEqual((held["actor"], held["data"]["head"]), ("system:auto-merge", HEAD))
        self.assertEqual(len(self.events("merge.auto")), 1)
        self.assertIn("pipeline.auto_merge_held", [e["data"].get("kind") for e in self.events("task.pipeline")
                                                    if e["severity"] == "action"])

    async def test_each_exclusion_holds(self):
        for over, pr in (({"labels": ["migration"]}, None), ({"needs_jay": True}, None),
                         ({}, view(isDraft=True)), ({}, view(mergeable="CONFLICTING")),
                         ({}, view(baseRefName="dev")), ({}, view(isCrossRepository=True)),
                         ({}, view(statusCheckRollup=[{"conclusion": "FAILURE"}])),
                         ({}, view([f("docs/API.md", "DELETED")])), ({}, view([f("docs/img/a.png", "ADDED")])),
                         ({}, view([f(f"docs/a{i}.md", "ADDED") for i in range(11)]))):
            gh = FakeGh(pr or view())
            self.gh = gh
            self.daemon = d = self.make()
            k = self.ready(**over)
            self.tickets.db.execute("UPDATE ticket_work SET gate=NULL WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)", (k,))
            await d._auto_merge()
            self.assertEqual(gh.of("merge"), [], (over, pr))
            self.assertEqual(d.pipeline.work(k)["gate"], "merge", (over, pr))

    async def test_a_failed_merge_opens_a_gate_and_is_not_retried(self):
        k = self.ready()
        self.gh.merge = (1, "", "GraphQL: Head branch was modified. Review and try the merge again.")
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertIn("auto-merge failed", w["gateReason"])
        self.assertIn("Head branch was modified", w["gateReason"])
        self.assertIn("pipeline.auto_merge_failed", self.kinds(k))
        self.assertNotIn("pipeline.auto_merged", self.kinds(k))
        for _ in range(3):
            await self.daemon._auto_merge()
        self.assertEqual((len(self.gh.of("merge")), len(self.gh.of("view"))), (1, 1))
        # Jay closes the gate: the same head is still never retried by ccd (he merges it himself)
        self.daemon.pipeline.confirm(k, "merge", "jay")
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)

    async def test_a_new_reviewed_head_is_a_new_candidate(self):
        k = self.ready()
        self.gh.merge = (1, "", "boom")
        await self.daemon._auto_merge()
        new = "ef" * 20
        pl = self.daemon.pipeline
        self.tickets.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #7 new head")
        pl.db.execute("UPDATE ticket_work SET gate=NULL WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)", (k,))
        pl.review(k, "APPROVE", new, "agent:reviewer", session="review-2",
                  pr=dict(DOCS_ONLY, ref=f"{REPO}#7", head=new, ciGreen=True, ciNone=True, draft=False))
        self.daemon.gh["commandcenter"]["data"]["prs"][0]["headRefOid"] = new
        self.gh.pr = view(headRefOid=new)
        self.gh.merge = (0, "", "")
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge")[-1][-1], new)

    async def test_hold_merge_is_exact_about_the_head_and_the_state(self):
        pl = self.daemon.pipeline
        k = self.ready()
        t, ch, ev = pl.hold_merge(k, "cd" * 20, "wrong head")
        self.assertEqual((ev, pl.work(k)["gate"]), ([], None))
        t, ch, ev = pl.hold_merge(k, HEAD, "x" * 500)
        self.assertEqual(pl.work(k)["gateReason"], "auto-merge held: " + "x" * 280)
        n = len(self.tickets.get(k)["timeline"])
        t, ch, ev = pl.hold_merge(k, HEAD, "again")          # a gate is already open: nothing new
        self.assertEqual((ev, len(self.tickets.get(k)["timeline"])), ([], n))

    async def test_a_pr_with_no_known_number_is_held(self):
        k = self.ready(cache=False)
        w = self.daemon.pipeline.work(k)
        self.tickets.db.execute("UPDATE ticket_work SET review_pr=NULL WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)", (k,))
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], "merge")
        self.assertIn("no single open PR", self.daemon.pipeline.work(k)["gateReason"])
        self.assertTrue(w)


class Loop(Base):
    async def test_the_event_loop_is_not_blocked_by_gh(self):
        self.ready()
        self.gh.delay = 0.4
        ticks = []

        async def ticker():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        t = asyncio.create_task(ticker())
        started = time.monotonic()
        await self.daemon._auto_merge()
        t.cancel()
        self.assertGreaterEqual(time.monotonic() - started, 0.4)
        self.assertGreaterEqual(len(ticks), 10)          # the loop kept running while gh slept in its thread
        self.assertEqual(len(self.gh.of("merge")), 1)

    async def test_two_passes_at_once_merge_once(self):
        self.ready()
        self.gh.delay = 0.2
        await asyncio.gather(self.daemon._auto_merge(), self.daemon._auto_merge())
        self.assertEqual(len(self.gh.of("merge")), 1)


class Startup(Base):
    async def test_the_enabled_state_is_a_security_event(self):
        self.daemon._log_merge_policy()
        ev = self.events("merge.policy")
        self.assertEqual([(e["source"], e["data"]["status"]) for e in ev], [("security", "enabled")])
        self.assertIn("auto-merge ON", ev[0]["text"])
        self.assertIn("commandcenter", ev[0]["text"])
        off = self.make(auto_merge=False)
        off._log_merge_policy()
        last = self.events("merge.policy")[-1]
        self.assertEqual(last["data"]["status"], "disabled")
        self.assertIn("auto-merge OFF", last["text"])
        open(off.auto_merge_stop, "w").close()
        off._log_merge_policy()
        self.assertIn("stop file present", self.events("merge.policy")[-1]["text"])

    async def test_the_default_config_is_off_and_the_stop_file_lives_in_the_state_folder(self):
        from ccd import config
        self.assertIs(config.DEFAULTS["auto_merge"], False)
        self.assertEqual(config.AUTO_MERGE_STOP.name, "auto-merge.stop")
        self.assertEqual(config.AUTO_MERGE_STOP.parent, config.STATE_DIR)


class Texts(Base):
    async def test_no_checks_is_never_called_green_in_the_ready_event(self):
        k = self.ready()
        ev = [e["trigger"] for e in self.tickets.get(k)["timeline"] if e["kind"] == "pipeline.ready_to_merge"]
        self.assertEqual(len(ev), 1)
        self.assertIn("no CI checks", ev[0])
        self.assertNotIn("green", ev[0])


class Gates(Base):
    """Tickets that were READY_TO_MERGE with no gate (approved under the old rules) get their merge gate on the poll."""
    def prstate(self, head=HEAD):
        return dict(DOCS_ONLY, ref=f"{REPO}#7", head=head, ciGreen=True, ciNone=True, draft=False)

    def ungate(self, k):
        self.tickets.db.execute("UPDATE ticket_work SET gate=NULL, gate_reason=NULL WHERE ticket_id="
                                "(SELECT id FROM tickets WHERE key=?)", (k,))

    async def test_a_ready_ticket_without_a_gate_gets_one_when_auto_merge_is_off(self):
        d = self.make(auto_merge=False)
        self.daemon = d
        k = self.ready()
        self.assertEqual(d.pipeline.work(k)["gate"], "merge")        # a fresh transition: gate at once
        self.ungate(k)
        t, ch, ev = d.pipeline.sync_pr(k, self.prstate())
        w = d.pipeline.work(k)
        self.assertEqual((t["status"], w["gate"]), ("READY_TO_MERGE", "merge"))
        self.assertEqual([e[0] for e in ev], ["pipeline.gate_opened"])
        self.assertEqual([n["gate"] for n in d.pipeline.needs()], ["merge"])
        n = len(self.tickets.get(k)["timeline"])
        d.pipeline.sync_pr(k, self.prstate())                          # idempotent: one gate
        self.assertEqual(len(self.tickets.get(k)["timeline"]), n)
        await d._auto_merge()
        self.assertEqual(self.gh.calls, [])

    async def test_a_ready_owner_project_ticket_without_a_gate_gets_one(self):
        k = self.ready("gyst")
        self.ungate(k)
        pr = dict(self.prstate(), ref="JayDalool/gyst-lifeops#7")
        self.daemon.pipeline.sync_pr(k, pr)
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], "merge")

    async def test_no_gate_is_added_while_auto_merge_is_on_or_after_jay_decided_or_for_another_head(self):
        k = self.ready()
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], None)
        self.daemon.pipeline.sync_pr(k, self.prstate())
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], None)        # low-risk with auto-merge on: ccd decides
        d = self.make(auto_merge=False)
        self.daemon = d
        k2 = self.ready(number=8, head="cd" * 20)
        d.pipeline.confirm(k2, "merge", "jay")
        d.pipeline.sync_pr(k2, dict(self.prstate("cd" * 20), ref=f"{REPO}#8"))
        self.assertEqual(d.pipeline.work(k2)["gate"], None)                 # Jay's merge:<head> stands
        self.assertEqual(self.daemon.pipeline.work(k2)["review"]["head"], "cd" * 20)

    async def test_jays_decision_stops_ccd_from_opening_a_second_gate(self):
        k = self.ready(labels=["ui"])          # ui: the classifier would hold it
        checked(self.daemon.pipeline, k)       # CC-116: a ui ticket's merge OK needs its user check
        self.ungate(k)
        self.daemon.pipeline.hold_merge(k, HEAD, "first hold")
        self.daemon.pipeline.confirm(k, "merge", "jay")
        self.assertEqual(self.daemon.pipeline.merge_candidates("commandcenter"), [])
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], None)

    async def test_jay_confirming_a_gate_before_any_hold_also_blocks_the_candidate(self):
        k = self.ready(labels=["ui"])
        checked(self.daemon.pipeline, k)       # CC-116: a ui ticket's merge OK needs its user check
        self.daemon.pipeline.confirm(k, "merge", "jay") if self.daemon.pipeline.work(k)["gate"] else None
        self.assertIn(f"merge:{HEAD}", self.daemon.pipeline.work(k)["confirmed"])
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.calls, [])


class Pending(Base):
    async def test_a_pr_pending_too_long_opens_a_gate(self):
        k = self.ready()
        self.gh.pr = view(statusCheckRollup=GREEN + [run("e2e", "", workflow="web-e2e", status="QUEUED")])
        await self.daemon._auto_merge()
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], None)
        self.daemon._am_next.clear()
        self.daemon._am_waiting[k] = (self.daemon._review_stamp(self.daemon.pipeline.work(k)),
                                      time.monotonic() - self.daemon.AUTO_MERGE_WAIT_LIMIT - 5)
        await self.daemon._auto_merge()
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertIn("CI is still running for over 30 minutes", w["gateReason"])
        self.assertEqual(self.gh.of("merge"), [])
        self.assertIn("pipeline.auto_merge_held", self.kinds(k))

    async def test_a_pr_that_stops_waiting_forgets_the_clock(self):
        k = self.ready()
        self.gh.pr = view(mergeable="UNKNOWN")
        await self.daemon._auto_merge()
        self.assertIn(k, self.daemon._am_waiting)
        self.daemon._am_next.clear()
        self.gh.pr = view()
        await self.daemon._auto_merge()
        self.assertNotIn(k, self.daemon._am_waiting)
        self.assertEqual(len(self.gh.of("merge")), 1)

    async def test_the_clock_resets_when_the_ticket_goes_back_to_review_and_returns_with_the_same_head(self):
        k = self.ready()
        d = self.daemon
        self.gh.pr = view(mergeable="UNKNOWN")
        await d._auto_merge()
        old = d._am_waiting[k]
        d._am_waiting[k] = (old[0], old[1] - d.AUTO_MERGE_WAIT_LIMIT + 60)   # nearly at the limit
        self.tickets.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="back to review")
        d._am_next.clear()
        await d._auto_merge()                                              # not a candidate: the entry is dropped
        self.assertNotIn(k, d._am_waiting)
        self.tickets.update(k, {"status": "READY_TO_MERGE"}, "system:automation", trigger="ready again")
        d._am_next.clear()
        await d._auto_merge()
        self.assertGreater(d._am_waiting[k][1], old[1])                    # a fresh clock, not the old one
        self.assertEqual(d.pipeline.work(k)["gate"], None)
        self.assertEqual(self.gh.of("merge"), [])

    async def test_a_new_review_at_the_same_head_restarts_the_clock(self):
        k = self.ready()
        d = self.daemon
        self.gh.pr = view(mergeable="UNKNOWN")
        await d._auto_merge()
        first = d._am_waiting[k]
        d._am_waiting[k] = (first[0], first[1] - d.AUTO_MERGE_WAIT_LIMIT - 5)
        stamp = d._review_stamp(d.pipeline.work(k))
        d.pipeline.db.execute("UPDATE ticket_work SET roles=? WHERE ticket_id=(SELECT id FROM tickets WHERE key=?)",
                              (json.dumps({"reviewer": {"model": None, "session": "review-2", "at": "2099-01-01T00:00:00Z"}}), k))
        self.assertNotEqual(stamp, d._review_stamp(d.pipeline.work(k)))
        d._am_next.clear()
        await d._auto_merge()
        self.assertEqual(d.pipeline.work(k)["gate"], None)                 # the old clock would have opened a gate


class LateGuard(Base):
    """CC-080 c3: what ticket_reasons adds is re-checked after the last await (Codex ff35a39 High 2)."""

    async def held_with(self, k, *why):
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        for reason in why:
            self.assertIn(reason, w["gateReason"])

    async def test_size_raised_to_risky_while_gh_view_runs_holds_the_merge(self):
        k = self.ready()
        self.gh.on_view = lambda: size_ticket(self.daemon.pipeline, k, "risky")
        await self.held_with(k, "the ticket is risky, not small")

    async def test_a_plan_gate_label_added_while_gh_view_runs_holds_the_merge(self):
        k = self.ready()
        self.gh.on_view = lambda: self.tickets.update(k, {"labels": ["migration"]}, "jay")
        await self.held_with(k, "the ticket is risky, not small")     # the shown size: a plan-gate label is risky

    async def test_a_user_check_stage_appearing_while_gh_view_runs_holds_the_merge(self):
        k = self.ready()
        self.gh.on_view = lambda: self.tickets.update(k, {"labels": ["ui"]}, "jay")     # the route gains userCheck
        await self.held_with(k, "the ui label", f"the user check has not passed at the reviewed head {HEAD[:7]}")

    async def test_an_unsized_or_standard_ticket_is_held_and_a_small_one_merges(self):
        for size, why in ((None, "the ticket is not sized, not small"), ("standard", "the ticket is standard, not small")):
            k = self.ready(number=8 if size else 9, head=("cd" if size else "ef") * 20, size=size)
            self.gh.pr = view(headRefOid=("cd" if size else "ef") * 20)
            self.gh.calls.clear()
            await self.daemon._auto_merge()
            self.assertEqual(self.gh.of("merge"), [], size)
            self.assertIn(why, self.daemon.pipeline.work(k)["gateReason"])
        self.ready()
        self.gh.pr = view()
        await self.daemon._auto_merge()
        self.assertEqual(len(self.gh.of("merge")), 1)


class RequiredCiInTheDaemon(Base):
    async def test_a_required_check_running_too_long_opens_a_gate_naming_it(self):
        k = self.ready()
        self.gh.pr = view(statusCheckRollup=[run("backend"), run("web", "", status="IN_PROGRESS")])
        await self.daemon._auto_merge()
        self.assertEqual(self.daemon.pipeline.work(k)["gate"], None)
        self.daemon._am_next.clear()
        self.daemon._am_waiting[k] = (self.daemon._review_stamp(self.daemon.pipeline.work(k)),
                                      time.monotonic() - self.daemon.AUTO_MERGE_WAIT_LIMIT - 5)
        await self.daemon._auto_merge()
        w = self.daemon.pipeline.work(k)
        self.assertEqual(w["gate"], "merge")
        self.assertIn("required check ci/web is still running", w["gateReason"])
        self.assertIn("for over 30 minutes", w["gateReason"])
        self.assertEqual(self.gh.of("merge"), [])


class Replays(Base):
    """CC-080 c6: the merge mistakes the ticket names, replayed against ccd's automatic merge. The retargeted PR
    (and a stacked PR GitHub retargets to main) is slice 2; the Slack replies are in SlackReplays below."""

    async def test_stale_approval_merges_nothing(self):
        k = self.ready()                                         # approved at HEAD; the PR has moved on since
        self.gh.pr = view(headRefOid="cd" * 20)
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertEqual(self.tickets.get(k)["status"], "READY_TO_MERGE")

    async def test_a_commit_between_approval_and_merge_merges_nothing(self):
        k = self.ready()
        new = "cd" * 20
        pl = self.daemon.pipeline
        # The push lands while `gh pr view` runs (which still saw the reviewed head): the GitHub poll records it.
        self.gh.on_view = lambda: pl.sync_pr(k, {"ref": REF, "head": new, "ciGreen": True, "draft": False})
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertNotEqual(self.tickets.get(k)["status"], "READY_TO_MERGE")

    async def test_a_pr_with_no_checks_is_held_with_the_reason(self):
        k = self.ready()
        self.gh.pr = view(statusCheckRollup=[])
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertIn("required check ci/backend did not report at this head", self.daemon.pipeline.work(k)["gateReason"])

    async def test_a_stacked_pr_is_held_for_its_base(self):
        k = self.ready()
        self.gh.pr = view(baseRefName="CC-054-manitoba-tz")
        await self.daemon._auto_merge()
        self.assertEqual(self.gh.of("merge"), [])
        self.assertIn("the PR is based on CC-054-manitoba-tz, not main", self.daemon.pipeline.work(k)["gateReason"])


class SlackReplays(ReplyBase):
    """CC-080 c6: Jay's merge reply in Slack (notify.Notifier.approve) is exact: one merge per DM, the word merge."""

    def merge_dm(self, key):
        self.n.update_settings({"replyScope": "all"})
        self.d.work[key] = {"review": {"verdict": "APPROVE", "head": HEAD, "pr": f"{REPO}#7"}}
        return self.send(need(key, "gate", "merge", project="commandcenter",
                              text=f"Ready to merge: PR {REPO}#7 approved and green"))

    def test_a_duplicate_merge_reply_merges_nothing_more(self):
        ts = self.merge_dm("CC-41")
        merge = self.d.slack_merge

        async def merge_and_close(key, head):
            # What Daemon.act_merge does: it confirms the merge gate, so that gate leaves the Needs Jay list.
            self.d.needs_list = [n for n in self.d.needs_list if n["ref"] != key]
            return await merge(key, head)
        self.d.slack_merge = merge_and_close
        self.assertEqual(self.reply("merge", ts)["did"], "approved_merge")
        self.assertEqual(self.reply("merge", ts)["did"], "approval_stale")
        self.assertEqual(self.d.merged, [("CC-41", HEAD)])

    def test_an_ambiguous_reply_merges_nothing(self):
        ts = self.merge_dm("CC-42")
        for text in ("merge?", "ok", "merge it but wait", "merge after lunch", "yes"):
            self.assertNotEqual(self.reply(text, ts)["did"], "approved_merge", text)
        self.assertEqual((self.d.merged, self.d.confirmed), ([], []))


class BaseChangedPoll(Base):
    """CC-110: the GitHub poll alerts once per delivery PR (approved at its head, or pinned) whose base is not the
    project branch. A pinned PR on another base is not returned for Merge ready; a reads never write the alert."""

    def poll(self, *prs, merged=()):
        # The poll walks cfg["projects"]; these tickets live in commandcenter, which the Merges fixture leaves out.
        if not any(p["key"] == "commandcenter" for p in self.daemon.cfg["projects"]):
            self.daemon.cfg["projects"].append({"key": "commandcenter", "repo": REPO})
        self.daemon.gh["commandcenter"] = {"data": {"prs": list(prs), "merged": list(merged)},
                                           "asOf": time.time() + 1, "error": None}
        self.daemon._ticket_automation()

    def pr(self, number, base, head=HEAD, title="Add tests"):
        return {"number": number, "title": title, "headRefName": f"cc-{number}-tests", "headRefOid": head,
                "baseRefName": base, "statusCheckRollup": [], "isDraft": False, "reviewDecision": "APPROVED"}

    def alerts(self, key, stage=None):
        return [e for e in self.tickets.get(key)["timeline"] if e["kind"] == "pipeline.base_changed"
                and (stage is None or e["data"].get("stage") == stage)]

    async def test_an_approved_pr_retargeted_before_merge_alerts_once(self):
        k = self.ready(number=7, cache=False)
        self.poll(self.pr(7, "feature/x"))
        self.poll(self.pr(7, "feature/x"))
        self.assertEqual(len(self.alerts(k, "before_merge")), 1, "one alert across two polls")

    async def test_a_cached_snapshot_from_before_this_start_raises_no_alert(self):
        # CC-110 review: at startup self.gh holds the persisted GitHub data. A base alert from that cached snapshot
        # would fire before GitHub confirms the PR's base, and would use up its dedup key. A snapshot taken after
        # this process started is the only one that may raise it.
        k = self.ready(number=7, cache=False)
        self.daemon.started = time.time()
        if not any(p["key"] == "commandcenter" for p in self.daemon.cfg["projects"]):
            self.daemon.cfg["projects"].append({"key": "commandcenter", "repo": REPO})
        self.daemon.gh["commandcenter"] = {"data": {"prs": [self.pr(7, "feature/x")], "merged": []},
                                           "asOf": self.daemon.started - 600, "error": None}
        self.daemon._ticket_automation()
        self.assertEqual(self.alerts(k), [], "a cached snapshot from before this start alerts nothing")
        self.daemon.gh["commandcenter"]["asOf"] = time.time() + 1   # the same PR, from a snapshot taken now
        self.daemon._ticket_automation()
        self.assertEqual(len(self.alerts(k, "before_merge")), 1, "a fresh snapshot alerts once")

    async def test_an_unapproved_pr_retargeted_is_silent(self):
        k = self.ready(number=7, cache=False)
        self.poll(self.pr(7, "feature/x", head="1" * 40))   # the approval was for HEAD, this PR is a new head
        self.assertEqual(self.alerts(k), [])

    async def test_a_pinned_pr_retargeted_is_not_returned_for_merge_ready_and_alerts_before_merge(self):
        k = self.ready(number=7, pin=True, cache=False)
        self.poll(self.pr(7, "feature/x"))
        self.assertEqual(self.daemon._ticket_prs(self.tickets.get(k)), [], "a retargeted pin is not held")
        self.assertEqual(len(self.alerts(k, "before_merge")), 1)

    async def test_an_approved_pr_merged_into_another_branch_alerts_after_merge(self):
        k = self.ready(number=7, cache=False)
        self.poll(merged=[self.pr(7, "feature/x")])
        self.assertEqual(len(self.alerts(k, "after_merge")), 1)

    async def test_a_pinned_pr_merged_into_another_branch_alerts_after_merge(self):
        k = self.ready(number=7, pin=True, cache=False)
        self.poll(merged=[self.pr(7, "feature/x")])
        self.assertEqual(len(self.alerts(k, "after_merge")), 1)

    async def test_a_merge_into_main_records_no_base_alert(self):
        k = self.ready(number=7, cache=False)
        self.poll(merged=[self.pr(7, "main")])
        self.assertEqual(self.alerts(k), [])

    async def test_the_alert_is_an_action_event_on_the_activity_feed(self):
        self.ready(number=7, cache=False)
        self.poll(self.pr(7, "feature/x"))
        rows = [e for e in self.store.since(0) if e["kind"] == "task.pipeline"
                and (e.get("data") or {}).get("kind") == "pipeline.base_changed"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["severity"], "action")
