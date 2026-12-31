"""The lifted board logic: same answers as the legacy board, fewer calls."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ccd import model, sources

from .fake_herdr import load_snapshot
from .helpers import PROJECTS, WORKTREES, cfg

GRAPHQL = {"data": {"repository": {
    "issues": {"pageInfo": {"hasNextPage": False}, "nodes": [
        {"number": 4, "title": "GYST-VN-009 — sync calendar", "url": "u4", "updatedAt": "2026-10-01T00:00:00Z",
         "labels": {"nodes": [{"name": "status:ready"}, {"name": "risk:not-agent-eligible"}]}},
        {"number": 5, "title": "needs a decision", "url": "u5", "updatedAt": "2026-10-01T00:00:00Z",
         "labels": {"nodes": [{"name": "needs:jay"}]}}]},
    "pullRequests": {"nodes": [
        {"number": 44, "title": "feat: thing", "url": "p44", "isDraft": False, "reviewDecision": "APPROVED",
         "headRefName": "b", "headRefOid": "abcdef1234", "updatedAt": "2026-10-02T00:00:00Z", "labels": {"nodes": []},
         "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}},
        {"number": 45, "title": "wip", "url": "p45", "isDraft": False, "reviewDecision": None,
         "headRefName": "c", "headRefOid": "1234567890", "updatedAt": "2026-10-02T00:00:00Z", "labels": {"nodes": []},
         "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}]},
    "merged": {"nodes": [{"number": 40, "title": "old", "url": "p40", "mergedAt": "2026-10-02T00:00:00Z"}]},
    "closed": {"nodes": [{"number": 3, "title": "done", "url": "u3", "closedAt": "2026-10-02T00:00:00Z",
                          "stateReason": "COMPLETED"}]},
    "ref": {"target": {"oid": "abc", "url": "c", "statusCheckRollup": {"state": "FAILURE"}}},
}}}


class Reshape(unittest.TestCase):
    def test_graphql_becomes_the_legacy_five_keys(self):
        r = sources.reshape(GRAPHQL)
        self.assertEqual(set(r) - {"truncated", "prsTruncated"}, {"issues", "prs", "merged", "closed", "ci"})
        self.assertEqual(r["issues"][0]["labels"], [{"name": "status:ready"}, {"name": "risk:not-agent-eligible"}])
        self.assertEqual(r["prs"][0]["statusCheckRollup"], [{"state": "SUCCESS"}])
        self.assertEqual(r["ci"][0]["conclusion"], "failure")

    def test_merged_nodes_carry_the_head_that_merged_and_the_query_asks_for_it(self):
        # CC-071: a pinned ticket moves on a merge only at the head its review approved.
        self.assertIn("nodes { number title url mergedAt baseRefName headRefName headRefOid mergeCommit { oid } }",
                      sources.GITHUB_QUERY)  # CC-076 adds the base and head branch names
        g = copy.deepcopy(GRAPHQL)
        g["data"]["repository"]["merged"]["nodes"][0]["headRefOid"] = "a" * 40
        self.assertEqual(sources.reshape(g)["merged"][0]["headRefOid"], "a" * 40)

    def graphql_with(self, page_info):
        g = copy.deepcopy(GRAPHQL)
        if page_info is None:
            g["data"]["repository"]["pullRequests"].pop("pageInfo", None)
        else:
            g["data"]["repository"]["pullRequests"]["pageInfo"] = page_info
        return g

    def test_cc174_prs_truncated_is_the_open_pr_page_flag_as_github_sent_it(self):
        # CC-174: only a complete open-PR list may prove a PR closed, so the flag must be GitHub's own hasNextPage.
        self.assertIn("pageInfo { hasNextPage }\n      nodes {\n        number title url isDraft", sources.GITHUB_QUERY)
        for sent, want in ((False, False), (True, True)):
            with self.subTest(hasNextPage=sent):
                self.assertIs(sources.reshape(self.graphql_with({"hasNextPage": sent}))["prsTruncated"], want)

    def test_cc174_prs_truncated_is_true_when_the_page_flag_is_missing(self):
        # A missing or unreadable flag never proves a list complete (old data, fixtures, a changed query).
        for page_info in (None, {}, {"hasNextPage": None}):
            with self.subTest(pageInfo=page_info):
                self.assertIs(sources.reshape(self.graphql_with(page_info))["prsTruncated"], True)

    def test_cc174_the_poll_returns_the_flag_it_read(self):
        # Through github(), the function the daemon calls, with only the gh call replaced.
        project = {"key": "samvision", "repo": "o/r", "branch": "main"}
        for page_info, want in (({"hasNextPage": False}, False), ({"hasNextPage": True}, True), (None, True)):
            with self.subTest(pageInfo=page_info):
                out = json.dumps(self.graphql_with(page_info))
                with mock.patch.object(sources, "FIXTURES", False), \
                        mock.patch.object(sources, "_run", return_value=(0, out, "")):
                    self.assertIs(sources.github(project)["prsTruncated"], want)

    def test_cc220_open_prs_carry_isCrossRepository_as_sent_and_none_when_missing(self):
        self.assertIn("headRefOid updatedAt isCrossRepository", sources.GITHUB_QUERY)
        for sent in (True, False):
            with self.subTest(sent=sent):
                g = copy.deepcopy(GRAPHQL)
                g["data"]["repository"]["pullRequests"]["nodes"][0]["isCrossRepository"] = sent
                self.assertIs(sources.reshape(g)["prs"][0]["isCrossRepository"], sent)
        g = copy.deepcopy(GRAPHQL)
        g["data"]["repository"]["pullRequests"]["nodes"][0].pop("isCrossRepository", None)
        self.assertIsNone(sources.reshape(g)["prs"][0]["isCrossRepository"])

    def test_model_reads_it_exactly_as_before(self):
        c = cfg()
        view = model.project_view(c["projects"][1], sources.reshape(GRAPHQL), [], {}, c)
        prs = {p["number"]: p for p in view["prs"]}
        self.assertTrue(prs[44]["ready"], "approved + green = ready to merge")
        self.assertEqual(prs[45]["ci"], "✗")
        self.assertEqual(view["main_ci"], "✗")
        stages = {t["ref"]: t for t in view["tasks"]}
        self.assertTrue(stages["GYST-VN-009"]["you_do_it"])
        self.assertEqual(stages["#5"]["stage"], "needs_jay")

    def test_no_checks_renders_as_no_data(self):
        g = copy.deepcopy(GRAPHQL)
        g["data"]["repository"]["ref"] = {"target": {"oid": "x", "statusCheckRollup": None}}
        self.assertEqual(sources.reshape(g)["ci"], [])

    def test_errors_and_missing_repos_become_per_key_errors(self):
        r = sources.reshape({"errors": [{"message": "Could not resolve to a Repository"}]})
        self.assertTrue(all("error" in v for v in r.values()))

    def test_one_gh_process_per_repo(self):
        calls = []
        orig, fx = sources._run, sources.FIXTURES
        sources.FIXTURES = None
        sources._run = lambda args, **kw: (calls.append(args) or (0, json.dumps(GRAPHQL), ""))
        try:
            sources.github(PROJECTS[1])
        finally:
            sources._run, sources.FIXTURES = orig, fx
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], ["gh", "api", "graphql"])
        self.assertIn("ref=refs/heads/master", calls[0], "the configured branch, not an assumed main")


class DeriveParity(unittest.TestCase):
    def setUp(self):
        # CC-218: leave the shared tests bindings file as this test found it.
        from ccd import coordid
        shared = coordid.BINDINGS
        old = shared.read_bytes() if shared.exists() else None
        self.addCleanup(lambda: shared.write_bytes(old) if old is not None else shared.unlink(missing_ok=True))

    def test_derive_equals_the_legacy_build_on_the_same_inputs(self):
        legacy, new = self.both_builds()
        self.assertEqual(json.dumps(legacy, sort_keys=True, default=str), json.dumps(new, sort_keys=True, default=str))

    def test_parity_ignores_a_binding_row_written_during_the_test(self):
        # CC-218: the flake was a row for a fixture session landing in the shared bindings file between the two
        # builds, turning one side's "label" into "binding". Seed both the private and the shared file by hand.
        from ccd import coordid
        shared = coordid.BINDINGS

        def seed():
            rows = {p["key"]: coordid._row(p["key"], p["path"], sid, pane, 1.0) for p, sid, pane in (
                (PROJECTS[0], "ae9345c7-8e20-474f-9d2a-de7c3828a8dc", "wE:p2"),
                (next(p for p in PROJECTS if p["key"] == "gauzemate"), "76230988-02a9-4cea-bf4c-1367f75972bb", "wE:p4"))}
            coordid._save(rows)          # coordid.BINDINGS here is the private file
            coordid._save(rows, shared)  # the original shared path

        legacy, new = self.both_builds(between=seed)
        self.assertEqual(json.dumps(legacy, sort_keys=True, default=str), json.dumps(new, sort_keys=True, default=str))
        for snap_ in (legacy, new):
            hows = {}
            def walk(o):
                if isinstance(o, dict):
                    if o.get("paneId") in ("wE:p2", "wE:p4") and "how" in o:
                        hows[o["paneId"]] = o["how"]
                    for v in o.values():
                        walk(v)
                elif isinstance(o, list):
                    for v in o:
                        walk(v)
            walk(snap_)
            self.assertEqual(hows, {"wE:p2": "label", "wE:p4": "label"})

    def both_builds(self, between=None):
        """The legacy build and model.derive on the same inputs. CC-218: coordid.BINDINGS is a module global that
        every thread in the process writes, so patching only the path is not enough; load() is also stubbed to a
        NEW {} per call (resolve_and_record mutates what it loads), so no build sees any binding row."""
        from ccd import coordid
        c = cfg()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(coordid, "load", side_effect=lambda path=None: {}), \
                mock.patch.object(coordid, "BINDINGS", Path(tmp) / "coordinator-bindings.json"):
            return self._builds(c, between)

    def _builds(self, c, between):
        snap = load_snapshot()
        panes = sources.panes_from(snap)
        gh = {"gyst": sources.reshape(GRAPHQL)}
        srv = {"disk": 50}
        unpushed = {"gyst": [{"branch": "wip", "commits": 1, "age_h": 50}]}
        orig = (model.sources.github, model.sources.herdr_panes, model.sources.server,
                model.sources.unpushed_branches, model.sources.worktree_paths, model._blocked_since)
        age = model._age_h
        model._age_h = lambda iso: 12.0  # both runs read the same clock
        self.addCleanup(setattr, model, "_age_h", age)
        try:
            model.sources.github = lambda p: gh.get(p["key"], {"issues": [], "prs": [], "merged": [], "closed": [], "ci": []})
            model.sources.herdr_panes = lambda: panes
            model.sources.server = lambda cfg_: srv
            model.sources.unpushed_branches = lambda path: next((v for k, v in unpushed.items()
                                                                 if any(p["path"] == path and p["key"] == k for p in PROJECTS)), [])
            model.sources.worktree_paths = lambda path: next(v for k, v in WORKTREES.items()
                                                             if any(p["path"] == path and p["key"] == k for p in PROJECTS))
            model._blocked_since = lambda panes_: {}
            legacy = model.build(c)
        finally:
            (model.sources.github, model.sources.herdr_panes, model.sources.server,
             model.sources.unpushed_branches, model.sources.worktree_paths, model._blocked_since) = orig
        if between:
            between()
        new = model.derive(c, {"gyst": gh["gyst"], "samvision": legacy_empty(), "mfe": legacy_empty(),
                               "gauzemate": legacy_empty()}, panes, srv, unpushed, WORKTREES, {})
        for snap_ in (legacy, new):
            snap_.pop("at")
        return legacy, new


def legacy_empty():
    return {"issues": [], "prs": [], "merged": [], "closed": [], "ci": []}


if __name__ == "__main__":
    unittest.main()
