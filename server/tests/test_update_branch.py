"""CC-204: the third Jay press, Update from main. A CC PR that is behind main gets main merged into its branch through
GitHub's REST update-branch call, with the head Jay saw. The press writes no status; the CC-192 base-merge carry decides
what happens to the records once CI is green on the merge commit."""
import asyncio
import json
import threading
import time
import unittest
from unittest import mock

from ccd import registry, sources
from ccd.daemon import ActionError

from .test_auto_merge import REPO
from .test_base_merge_carry import B1, DaemonBase, BaseMergeGh
from .test_flow import HEAD, HEAD2

UPDATE = ["gh", "api", "-X", "PUT"]


class UpdateGh(BaseMergeGh):
    """BaseMergeGh plus the three calls the press makes: a fresh `pr view`, `compare/main...<head>` for behind_by and
    the update-branch PUT. Every argv is recorded."""

    def __init__(self):
        super().__init__()
        self.view = {"state": "OPEN", "headRefName": None, "headRefOid": HEAD, "baseRefName": "main",
                     "isCrossRepository": False}
        self.behind = 3
        self.put = (0, '{"message":"Updating pull request branch."}', "")

    def __call__(self, args):
        if args[:3] == ["gh", "pr", "view"]:
            self.calls.append(list(args))
            return 0, json.dumps(self.view), ""
        if args[:4] == UPDATE:
            self.calls.append(list(args))
            return self.put
        if args[:2] == ["gh", "api"] and "--jq" in args and "/compare/main..." in " ".join(args):
            self.calls.append(list(args))
            return 0, f"{self.behind}\n", ""
        return super().__call__(args)

    def puts(self):
        return [c for c in self.calls if c[:4] == UPDATE]


class Press(DaemonBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.gh = UpdateGh()
        self.daemon.gh_cli = self.gh
        self.daemon.gh_raw_cli = self.gh
        self.k = self.ticket()
        self.branch = f"{self.k}-tests"
        self.gh.view["headRefName"] = self.branch

    def behind_poll(self, head=HEAD, state="BEHIND", branch=None, base="main"):
        pr = {"number": 7, "title": "Add tests", "headRefName": branch or self.branch, "headRefOid": head,
              "baseRefName": base, "statusCheckRollup": [{"state": "SUCCESS"}], "isDraft": False,
              "reviewDecision": None, "mergeStateStatus": state, "files": [], "filesComplete": True}
        self.daemon.gh["commandcenter"] = {"data": {"prs": [pr], "merged": [], "issues": [], "closed": [], "ci": []},
                                           "asOf": time.time() + 1, "error": None}

    async def press(self, head=HEAD, key=None, project="commandcenter", actor="jay", developer=True):
        return await self.daemon.act_update_branch(project, key or self.k, head, actor=actor, developer=developer)

    async def refused(self, status, text="", **kw):
        with self.assertRaises(ActionError) as cm:
            await self.press(**kw)
        self.assertEqual(cm.exception.status, status, cm.exception.message)
        self.assertIn(text, cm.exception.message)
        self.assertEqual(self.gh.puts(), [], "a refusal never sends the update")

    def snapshot(self, k):
        t = self.tickets.get(k)
        w = self.pl.work(k)
        return {"status": t["status"], "review": dict(w["review"]), "gate": w["gate"],
                "confirmed": list(w["confirmed"]), "userCheck": w["userCheck"], "criteria": w["criteria"]}

    # c1 ---------------------------------------------------------------------------------------------------------

    def test_the_poll_keeps_the_merge_state_and_tolerates_its_absence(self):
        node = {"number": 1, "title": "t", "url": "u", "isDraft": False, "reviewDecision": None, "mergeable": "MERGEABLE",
                "mergeStateStatus": "BEHIND", "baseRefName": "main", "headRefName": "b", "headRefOid": HEAD,
                "updatedAt": "x", "labels": {"nodes": []}, "commits": {"nodes": []}}
        data = {"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                                        "pullRequests": {"nodes": [node, {k: v for k, v in node.items()
                                                                           if k != "mergeStateStatus"} | {"number": 2}]},
                                        "merged": {"nodes": []}, "closed": {"nodes": []}, "ref": None}}}
        prs = sources.reshape(data)["prs"]
        self.assertEqual(prs[0]["mergeStateStatus"], "BEHIND")
        self.assertIsNone(prs[1].get("mergeStateStatus"))
        self.assertIn("mergeStateStatus", sources.GITHUB_QUERY)

    def test_a_behind_ticket_is_listed_with_its_pr_and_head(self):
        self.behind_poll()
        self.assertEqual(self.daemon.behind_list("commandcenter"),
                         [{"key": self.k, "pr": f"{registry.github_of('commandcenter')}#7", "head": HEAD,
                           "branch": self.branch}])

    def test_a_pr_that_is_not_behind_is_not_listed(self):
        self.behind_poll(state="CLEAN")
        self.assertEqual(self.daemon.behind_list("commandcenter"), [])
        self.assertEqual(self.daemon.behind_list("zaylolabs"), [])

    async def test_the_press_sends_exactly_the_one_update_call(self):
        self.behind_poll()
        out = await self.press()
        self.assertEqual((out["ok"], out["key"], out["from"]), (True, self.k, HEAD))
        self.assertEqual(self.gh.puts(), [["gh", "api", "-X", "PUT", f"repos/{REPO}/pulls/7/update-branch",
                                           "-f", f"expected_head_sha={HEAD}"]])

    # c2 ---------------------------------------------------------------------------------------------------------

    async def test_no_rebase_force_graphql_push_or_merge_and_no_git_subprocess(self):
        self.behind_poll()
        with mock.patch("subprocess.run") as run, mock.patch("subprocess.Popen") as popen, \
                mock.patch("asyncio.create_subprocess_exec") as aexec:
            await self.press()
        self.assertFalse(run.called or popen.called or aexec.called, "only the injected gh_cli may run")
        words = " ".join(" ".join(c) for c in self.gh.calls)
        for bad in ("update_method", "rebase", "graphql", "--force", " push", "pr merge", "git "):
            self.assertNotIn(bad, words)
        self.assertTrue(all(c[0] == "gh" for c in self.gh.calls))

    async def test_the_head_sent_is_the_fresh_one(self):
        self.behind_poll()
        await self.press()
        self.assertIn(f"expected_head_sha={self.gh.view['headRefOid']}", self.gh.puts()[0])

    # c3 ---------------------------------------------------------------------------------------------------------

    async def test_after_the_press_a_green_merge_commit_carries_and_a_red_one_does_not(self):
        self.behind_poll()
        await self.press()
        await self.cycle(ci="FAILURE")
        w = self.pl.work(self.k)
        self.assertNotEqual(w["review"]["head"], HEAD2, "red CI on the merge commit carries nothing")
        self.assertEqual(self.tickets.get(self.k)["status"], "IN_REVIEW")
        await self.cycle(ci="SUCCESS")
        w = self.pl.work(self.k)
        self.assertEqual((w["review"]["head"], w["review"]["verdict"], w["userCheck"]["head"]),
                         (HEAD2, "APPROVE", HEAD2))
        self.assertTrue(all(c["head"] == HEAD2 for c in w["criteria"]))
        self.assertEqual(self.tickets.get(self.k)["status"], "READY_TO_MERGE")
        self.assertEqual(len(self.carried_events()), 1)

    # c4 ---------------------------------------------------------------------------------------------------------

    async def test_the_press_itself_writes_no_status_review_gate_or_confirmation(self):
        self.behind_poll()
        ready_before = self.daemon.merge_batch("commandcenter")
        before = self.snapshot(self.k)
        n = len(self.tickets.get(self.k)["timeline"])
        await self.press()
        self.assertEqual(self.snapshot(self.k), before)
        added = self.tickets.get(self.k)["timeline"][n:]
        self.assertEqual([e["kind"] for e in added], ["pipeline.branch_updated"])
        self.assertIn(HEAD[:7], added[0]["trigger"])
        self.assertIn("requested", added[0]["trigger"])
        self.assertEqual(self.gh.of("merge"), [], "no gh pr merge call")
        self.assertEqual(self.daemon.merge_batch("commandcenter"), ready_before)
        sec = [e for e in self.store.since(0) if e["source"] == "security" and e["kind"] == "pr.update_branch"]
        self.assertGreaterEqual(len(sec), 2, "one before the call, one with its result")

    # c5 ---------------------------------------------------------------------------------------------------------

    async def test_a_pr_that_is_not_behind_is_refused(self):
        self.behind_poll()
        self.gh.behind = 0
        await self.refused(409, "not behind main")

    async def test_a_head_that_moved_since_jay_looked_is_refused(self):
        self.behind_poll()
        self.gh.view["headRefOid"] = HEAD2
        await self.refused(409, "head changed")

    async def test_another_project_is_refused(self):
        self.behind_poll()
        await self.refused(409, "Command Center", project="samvision")

    async def test_a_branch_not_named_for_the_ticket_is_refused(self):
        self.behind_poll(branch="feature-x")
        self.gh.view["headRefName"] = "feature-x"
        await self.refused(409, "branch")

    async def test_a_branch_that_differs_from_the_prs_is_refused(self):
        self.behind_poll()
        self.gh.view["headRefName"] = f"{self.k}-other"
        await self.refused(409, "branch")

    async def test_a_cross_repository_pr_is_refused(self):
        self.behind_poll()
        self.gh.view["isCrossRepository"] = True
        await self.refused(409, "another repository")

    async def test_a_base_other_than_main_is_refused(self):
        self.behind_poll()
        self.gh.view["baseRefName"] = "release"
        await self.refused(409, "does not target main")

    async def test_a_closed_pr_is_refused(self):
        self.behind_poll()
        self.gh.view["state"] = "CLOSED"
        await self.refused(409, "not open")

    async def test_no_open_pr_is_refused(self):
        self.daemon.gh["commandcenter"] = {"data": {"prs": [], "merged": [], "issues": [], "closed": [], "ci": []},
                                           "asOf": time.time() + 1, "error": None}
        await self.refused(409, "one open PR")

    async def test_several_open_prs_are_refused(self):
        self.behind_poll()
        entry = self.daemon.gh["commandcenter"]
        entry["data"]["prs"].append(dict(entry["data"]["prs"][0], number=8))
        self.tickets.link(self.k, "github", "pr", f"{registry.github_of('commandcenter')}#8", None, "x", "system:automation")
        await self.refused(409, "one open PR")

    async def test_a_ticket_that_is_not_in_review_or_ready_to_merge_is_refused(self):
        self.behind_poll()
        self.tickets.update(self.k, {"status": "IN_PROGRESS"}, "system:automation", trigger="test")
        await self.refused(409, "IN_REVIEW or READY_TO_MERGE")

    async def test_a_paused_project_is_refused(self):
        self.behind_poll()
        with mock.patch.object(registry, "paused", return_value="test pause"):
            await self.refused(409, "paused")

    async def test_not_jay_or_no_developer_unlock_is_403(self):
        self.behind_poll()
        await self.refused(403, "Developer Unlock", developer=False)
        await self.refused(403, "Developer Unlock", actor="agent:cto")

    async def test_a_bad_key_or_head_is_400(self):
        self.behind_poll()
        await self.refused(400, "key", key="not a key")
        await self.refused(400, "key", key="SV-1")
        await self.refused(400, "head", head="abc")
        await self.refused(400, "head", head=HEAD.upper())
        await self.refused(400, "head", head=HEAD + "\n")     # CC-223: $ matches before a final newline

    async def test_an_unknown_ticket_is_404(self):
        self.behind_poll()
        await self.refused(404, "ticket", key="CC-9999")

    async def test_a_github_422_is_refused_with_its_reason_and_claims_no_success(self):
        self.behind_poll()
        self.gh.put = (1, "", "gh: merge conflict between base and head (HTTP 422)\n")
        n = len(self.tickets.get(self.k)["timeline"])
        with self.assertRaises(ActionError) as cm:
            await self.press()
        self.assertEqual(cm.exception.status, 409)
        self.assertIn("merge conflict", cm.exception.message)
        self.assertEqual([e for e in self.tickets.get(self.k)["timeline"][n:]
                          if e["kind"] == "pipeline.branch_updated"], [])
        sec = [e for e in self.store.since(0) if e["source"] == "security" and e["kind"] == "pr.update_branch"]
        self.assertEqual([e["data"]["stage"] for e in sec], ["request", "refused"])
        self.assertIn("merge conflict", sec[-1]["text"])

    async def test_a_second_press_while_one_is_in_flight_sends_nothing(self):
        # Two real presses on one head: the first is held inside its fresh `gh pr view`, so the second meets the
        # in-flight guard (CC-204 review: the old test planted the guard by hand).
        self.behind_poll()
        entered, release = threading.Event(), threading.Event()
        inner = self.gh.__call__

        def held(args):
            if args[:3] == ["gh", "pr", "view"]:
                entered.set()
                release.wait(10)
            return inner(args)
        self.daemon.gh_cli = held
        first = asyncio.create_task(self.press())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5), "the first press reached GitHub")
            await self.refused(409, "already running")
        finally:
            release.set()
        out = await first
        self.assertTrue(out["ok"])
        self.assertEqual(len(self.gh.puts()), 1, "only the first press sent the update")
        self.assertNotIn(self.k, self.daemon._branch_updating)

if __name__ == "__main__":
    unittest.main()
