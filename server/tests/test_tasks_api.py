"""Tickets over HTTP/WS, GitHub automation, dispatch by ticket, workspaces, and the served UI."""
import contextlib
import json
import os
import tempfile

from unittest import mock

from ccd import autodeploy, notify, pipeline, registry

from .helpers import legacy_plan, legacy_start, make_proof, seated, seen_marks, wait_sync, pr
from .test_api import AUTH, HOST, JSON, PORT, TOKEN, ApiBase


class TaskApi(ApiBase):
    def create(self, **body):
        r = self.post("/api/tasks", dict({"project": "commandcenter", "title": "a ticket"}, **body))
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def patch(self, key, body, headers=JSON):
        return self.client.patch(f"/api/tasks/{key}", content=json.dumps(body), headers=headers)

    def test_create_list_get(self):
        t = self.create(priority="HIGH", assignee="role:PLANNER")
        self.assertEqual((t["key"], t["priority"], t["assignee"]), ("CC-001", "HIGH", "role:PLANNER"))
        lst = self.get("/api/tasks").json()
        self.assertEqual([x["key"] for x in lst["tickets"]], ["CC-001"])
        self.assertIn("INBOX", lst["meta"]["statuses"])
        self.assertIn("CC", {p["prefix"] for p in lst["projects"]})
        self.assertEqual(self.get("/api/tasks/CC-001").json()["title"], "a ticket")
        self.assertEqual(self.get("/api/tasks/cc-001").json()["key"], "CC-001")
        self.assertEqual(self.get("/api/tasks/CC-999").status_code, 404)

    def test_patch_comment_relate_link(self):
        self.create()
        self.create(title="other")
        # CC-183: an untracked ticket no longer takes a manual IN_PROGRESS; another status keeps this edit covered.
        r = self.patch("CC-001", {"status": "RESEARCHING", "needs_jay": True, "labels": ["ui"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "RESEARCHING")
        self.assertEqual(self.post("/api/tasks/CC-001/comments", {"body": "hello\nworld"}).json()["comments"][0]["body"],
                         "hello\nworld")
        self.assertEqual(self.post("/api/tasks/CC-001/relations", {"kind": "blocked_by", "target": "CC-002"})
                         .json()["blockedBy"], ["CC-002"])
        t = self.post("/api/tasks/CC-001/links", {"provider": "github", "kind": "pr", "ref": "JayDalool/x#5",
                                                  "url": "https://github.com/JayDalool/x/pull/5"}).json()
        self.assertEqual(t["prNumber"], 5)
        self.assertEqual(self.patch("CC-001", {"status": "NOPE"}).status_code, 400)

    def test_writes_need_token_and_json(self):
        self.assertEqual(self.client.post("/api/tasks", content="{}", headers=HOST).status_code, 401)
        r = self.client.patch("/api/tasks/CC-001", content='{"title":"x"}',
                              headers=dict(AUTH, **{"content-type": "text/plain"}))
        self.assertEqual(r.status_code, 415)
        r = self.client.post("/api/tasks", content="project=commandcenter&title=x",
                             headers=dict(AUTH, **{"content-type": "application/x-www-form-urlencoded"}))
        self.assertEqual(r.status_code, 415)

    def test_flags_reach_the_global_needs_queue(self):
        self.create()
        before = self.get("/api/state").json()["totals"]["needs"]
        self.patch("CC-001", {"flags": {"needs_ui_review": True}})
        st = self.get("/api/state").json()
        n = [x for x in st["needs"] if x["kind"] == "ticket"]
        self.assertEqual([(x["ref"], x["flags"]) for x in n], [("CC-001", ["needs_ui_review"])])
        self.assertEqual(st["totals"]["needs"], before + 1)
        self.assertTrue(st["sources"]["tasks"]["ok"])

    def test_mutations_are_live_events(self):
        with self.client.websocket_connect("/api/events", headers=AUTH) as ws:
            self.assertEqual(ws.receive_json()["type"], "hello")
            self.create()
            ev = ws.receive_json()
            self.assertEqual((ev["event"]["kind"], ev["event"]["ref"]), ("task.created", "CC-001"))
            self.patch("CC-001", {"status": "PROPOSED"})
            ev = ws.receive_json()["event"]
            self.assertEqual((ev["kind"], ev["data"]["kind"], ev["data"]["to"]), ("task.updated", "status", "PROPOSED"))

    def test_context_is_an_agent_brief(self):
        self.create(title="Ship the thing")
        ctx = self.get("/api/tasks/CC-001/context").json()
        self.assertIn("CC-001 · Ship the thing", ctx["brief"])
        self.assertIn("Not authorized", ctx["brief"])
        # One assertion on the whole ordered instruction: reordering or splitting it must fail.
        self.assertIn("Start Claude in a new herdr pane, then name that new agent cc-001 "
                      "(herdr agent rename <new pane> cc-001)", ctx["brief"])
        self.assertIn("never renames its own agent or pane", ctx["brief"])
        self.assertNotIn("pane rename", ctx["brief"])      # main's wording, which named no target
        self.assertFalse(ctx["dispatchable"])

    def test_context_names_each_projects_lead_from_a_literal_table(self):
        # A literal table, not coordid.canonical_name: calling it here would hide a brief that hardcodes a
        # name or uses the project key (CC-103). The bare name is not enough, the brief already prints the project.
        leads = {"samvision": "samvision", "gauzemate": "gauzemate", "mfe": "mfe",
                 "commandcenter": "command-center", "gyst": "gyst", "zaylolabs": "zaylolabs"}
        self.assertEqual(set(leads), set(registry.PROJECTS))
        # CC-105: the helper config has no zaylolabs entry (nothing is polled or dispatched for it), so give the
        # ticket store the project, as a config task_projects entry would.
        self.tickets.sync_projects([{"key": "commandcenter"}, {"key": "zaylolabs"}])
        for project, lead in leads.items():
            with self.subTest(project=project):
                key = self.create(project=project)["key"]
                brief = self.get(f"/api/tasks/{key}/context").json()["brief"]
                self.assertIn(f"The project lead (canonical name {lead}) never renames its own agent or pane", brief)

    def test_import_preview_writes_nothing(self):
        r = self.get("/api/tasks/import-preview")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["applied"])
        self.assertEqual(self.get("/api/tasks").json()["tickets"], [])


class Automation(ApiBase):
    def poll(self):
        self.daemon._auto_seen.clear()
        self.client.portal.call(self.daemon.poll_github_once)
        self.settle()

    def ticket(self, status):
        t, _ = self.tickets.create("samvision", "feature", number=56, status=status)
        return t

    def test_open_pr_links_and_moves_to_review_then_ready_then_verifying(self):
        self.ticket("IN_PROGRESS")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefName="sv-056-feature")]
        self.poll()
        t = self.tickets.get("SV-056")
        self.assertEqual((t["status"], t["prNumber"], t["branch"]), ("IN_REVIEW", 94, "sv-056-feature"))
        auto = [e for e in t["timeline"] if e["actor"] == "system:automation"]
        self.assertTrue(all(e["trigger"] for e in auto))
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature", review="APPROVED"),
                                                 headRefName="sv-056-feature")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "READY_TO_MERGE")
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 94, "title": "SV-056: the feature", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z"}]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "VERIFYING")

    def test_no_transition_from_weak_signals(self):
        self.ticket("PROPOSED")
        self.tickets.create("samvision", "other", number=57, status="READY_TO_IMPLEMENT")
        # a merged PR never seen open, and a red PR: no status moves
        self.gh.data["samvision"]["merged"] = [{"number": 90, "title": "SV-057 tidy", "url": "u", "baseRefName": "main", "mergedAt": "x"}]
        self.gh.data["samvision"]["prs"] = [pr(95, "SV-056 draft idea", ci="FAILURE")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "PROPOSED")  # linked, but not moved from PROPOSED
        self.assertEqual(self.tickets.get("SV-056")["prNumber"], 95)
        self.assertEqual(self.tickets.get("SV-057")["status"], "READY_TO_IMPLEMENT")

    MERGED_94 = [{"number": 94, "title": "SV-056: the feature", "url": "u", "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z",
                  "mergeCommit": {"oid": "f" * 40}}]

    def test_a_merge_moves_a_ticket_once_and_a_reopen_waits_for_a_new_merge(self):
        self.ticket("IN_PROGRESS")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefName="sv-056-feature")]
        self.poll()
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = self.MERGED_94
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "VERIFYING")
        self.tickets.update("SV-056", {"status": "IN_PROGRESS"}, "jay")          # Jay reopens it
        self.gh.data["samvision"]["prs"] = [dict(pr(95, "SV-056: the fix"), headRefName="sv-056-feature")]
        for _ in range(2):                                                         # #94 is still in the merged list
            self.poll()
            self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        # a NEW merge still moves it
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 95, "title": "SV-056: the fix", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-04T00:00:00Z"}] + self.MERGED_94
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "VERIFYING")

    def test_a_ticket_set_back_to_review_by_hand_is_not_sent_on_by_an_old_merge(self):
        self.ticket("IN_PROGRESS")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefName="sv-056-feature")]
        self.poll()
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = self.MERGED_94
        self.poll()
        self.tickets.update("SV-056", {"status": "DONE"}, "jay")
        self.tickets.update("SV-056", {"status": "IN_REVIEW"}, "jay")
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")

    def test_other_projects_keys_are_not_linked(self):
        self.tickets.create("gauzemate", "gz thing")
        self.gh.data["samvision"]["prs"] = [pr(96, "mentions GZ-001 in passing")]
        self.poll()
        self.assertEqual(self.tickets.get("GZ-001")["links"], [])


class DispatchByTicket(ApiBase):
    def test_dispatch_accepts_an_existing_ticket_and_moves_it(self):
        self.tickets.create("samvision", "plan me", number=56, status="PROPOSED")
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "SV-056", "verb": "plan"})
        self.assertEqual(r.status_code, 200, r.text)
        t = self.tickets.get("SV-056")
        self.assertEqual(t["status"], "RESEARCHING")
        self.assertIn("dispatch", t["timeline"][-1]["trigger"])

    def test_dispatch_refuses_unknown_or_foreign_tickets(self):
        self.tickets.create("gauzemate", "gz")
        # Shape alone is not enough to cross projects: GZ-001 is GauzeMate's.
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "GZ-001", "verb": "plan"})
        self.assertEqual(r.status_code, 409)
        # A retired prefix behaves the same once its ticket exists.
        self.tickets.db.execute("INSERT OR IGNORE INTO task_project_aliases(prefix, project, retired_at) "
                                "VALUES ('GM', 'gauzemate', 0)")
        self.tickets.create("gauzemate", "legacy numbered", number=14)
        self.assertTrue(self.tickets.exists("GZ-014"))
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "nonsense", "verb": "plan"})
        self.assertEqual(r.status_code, 400)


class Workspaces(ApiBase):
    def test_state_has_the_herdr_layout_without_titles(self):
        st = self.get("/api/state").json()
        ws = {w["label"]: w for w in st["workspaces"]}
        cc = ws["Command Center"]
        tab = cc["tabs"][0]
        cells = {c["id"]: c for c in tab["panes"]}
        self.assertEqual(cells["wE:p2"]["agentName"], "samvision")
        self.assertEqual(cells["wE:p2"]["role"], "coordinator")
        self.assertEqual(tab["area"], {"w": 120, "h": 40})
        self.assertNotIn("What still needs my answer", json.dumps(st["workspaces"]))

    def test_focus_workspace_and_tab(self):
        r = self.post("/api/action/focus", {"workspaceId": "wE"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(("workspace.focus", {"workspace_id": "wE"}), self.fake.calls)
        r = self.post("/api/action/focus", {"tabId": "wE:t2"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.post("/api/action/focus", {"workspaceId": "zz"}).status_code, 404)
        self.assertEqual(self.post("/api/action/focus", {"workspaceId": "a b"}).status_code, 400)


class WsSubprotocol(ApiBase):
    def test_token_as_subprotocol_keeps_it_out_of_the_url(self):
        with self.client.websocket_connect("/api/events", headers=dict(HOST),
                                           subprotocols=["ccd.v1", f"ccd-token.{TOKEN}"]) as ws:
            self.assertEqual(ws.accepted_subprotocol, "ccd.v1")
            self.assertEqual(ws.receive_json()["type"], "hello")

    def test_wrong_subprotocol_token_is_refused(self):
        with self.assertRaises(Exception):
            with self.client.websocket_connect("/api/events", headers=dict(HOST),
                                               subprotocols=["ccd.v1", "ccd-token.nope"]) as ws:
                ws.receive_json()


class ServedUi(ApiBase):
    def setUp(self):
        self.ui = tempfile.mkdtemp(prefix="ui-")
        os.makedirs(os.path.join(self.ui, "assets"))
        with open(os.path.join(self.ui, "index.html"), "w") as f:
            f.write("<!doctype html><title>CC</title>")
        with open(os.path.join(self.ui, "assets", "app.js"), "w") as f:
            f.write("console.log(1)")
        super().setUp()

    def test_ui_is_served_without_token_but_api_still_needs_it(self):
        r = self.client.get("/", headers=HOST)
        self.assertEqual(r.status_code, 200)
        self.assertIn("default-src 'self'", r.headers["content-security-policy"])
        self.assertEqual(r.headers["x-frame-options"], "DENY")
        self.assertEqual(self.client.get("/assets/app.js", headers=HOST).status_code, 200)
        self.assertEqual(self.client.get("/api/state", headers=HOST).status_code, 401)
        self.assertEqual(self.client.get("/", headers=dict(HOST, host=f"evil:{PORT}")).status_code, 403)
        self.assertEqual(self.client.post("/", content="{}", headers=HOST).status_code, 405)

    def test_route_table_is_unchanged_by_the_mount(self):
        self.assertTrue(all(r.path.startswith("/api") for r in self.app.state.routes_table))


class ReviewFindings(ApiBase):
    """Regression tests for the P4B-3 review (stale ready, weak keys, create leaks, merged lookup, actor)."""

    def poll(self):
        self.daemon._auto_seen.clear()
        self.client.portal.call(self.daemon.poll_github_once)
        self.settle()

    def test_ready_to_merge_falls_back_when_the_pr_stops_being_ready(self):
        self.tickets.create("samvision", "f", number=56, status="IN_PROGRESS")
        self.gh.data["samvision"]["prs"] = [pr(94, "SV-056: f", review="APPROVED")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "READY_TO_MERGE")
        self.gh.data["samvision"]["prs"] = [pr(94, "SV-056: f", review="APPROVED", ci="FAILURE")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")

    def test_automation_never_undoes_a_human_status(self):
        self.tickets.create("samvision", "f", number=56, status="IN_PROGRESS")
        self.gh.data["samvision"]["prs"] = [pr(94, "SV-056: f")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        self.tickets.update("SV-056", {"status": "IN_PROGRESS"}, "jay")  # changes requested
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_PROGRESS")

    def test_mentions_reverts_and_lookalike_branches_do_not_link(self):
        self.tickets.create("samvision", "f", number=40, status="IN_PROGRESS")
        self.tickets.create("samvision", "g", number=2, status="IN_PROGRESS")
        self.gh.data["samvision"]["prs"] = [
            pr(91, "follow-up to SV-040"), pr(92, "Revert \"SV-040: f\""),
            dict(pr(93, "2fa"), headRefName="sv-2fa"), dict(pr(97, "x"), headRefName="feat/sv-0021")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-040")["links"], [])
        self.assertEqual(self.tickets.get("SV-002")["links"], [])
        self.assertEqual(self.tickets.pr_keys("feat(ui): SV-040 thing"), ["SV-040"])
        self.assertEqual(self.tickets.pr_keys("x", "claude/sv-040-fix"), ["SV-040"])
        self.assertEqual(self.tickets.pr_keys("sv-040 lowercase title"), [])

    def test_merged_pr_found_through_its_link_not_its_title(self):
        self.tickets.create("samvision", "f", number=56, status="IN_PROGRESS")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "Untitled"), headRefName="sv-056-x")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 94, "title": "Untitled", "url": "u", "baseRefName": "main", "mergedAt": "x"}]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "VERIFYING")

    def test_create_refuses_import_only_and_unknown_fields(self):
        for body in ({"number": 999999}, {"number": "x"}, {"actor": "system:x"}, {"id": 5}):
            r = self.post("/api/tasks", dict({"project": "commandcenter", "title": "t"}, **body))
            self.assertEqual(r.status_code, 400, (body, r.text))
        self.assertEqual(self.post("/api/tasks", {"project": "commandcenter", "title": "t"}).json()["key"], "CC-001")

    def test_create_closed_sets_completed(self):
        r = self.post("/api/tasks", {"project": "commandcenter", "title": "t", "status": "DONE"}).json()
        self.assertIsNotNone(r["completedAt"])

    def test_actor_header_attributes_agent_writes(self):
        h = dict(JSON, **{"x-ccd-actor": "agent:samvision"})
        r = self.client.post("/api/tasks", content=json.dumps({"project": "commandcenter", "title": "t"}), headers=h)
        self.assertEqual(r.json()["creator"], "agent:samvision")
        h = dict(JSON, **{"x-ccd-actor": "system:automation"})
        r = self.client.post("/api/tasks", content=json.dumps({"project": "commandcenter", "title": "t"}), headers=h)
        self.assertEqual(r.status_code, 400)

    def test_prefix_collision_is_an_error(self):
        from ccd import registry
        with self.assertRaises(registry.RegistryError):
            self.tickets.sync_projects([{"key": "sv2", "name": "x", "prefix": "SV"}])
        # A retired prefix is just as taken as a live one: numbers are never recycled.
        with self.assertRaises(registry.RegistryError):
            self.tickets.sync_projects([{"key": "gm2", "name": "x", "prefix": "GM"}])


class ServerData(ApiBase):
    def test_top_processes_are_names_and_memory_only(self):
        from ccd.daemon import top_processes
        rows, claude = top_processes(limit=5)
        self.assertLessEqual(len(rows), 5)
        self.assertTrue(all(set(r) == {"pid", "name", "rssMB"} for r in rows))
        self.assertIsInstance(claude, int)

    def test_state_carries_worktrees(self):
        st = self.get("/api/state").json()
        self.assertIn("/srv/server/worktrees/samvisionai/SV-056", st["worktrees"]["samvision"])


class DevelopmentView(ApiBase):
    """Ticket → branch → commits → PR → CI → review → merge → verify, on evidence only."""

    def setUp(self):
        self.enterContext(legacy_plan())    # CC-191: these tickets are planned unsized and need the plan accepted
        super().setUp()

    def poll(self):
        self.daemon._auto_seen.clear()
        self.client.portal.call(self.daemon.poll_github_once)
        self.settle()

    def rows(self, **q):
        r = self.get("/api/development" + ("?" + "&".join(f"{k}={v}" for k, v in q.items()) if q else ""))
        self.assertEqual(r.status_code, 200, r.text)
        return {row["key"]: row for row in r.json()["rows"]}

    def with_branches(self, project, branches):
        self.daemon.git["branches"] = {project: branches}

    def test_a_ticket_with_no_work_and_no_activity_is_not_listed(self):
        self.tickets.create("samvision", "just an idea")
        self.assertNotIn("SV-001", self.rows())

    def test_roles_and_pipeline_review_appear_only_where_a_pipeline_step_recorded_them(self):
        self.tickets.create("samvision", "plain", status="IN_PROGRESS", assignee="agent:planner")
        self.tickets.create("samvision", "piped", status="INBOX")
        self.daemon.pipeline.plan("SV-002", {"summary": "do it", "tests": ["unit"]}, "agent:planner", model="opus")
        with legacy_start():
            self.daemon.pipeline.start("SV-002", "SV-002-piped", "/srv/server/worktrees/sv/SV-002", "agent:implementer",
                                       model="sonnet")
        rows = self.rows()
        self.assertEqual(rows["SV-001"]["roles"], {})
        self.assertIsNone(rows["SV-001"]["pipelineReview"])
        self.assertEqual(sorted(rows["SV-002"]["roles"]), ["implementer", "planner"])
        self.assertEqual(rows["SV-002"]["roles"]["planner"]["model"], "opus")
        self.assertEqual(set(rows["SV-002"]["roles"]["planner"]), {"model", "at"})
        self.assertIsNone(rows["SV-002"]["pipelineReview"])
        head = "94" * 20
        self.tickets.update("SV-002", {"status": "IN_REVIEW"})
        self.daemon.pipeline.review("SV-002", "APPROVE", head, "agent:reviewer", session="review-1", model="opus")
        row = self.rows()["SV-002"]
        self.assertEqual(row["roles"]["reviewer"]["model"], "opus")
        self.assertEqual(row["pipelineReview"], {"verdict": "APPROVE", "head": head})

    def test_an_active_ticket_is_listed_even_before_any_work(self):
        self.tickets.create("samvision", "started", status="IN_PROGRESS")
        row = self.rows()["SV-001"]
        self.assertIsNone(row["branch"])
        self.assertIsNone(row["pr"])
        self.assertIsNone(row["commits"])

    def test_the_tickets_own_branch_brings_its_commit_count(self):
        self.tickets.create("samvision", "work", status="IN_PROGRESS", branch="SV-001-valuation")
        self.with_branches("samvision", {"SV-001-valuation": {"commits": 4, "head": "abc1234", "at": 1,
                                                              "countOk": True}})
        row = self.rows()["SV-001"]
        self.assertEqual((row["branch"]["name"], row["branch"]["evidence"]), ("SV-001-valuation", "ticket branch"))
        self.assertEqual((row["commits"], row["branch"]["head"]), (4, "abc1234"))

    def test_a_branch_whose_leading_segment_is_the_key_counts_as_evidence(self):
        self.tickets.create("samvision", "work", status="IN_PROGRESS")
        self.with_branches("samvision", {"sv-001-fix": {"commits": 2, "head": "d00d", "at": 1, "countOk": True},
                                         "follow-up-to-SV-001": {"commits": 9, "head": "bad", "at": 2,
                                                                 "countOk": True}})
        row = self.rows()["SV-001"]
        self.assertEqual(row["branch"]["name"], "sv-001-fix")           # leads the segment
        self.assertEqual(row["branch"]["evidence"], "branch named for the ticket")
        self.assertEqual(row["commits"], 2)                              # not the 9 of the mention-only branch

    def test_a_key_mentioned_in_a_branch_name_is_not_an_association(self):
        self.tickets.create("samvision", "work", status="IN_PROGRESS")
        self.with_branches("samvision", {"revert-SV-001": {"commits": 3, "head": "x", "at": 1, "countOk": True}})
        self.assertIsNone(self.rows()["SV-001"]["branch"])

    def test_a_linked_pr_brings_ci_review_and_the_merge_column(self):
        self.tickets.create("samvision", "work", status="IN_REVIEW")
        self.gh.data["samvision"]["prs"] = [pr(103, "SV-001: work", ci="SUCCESS", review="APPROVED")]
        self.poll()
        row = self.rows()["SV-001"]
        self.assertEqual((row["pr"]["number"], row["pr"]["state"]), (103, "OPEN"))
        self.assertEqual((row["ci"], row["review"]), ("PASS", "APPROVED"))
        self.assertEqual(row["merge"], "WAITING FOR JAY")      # automation moved it to READY_TO_MERGE
        self.assertEqual(row["status"], "READY_TO_MERGE")
        self.assertIsNone(row["deploy"])                        # ccd observes no deployments

    def test_failing_checks_read_as_fail(self):
        self.tickets.create("samvision", "work", status="IN_REVIEW")
        self.gh.data["samvision"]["prs"] = [pr(104, "SV-001: work", ci="FAILURE")]
        self.poll()
        row = self.rows()["SV-001"]
        self.assertEqual((row["ci"], row["review"], row["merge"]), ("FAIL", "PENDING", None))

    def test_a_merged_pr_shows_merged_and_verification_pending(self):
        self.tickets.create("samvision", "work", status="IN_REVIEW")
        self.gh.data["samvision"]["prs"] = [pr(105, "SV-001: work")]
        self.poll()
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 105, "title": "SV-001: work", "url": "u",
                                               "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z"}]
        self.poll()
        row = self.rows()["SV-001"]
        self.assertEqual((row["pr"]["state"], row["merge"], row["verify"]), ("MERGED", "MERGED", "PENDING"))

    def test_the_project_filter_narrows_the_view(self):
        self.tickets.create("samvision", "sv work", status="IN_PROGRESS")
        self.tickets.create("gauzemate", "gz work", status="IN_PROGRESS")
        self.assertEqual(sorted(self.rows(project="gauzemate")), ["GZ-001"])

    def test_a_cached_github_row_without_a_number_is_skipped_not_fatal(self):
        self.daemon.gh["samvision"] = {"asOf": 1.0, "error": None,
                                       "data": {"prs": [{"title": "no number"}, pr(107, "SV-001: work")],
                                                "merged": [{"title": "also none"}]}}
        index = self.daemon._pr_index("samvision")
        self.assertEqual(sorted(index), [107])

    def test_an_odd_default_branch_is_refused_not_passed_to_git(self):
        from ccd import sources
        self.assertEqual(sources.branches_ahead("/srv/server/apps/samvisionai", "--upload-pack=touch /tmp/x"), {})
        self.assertEqual(sources.branches_ahead("/srv/server/apps/samvisionai", ""), {})


class TaskCreateInProgress(ApiBase):
    DEV = "d" * 43

    def equip(self, daemon):
        from ccd import security
        daemon.dev_gate = security.DeveloperGate(self.DEV)

    def test_create_with_in_progress_is_refused_for_jay_even_with_developer_unlock_cc197(self):
        # CC-197 (Low finding of the CC-183 review): daemon.py says "Create has no Developer Unlock", so the
        # owner override that PATCH honours must not open this path either.
        sid = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON).json()["session"]
        r = self.post("/api/tasks", {"project": "commandcenter", "title": "x", "status": "IN_PROGRESS"},
                      dict(JSON, **{"x-ccd-actor": "jay", "x-ccd-developer": sid}))
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("only through start", r.json()["error"])
        self.assertEqual(self.get("/api/tasks").json()["tickets"], [])

    def test_create_with_in_progress_is_refused_for_every_actor_cc183(self):
        for actor in ("jay", "agent:coordinator"):
            r = self.post("/api/tasks", {"project": "commandcenter", "title": "x", "status": "IN_PROGRESS"},
                          dict(JSON, **{"x-ccd-actor": actor}))
            self.assertEqual(r.status_code, 409, (actor, r.text))
            self.assertIn("only through start", r.json()["error"])
        self.assertEqual(self.get("/api/tasks").json()["tickets"], [])
        r = self.post("/api/tasks", {"project": "commandcenter", "title": "y", "status": "READY_TO_IMPLEMENT"})
        self.assertEqual(r.status_code, 201, r.text)


class PipelineApi(Automation):
    """The pipeline over HTTP: agent-attributed steps, head-bound approval that survives GitHub polls,
    owner gates only with Developer Unlock, gates in the one Needs Jay queue."""
    DEV = "d" * 43
    key = "SV-056"

    def setUp(self):
        self.enterContext(legacy_plan())    # CC-191: these tickets are planned unsized and need the plan accepted
        super().setUp()

    def equip(self, daemon):
        from ccd import security
        daemon.dev_gate = security.DeveloperGate(self.DEV)
        # CC-178: a handoff head that differs from the poll's is confirmed with one `gh pr view`. Never the real gh;
        # an unscripted read fails (503), so a test that expects none sees it.
        self.gh_calls, self.gh_reply = [], (1, "", "not scripted")
        daemon.gh_cli = lambda args: (self.gh_calls.append(list(args)), self.gh_reply)[1]

    def view_says(self, head):
        self.gh_reply = (0, json.dumps({"headRefOid": head}), "")

    def handoff_rows(self):
        """The handoff written so far and the number of pipeline.handoff events: what a refusal must leave alone."""
        n = self.tickets.db.execute("SELECT COUNT(*) FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                                    "WHERE t.key=? AND e.kind='pipeline.handoff'", (self.key,)).fetchone()[0]
        return self.get(f"/api/tasks/{self.key}/work").json()["handoff"], n

    def step(self, op, body, actor="agent:coordinator", headers=None):
        h = dict(JSON, **{"x-ccd-actor": actor}, **(headers or {}))
        body = seated(op, body, actor, lambda b: self.client.post(
            f"/api/tasks/{self.key}/work/role", content=json.dumps(b), headers=h))     # CC-234
        # CC-138: the fixture tickets here were never sized or reviewed; start's own refusal is tested in
        # test_flow.StartGate and test_start_on_an_unsized_ticket_is_refused_409_and_writes_nothing.
        with legacy_start() if op == "start" else contextlib.nullcontext():
            return self.client.post(f"/api/tasks/{self.key}/work/{op}", content=json.dumps(body), headers=h)

    def test_ui_review_off_needs_developer_unlock_and_on_needs_only_the_lead(self):
        self.ticket("IN_PROGRESS")
        self.assertEqual(self.step("ui-review", {"value": "on", "session": "lead-1"}).status_code, 200)
        self.assertEqual(self.step("ui-review", {"value": "on"}, "agent:implementer").status_code, 403)
        flags = lambda: self.tickets.get("SV-056")["flags"]
        events = lambda: len([e for e in self.get("/api/activity?limit=200").json()["events"]
                              if e["data"].get("kind") == "pipeline.ui_review_set"])
        before = events()
        for actor in ("jay", "agent:coordinator"):
            r = self.step("ui-review", {"value": "off"}, actor)
            self.assertEqual(r.status_code, 403, r.text)
        self.assertIn("needs_ui_review", flags())
        self.assertEqual(events(), before)
        sid = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON).json()["session"]
        r = self.step("ui-review", {"value": "off"}, "jay", {"x-ccd-developer": sid})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("needs_ui_review", flags())

    def unlock(self):
        sid = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}),
                               headers=JSON).json()["session"]
        return {"x-ccd-developer": sid}

    def last_event(self, kind):
        row = self.tickets.db.execute(
            "SELECT e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.key=? AND e.kind=? "
            "ORDER BY e.id DESC LIMIT 1", (self.key, kind)).fetchone()
        return json.loads(row[0])

    def test_cc234_c3_no_actor_header_on_an_agent_seat_op_is_refused_403_and_records_nothing_as_jay(self):
        self.ticket("IN_PROGRESS")
        usage = {"usage": {"model": "claude-opus-5-5", "input_tokens": 10, "output_tokens": 5}}
        head = "96" * 20
        ops = (("handoff", {"done": "x"}), ("role", {"role": "implementer", "session": "dev-1"}),
               ("verify", {"result": "pass", "evidence": "ok"}), ("plan", {"plan": {"summary": "s"}}),
               ("evidence", {"kind": "note", "ref": "r"}), ("finding", {"finding": {"summary": "s"}}),
               ("review", {"verdict": "REQUEST_CHANGES", "head": head, "session": "rev-1"}),
               ("plan-review", {"verdict": "APPROVE", "note": "n", "session": "tr-1"}),
               ("user-check", {"result": "pass", "head": head, "note": "n", "session": "ur-1"}))
        self.assertEqual({op for op, _ in ops}, set(pipeline.AGENT_SEAT_OPS))      # the table is the code's own list
        counts = lambda: [self.tickets.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                          for t in ("ticket_events", "ticket_evidence", "usage_records", "ticket_work")]
        before = counts()
        with mock.patch.object(self.daemon, "_meter_report") as meter:
            for op, body in ops:
                with self.subTest(op=op):
                    # No X-CCD-Actor at all: api.py reads it as jay, and without Developer Unlock that proves nothing.
                    r = self.client.post(f"/api/tasks/{self.key}/work/{op}", content=json.dumps(dict(body, **usage)),
                                         headers=JSON)
                    self.assertEqual(r.status_code, 403, r.text)
                    self.assertIn("Developer Unlock", r.json()["error"])
                    self.assertEqual(counts(), before)      # no event, no evidence row, no usage row, no work row
            self.assertEqual(meter.call_count, 0)           # refused before metering: it costs nothing
            # The same call with an agent actor goes through and is metered (the control: the counts do move).
            r = self.step("role", dict({"role": "implementer", "session": "dev-1"}, **usage), "agent:implementer")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(meter.call_count, 1)
        self.assertGreater(counts()[0], before[0])

    def test_cc234_c3_jay_with_developer_unlock_hands_off_with_pr_and_no_session_as_seat_jay(self):
        self.tickets.create("samvision", "feature", number=56, status="INBOX")
        self.step("plan", {"plan": {"summary": "the feature", "tests": ["unit"]}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "96" * 20
        self.gh_reply = (0, json.dumps({"state": "OPEN", "headRefOid": head, "headRefName": "SV-056-feature",
                                        "title": "SV-056: the feature", "isCrossRepository": False}), "")
        r = self.step("handoff", {"done": "PR open", "pr": "JayDalool/SamVisionAI#7", "head": head}, "jay",
                      self.unlock())
        self.assertEqual(r.status_code, 200, r.text)
        h = self.get(f"/api/tasks/{self.key}/work").json()["handoff"]
        self.assertEqual((h["seat"], h["session"], h["by"]), ("jay", None, "jay"))
        self.assertEqual(self.last_event("pipeline.handoff")["seat"], "jay")

    def test_cc234_every_evidence_event_carries_its_row_id_and_a_jay_row_records_unlock(self):
        self.ticket("IN_PROGRESS")
        r = self.step("evidence", {"kind": "note", "ref": "r1"}, "agent:implementer")
        self.assertEqual(r.status_code, 200, r.text)
        ev = self.last_event("pipeline.evidence")
        rows = self.get(f"/api/tasks/{self.key}/work").json()["evidence"]
        self.assertEqual((ev["evidence"], "unlock" in ev), (rows[-1]["id"], False))
        r = self.step("evidence", {"kind": "note", "ref": "r2"}, "jay", self.unlock())
        self.assertEqual(r.status_code, 200, r.text)
        ev = self.last_event("pipeline.evidence")
        rows = self.get(f"/api/tasks/{self.key}/work").json()["evidence"]
        self.assertEqual((ev["evidence"], ev["unlock"]), (rows[-1]["id"], True))

    def cc174_gone(self, head2="95" * 20, number=95, branch="SV-056-feature", truncated=False, merged=(), asof_old=False,
                   cross_repo=False):
        """CC-174: review APPROVE on #94, then the poll lists only PR `number` (and #94 only as `merged`, if given)."""
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature", "tests": ["unit"]}, "model": "opus"}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)]
        self.poll()
        self.assertEqual(self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"},
                                   "agent:reviewer").json()["status"], "READY_TO_MERGE")
        d = self.gh.data["samvision"]
        if truncated is None:
            d.pop("prsTruncated", None)
        else:
            d["prsTruncated"] = truncated
        d["merged"] = list(merged)
        d["prs"] = [dict(pr(number, "SV-056: the feature again"), headRefName=branch, headRefOid=head2,
                         isCrossRepository=cross_repo)]
        if cross_repo is None:                  # CC-220: None means the field is missing, not a null from GitHub
            d["prs"][0].pop("isCrossRepository")
        if asof_old:
            self.daemon.started += 10 ** 9      # the stored poll then predates this process: nothing moves
        self.poll()

    def cc174_read(self):
        w = self.get("/api/tasks/SV-056/work").json()
        surface = (self.daemon.pipeline._flow(self.tickets.get("SV-056")["id"])["rounds"] or {}).get("surface") or {}
        return w, surface.get("ref")

    def test_cc174_c1_poll_links_the_new_pr_when_the_named_pr_is_gone(self):
        self.cc174_gone()
        w, ref = self.cc174_read()
        self.assertEqual(ref, "JayDalool/SamVisionAI#95")
        self.assertEqual((w["status"], w["review"]["verdict"]), ("IN_REVIEW", None))
        self.poll()
        self.assertEqual(self.cc174_read()[0]["status"], "IN_REVIEW", "the new PR is not promoted by a later poll")

    def test_cc174_no_replacement_when_named_pr_still_open_other_branch_truncated_or_stale(self):
        cases = {"truncated": dict(truncated=True), "no pageInfo": dict(truncated=None),
                 "other branch": dict(branch="elsewhere"), "named PR merged": dict(merged=[
                     {"number": 94, "title": "SV-056: the feature", "url": "u", "baseRefName": "main", "mergedAt": "x"}]),
                 "lower number": dict(number=93), "stale poll": dict(asof_old=True),
                 "fork PR": dict(cross_repo=True)}
        for why, kw in cases.items():
            with self.subTest(why):
                self.setUp()
                self.cc174_gone(**kw)
                w, ref = self.cc174_read()
                self.assertNotEqual(ref, f"JayDalool/SamVisionAI#{kw.get('number', 95)}")
                if why != "named PR merged":        # a merge of the named PR is the merged path's business, not ours
                    self.assertEqual(w["review"]["verdict"], "APPROVE")

    def test_cc220_a_fork_pr_on_the_ticket_branch_is_never_the_replacement(self):
        # CC-220: GitHub gives a fork PR's headRefName without its owner, so the branch check alone let a fork win.
        for why, cross in (("fork", True), ("field missing", None)):
            with self.subTest(why):
                self.setUp()
                self.cc174_gone(cross_repo=cross)
                w, ref = self.cc174_read()
                self.assertNotEqual(ref, "JayDalool/SamVisionAI#95")
                self.assertEqual((w["review"]["verdict"], w["status"]), ("APPROVE", "READY_TO_MERGE"))
                self.poll()
                w2, ref2 = self.cc174_read()
                self.assertNotEqual(ref2, "JayDalool/SamVisionAI#95")
                self.assertEqual((w2["review"]["verdict"], w2["status"]), ("APPROVE", "READY_TO_MERGE"))

    def test_a_ticket_travels_plan_to_done_and_every_step_is_attributed(self):
        self.ticket("INBOX")
        plan = {"summary": "the feature", "tests": ["unit"]}
        self.assertEqual(self.step("plan", {"plan": plan, "model": "opus"}, "agent:planner").json()["status"],
                         "READY_TO_IMPLEMENT")
        r = self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)
        head = "94" * 20
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_MERGE", r.text)
        for _ in range(2):                       # no GitHub approval: must NOT flap back to IN_REVIEW
            self.poll()
            self.assertEqual(self.tickets.get("SV-056")["status"], "READY_TO_MERGE")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature", review="APPROVED"),
                                                 headRefName="SV-056-feature", headRefOid="95" * 20)]
        self.poll()                              # a new head + a stale GitHub approval: never promotes
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        kinds = [e["data"].get("kind") for e in self.get("/api/activity?limit=200").json()["events"]
                 if e["kind"] == "task.pipeline"]
        self.assertIn("pipeline.review_stale", kinds)             # automatic steps reach the event log
        evs = [e for e in self.get("/api/activity?limit=200").json()["events"] if e["kind"] == "task.pipeline"]
        # Who recorded a step goes with it (Slack posts it under that seat); ccd's own poll records none.
        self.assertEqual({e["data"].get("actor") for e in evs if e["data"].get("kind") == "pipeline.review"},
                         {"agent:reviewer"})
        self.assertFalse(any(e["data"].get("actor") for e in evs if e["data"].get("kind") == "pipeline.review_stale"))
        head = "95" * 20
        self.assertEqual(self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer").json()["status"],
                         "READY_TO_MERGE")
        needs = [n for n in self.get("/api/state").json()["needs"] if n.get("ref") == "SV-056"]
        self.assertEqual([n["gate"] for n in needs], ["merge"])
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 94, "title": "SV-056: the feature", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z", "mergeCommit": {"oid": "f" * 40}}]
        self.poll()
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual((w["status"], w["gate"], w["merge"]["sha"]), ("VERIFYING", None, "f" * 40))
        r = self.step("verify", {"result": "pass", "evidence": "health ok"}, "agent:verifier")
        self.assertEqual(r.json()["status"], "DONE", r.text)
        # Closing releases the task's sessions in the background on ccd's loop; read through the API (the loop's
        # thread), never the shared SQLite connection from this test thread, once that has finished.
        wait_sync(lambda: self.get("/api/tasks/SV-056/work").json().get("released") is not None, what="released")
        actors = {e["actor"] for e in self.get("/api/tasks/SV-056").json()["timeline"] if (e.get("kind") or "").startswith("pipeline.")}
        self.assertEqual(actors, {"agent:planner", "agent:coordinator", "agent:reviewer", "agent:verifier",
                                  "system:automation"})

    def to_review_at(self, head, number=56):
        """Plan, start, a PR at `head`, one poll: SV-0<number> is IN_REVIEW. Later steps act on that key."""
        self.key = f"SV-{number:03d}"
        self.tickets.create("samvision", "feature", number=number, status="INBOX")
        self.step("plan", {"plan": {"summary": "the feature", "tests": ["unit"]}}, "agent:planner")
        self.step("start", {"branch": f"{self.key}-feature", "worktree": f"/srv/server/worktrees/sv/{self.key}"})
        self.at_head(head)
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")

    def at_head(self, head):
        n = 100 + int(self.key[-3:])
        self.gh.data["samvision"]["prs"] = [dict(pr(n, f"{self.key}: the feature"), headRefName=f"{self.key}-feature",
                                                 headRefOid=head)]

    def status(self):
        return self.tickets.get(self.key)["status"]

    def test_release_settings_are_jays_with_developer_unlock(self):
        r = self.get("/api/release").json()
        self.assertEqual((r["window"]["weekday"], r["window"]["time"], r["projects"]["samvision"]),
                         (3, "22:00", {"live": False}))
        body = json.dumps({"live": True})
        self.assertEqual(self.client.put("/api/release/projects/samvision", content=body, headers=JSON).status_code, 403)
        dev = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON).json()
        h = dict(JSON, **{"x-ccd-developer": dev["session"]})
        self.addCleanup(lambda: self.daemon.releases.set_live("samvision", False))
        r = self.client.put("/api/release/projects/samvision", content=body, headers=h)
        self.assertEqual((r.status_code, r.json()["projects"]["samvision"]), (200, {"live": True}), r.text)
        self.assertEqual(self.client.put("/api/release/projects/nope", content=body, headers=h).status_code, 404)
        self.assertEqual(self.client.put("/api/release/window", content=json.dumps({"weekday": 9, "time": "22:00"}),
                                         headers=h).status_code, 400)
        self.assertEqual(self.client.put("/api/release/projects/samvision", content=body,
                                         headers=dict(h, **{"x-ccd-actor": "agent:coordinator"})).status_code, 403)

    def test_auto_deploy_switch_is_jays_commandcenter_only_and_committed_before_the_200(self):
        """CC-128 (c1, F2, F4): off by default; Jay with Developer Unlock; its own signed audit row exists when the
        200 arrives; another project is refused; a body with anything else is refused."""
        url = "/api/release/projects/commandcenter/policy"
        self.assertNotIn("autoDeploy", self.get("/api/release").json()["projects"]["samvision"])
        self.assertEqual(self.get("/api/release").json()["projects"]["commandcenter"]["autoDeploy"],
                         {"on": False, "auditId": None, "invalid": None, "reason": None, "available": True})
        on = json.dumps({"on": True})
        self.assertEqual(self.client.put(url, content=on, headers=JSON).status_code, 403)          # no Developer Unlock
        dev = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON).json()
        h = dict(JSON, **{"x-ccd-developer": dev["session"]})
        self.assertEqual(self.client.put(url, content=on, headers=dict(h, **{"x-ccd-actor": "agent:coordinator"})).status_code, 403)
        self.assertEqual(self.client.put("/api/release/projects/samvision/policy", content=on, headers=h).status_code, 409)
        self.assertEqual(self.client.put("/api/release/projects/nope/policy", content=on, headers=h).status_code, 404)
        for bad in ({"on": "yes"}, {"on": True, "x": 1}, {}):
            self.assertEqual(self.client.put(url, content=json.dumps(bad), headers=h).status_code, 400)
        rows = lambda: self.daemon.tasks.db.execute("SELECT summary FROM audit_events WHERE method='SWITCH'").fetchall()  # noqa: E731
        self.assertEqual(rows(), [])                                    # every refusal above wrote nothing
        r = self.client.put(url, content=on, headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        auto = r.json()["projects"]["commandcenter"]["autoDeploy"]
        self.assertTrue(auto["on"])
        self.assertEqual(len(rows()), 1)                                # committed with the 200, not after it
        self.assertEqual(self.client.put(url, content=on, headers=h).status_code, 200)
        self.assertEqual(len(rows()), 1)                                # a repeat writes nothing
        off = self.client.put(url, content=json.dumps({"on": False}), headers=h)
        self.assertFalse(off.json()["projects"]["commandcenter"]["autoDeploy"]["on"])

    def _cc139_mismatch(self):
        """A well-formed Jay row whose signature does not verify with the current token; returns (url, headers, rows)."""
        url = "/api/release/projects/commandcenter/policy"
        sw = self.daemon._autodeploy().switch
        at = int(sw.audit.clock())
        sw.audit.record(actor="jay", verified=True, via="developer", method="SWITCH", path=url,
                        status=200, summary=f"auto-deploy on seq=1 at={at} prev={'0' * 64} sig={'b' * 64}")
        rows = lambda: self.daemon.tasks.db.execute("SELECT id, summary FROM audit_events WHERE method='SWITCH' ORDER BY id").fetchall()  # noqa: E731
        auto = self.get("/api/release").json()["projects"]["commandcenter"]["autoDeploy"]
        self.assertEqual((auto["on"], auto["reason"]), (False, "signature-mismatch"))
        dev = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON).json()
        return url, dict(JSON, **{"x-ccd-developer": dev["session"]}), rows

    def test_cc139_off_over_a_signature_mismatch_record_adds_one_signed_off_row_and_on_then_adds_one_more(self):
        """CC-139 (c1, c2): Off over a mismatch record writes exactly one signed Off row linked to the newest row and
        reads Off with no reason; a later On adds one more; the earlier row is kept."""
        url, h, rows = self._cc139_mismatch()
        before = rows()
        r = self.client.put(url, content=json.dumps({"on": False}), headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        auto = r.json()["projects"]["commandcenter"]["autoDeploy"]
        self.assertEqual((auto["on"], auto["reason"], auto["invalid"]), (False, None, None))
        after = rows()
        self.assertEqual((after[:1], len(after)), (before, 2))
        sw = self.daemon._autodeploy().switch
        m = autodeploy.SWITCH_RE.fullmatch(after[1][1])
        self.assertEqual((m.group(1), m.group(2), m.group(4)), ("off", "2", sw._link(*before[0])))
        r = self.client.put(url, content=json.dumps({"on": True}), headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        auto = r.json()["projects"]["commandcenter"]["autoDeploy"]
        self.assertEqual((auto["on"], auto["reason"]), (True, None))
        self.assertEqual((len(rows()), rows()[:2]), (3, after))
        again = self.get("/api/release").json()["projects"]["commandcenter"]["autoDeploy"]
        self.assertEqual((again["on"], again["reason"]), (True, None))

    def test_cc139_on_directly_over_a_fresh_signature_mismatch_record_adds_one_linked_row(self):
        url, h, rows = self._cc139_mismatch()
        before = rows()
        r = self.client.put(url, content=json.dumps({"on": True}), headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        auto = r.json()["projects"]["commandcenter"]["autoDeploy"]
        self.assertEqual((auto["on"], auto["reason"]), (True, None))
        after = rows()
        self.assertEqual((after[:1], len(after)), (before, 2))
        sw = self.daemon._autodeploy().switch
        m = autodeploy.SWITCH_RE.fullmatch(after[1][1])
        self.assertEqual((m.group(1), m.group(2), m.group(4)), ("on", "2", sw._link(*before[0])))

    def test_the_delivery_flow_over_http_and_the_flow_view(self):
        """Intake, technical review, user check, code review, merge, verify, the closing note; /api/flow shows it."""
        self.tickets.create("samvision", "feature", number=56, status="INBOX", description="Comps miss sold homes")
        r = self.step("intake", {"size": "standard", "criteria": ["Five comps show"], "priority": "HIGH"})
        self.assertEqual((r.status_code, r.json()["status"], r.json()["flow"]["stage"]), (200, "RESEARCHING", "investigate"))
        row = next(t for t in self.get("/api/tasks").json()["tickets"] if t["key"] == "SV-056")
        self.assertEqual((row["size"], row["stage"], row["stale"]), ("standard", "investigate", False))
        self.assertEqual(len(row["route"]), 9)
        self.step("role", {"role": "planner", "session": "inv-1"}, "agent:planner")
        self.step("plan", {"plan": {"summary": "the feature"}, "session": "inv-1"}, "agent:planner")
        r = self.step("plan-review", {"verdict": "APPROVE", "note": "ok", "session": "inv-1"}, "agent:tech-reviewer")
        self.assertEqual(r.status_code, 409, r.text)                               # its own plan
        r = self.step("plan-review", {"verdict": "APPROVE", "note": "ok", "session": "tr-1"}, "agent:tech-reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_IMPLEMENT", r.text)
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        self.at_head(head)
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "cr-1"}, "agent:reviewer")
        self.assertEqual(r.status_code, 409, r.text)                               # the user check comes first
        # CC-104: a pass carries one observation per criterion and a synthetic proof file ccd opens itself.
        proof = make_proof(self.daemon.pipeline.evidence_root, "samvision", self.key, head)
        r = self.step("user-check", {"result": "pass", "head": head, "note": "tried it", "session": "ur-1",
                                     "criteria": seen_marks(["c1"]), "proof": proof}, "agent:user-reviewer")
        self.assertEqual(r.json()["flow"]["stage"], "codeReview", r.text)
        flow = self.get("/api/flow").json()["projects"]
        sv = next(p for p in flow if p["key"] == "samvision")
        self.assertEqual([s["seat"] for s in sv["seats"]], ["lead", "investigator", "techReviewer", "developer",
                                                           "userReviewer", "designReviewer", "codeReviewer", "verifier"])
        self.assertEqual([(t["key"], t["stage"], t["waitingOn"]) for t in sv["inFlight"]],
                         [("SV-056", "codeReview", "reviewer")])
        self.assertEqual(len(sv["inFlight"][0]["route"]), 9)
        self.assertEqual(sv["limits"], {"investigate": {"used": 0, "max": None}, "build": {"used": 0, "max": None}})
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "cr-1"}, "agent:reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_MERGE", r.text)
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 156, "title": "SV-056: the feature", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z", "mergeCommit": {"oid": "f" * 40}}]
        self.poll()
        self.assertEqual(self.status(), "VERIFYING")
        r = self.step("verify", {"result": "pass", "evidence": "health ok"}, "agent:verifier")
        self.assertEqual((r.json()["status"], r.json()["flow"]["waitingOn"]), ("VERIFYING", "lead"), r.text)
        r = self.step("close", {"note": "Comps fixed."})
        self.assertEqual(r.json()["status"], "DONE", r.text)
        kinds = [e["data"].get("kind") for e in self.get("/api/activity?limit=200").json()["events"]
                 if e["kind"] == "task.pipeline"]
        for k in ("pipeline.intake", "pipeline.plan_reviewed", "pipeline.user_checked", "pipeline.closed_note"):
            self.assertIn(k, kinds)

    def _in_review(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature", "tests": ["unit"]}, "model": "opus"}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        return head

    def test_a_refused_review_records_no_usage_and_an_accepted_one_records_one(self):
        # CC-072: usage used to be metered before Pipeline.review validated, so a refused review left a row.
        from ccd import meter
        self.daemon.meter = meter.Meter(self.tickets.db, [])
        rows = lambda: self.tickets.db.execute("SELECT COUNT(*) FROM usage_records").fetchone()[0]
        head = self._in_review()
        self.step("role", {"role": "implementer", "session": "dev-1"}, "agent:implementer")
        usage = {"model": "claude-haiku-5-5", "inputTokens": 100, "outputTokens": 10}
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            for session in (None, "", "   ", "dev-1"):
                body = {"verdict": verdict, "head": head, "usage": usage}
                if session is not None:
                    body["session"] = session
                r = self.step("review", body, "agent:reviewer")
                self.assertIn(r.status_code, (400, 409), (verdict, session, r.text))
                self.assertEqual(rows(), 0, (verdict, session))
        r = self.step("review", {"verdict": "REQUEST_CHANGES", "head": head, "session": "review-1", "usage": usage},
                      "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(rows(), 1)

    def test_a_metering_error_after_an_accepted_review_leaves_the_review_standing(self):
        from ccd import meter
        m = meter.Meter(self.tickets.db, [])
        m.report = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("meter down"))
        self.daemon.meter = m
        head = self._in_review()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1",
                                 "usage": {"model": "claude-haiku-5-5", "inputTokens": 1, "outputTokens": 1}},
                      "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.tickets.get("SV-056")["status"], "READY_TO_MERGE")

    def test_rework_returns_to_review_only_on_a_new_head(self):
        a, b = "94" * 20, "95" * 20
        for number, actor in ((56, "agent:coordinator"), (57, "jay")):
            with self.subTest(actor=actor):
                self.to_review_at(a, number)
                r = self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
                self.assertEqual(r.status_code, 200, r.text)
                r = self.step("rework", {"reason": "fix the findings"}, actor)
                self.assertEqual((r.status_code, r.json()["status"]), (200, "IN_PROGRESS"), r.text)
                for _ in range(2):                                  # the same head: no new work to review
                    self.poll()
                    self.assertEqual(self.status(), "IN_PROGRESS")
                self.at_head(b)
                self.poll()
                self.assertEqual(self.status(), "IN_REVIEW")
                last = self.tickets.last_status_event(self.key)
                self.assertEqual((last["actor"], last["from"], last["to"]), ("system:automation", "IN_PROGRESS", "IN_REVIEW"))
                self.assertIn(b[:7], last["trigger"])
                r = self.step("review", {"verdict": "APPROVE", "head": b, "session": "review-2"}, "agent:reviewer")
                self.assertEqual((r.status_code, r.json()["status"]), (200, "READY_TO_MERGE"), r.text)

    def test_a_stale_poll_of_a_reworked_ticket_does_not_reach_review(self):
        # CC-112 c2: the ordering check runs before the move to review, so a response fetched before the one already
        # applied cannot send a reworked ticket back to review on its own.
        a, b = "94" * 20, "95" * 20
        self.to_review_at(a)
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
        self.step("rework", {"reason": "fix the findings"}, "agent:coordinator")
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.at_head(b)
        with mock.patch("ccd.daemon._now", return_value=1.0):     # fetched long before the poll applied above
            self.poll()
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.poll()                                               # a current response moves it as before
        self.assertEqual(self.status(), "IN_REVIEW")

    def test_rework_from_blocked_is_not_undone_by_the_next_poll(self):
        a = "94" * 20
        self.to_review_at(a)
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
        r = self.step("block", {"reason": "waiting on a decision"})
        self.assertEqual(r.json()["status"], "BLOCKED", r.text)
        r = self.step("rework", {"reason": "fix it"})
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)
        self.poll()                                                 # from BLOCKED, so from != IN_REVIEW
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.at_head("95" * 20)
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")

    def test_a_second_rework_at_an_unreviewed_head_is_not_reversed(self):
        a, b, c = "94" * 20, "95" * 20, "96" * 20
        self.to_review_at(a)
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
        self.step("rework", {"reason": "first"})
        self.at_head(b)
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")                 # b was never reviewed
        r = self.step("rework", {"reason": "second, before any review of b"})
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)
        for _ in range(2):                                           # b != the reviewed head a, but b is known
            self.poll()
            self.assertEqual(self.status(), "IN_PROGRESS")
        self.at_head(c)
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertIn(c[:7], self.tickets.last_status_event("SV-056")["trigger"])

    def test_an_unrelated_open_pr_does_not_undo_a_rework(self):
        a = "94" * 20
        self.to_review_at(a)
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
        self.tickets.link("SV-056", "github", "pr", "JayDalool/SamVisionAI#300",
                          "https://github.com/JayDalool/SamVisionAI/pull/300", "notes", "jay")
        self.gh.data["samvision"]["prs"].append(
            dict(pr(300, "unrelated notes"), headRefName="notes", headRefOid="c3" * 20))
        self.poll()                                                  # ccd sees both PRs open
        self.assertEqual(self.status(), "IN_REVIEW")
        self.step("rework", {"reason": "fix it"})                    # both open PRs are recorded with the rework
        for _ in range(2):
            self.poll()
            self.assertEqual(self.status(), "IN_PROGRESS")

    def blocked_rework_at(self, a, b):
        """CC-164: reviewed at a, BLOCKED, the fix b pushed and polled while blocked, then the lead's rework: ccd
        records b as already seen, so no poll alone returns the ticket to review."""
        self.to_review_at(a)
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
        self.step("block", {"reason": "waiting on a decision"})
        self.at_head(b)
        self.poll()
        r = self.step("rework", {"reason": "fix it"})
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)
        for _ in range(2):
            self.poll()
            self.assertEqual(self.status(), "IN_PROGRESS")

    def handoff(self, head):
        return self.step("handoff", {"done": "fix pushed", "next": "review", "head": head}, "agent:implementer")

    def test_a_handoff_at_the_pr_head_returns_a_reworked_ticket_to_review(self):
        a, b = "94" * 20, "95" * 20
        self.blocked_rework_at(a, b)
        self.assertEqual(self.handoff(b).status_code, 200)
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertIn(b[:7], self.tickets.last_status_event(self.key)["trigger"])
        r = self.step("review", {"verdict": "REQUEST_CHANGES", "head": b, "session": "review-2"}, "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)               # c2: the board takes a review at that head
        self.step("rework", {"reason": "again"})
        self.assertEqual(self.status(), "IN_PROGRESS")

    def test_a_stale_handoff_head_does_not_move_a_reworked_ticket(self):
        a, b = "94" * 20, "95" * 20
        self.blocked_rework_at(a, b)
        self.view_says(b)                       # GitHub agrees with the poll: a and 96.. are not the PR's head
        before = self.handoff_rows()
        for stale in (a, "96" * 20):
            r = self.handoff(stale)
            self.assertEqual(r.status_code, 409, r.text)      # CC-178: refused, no longer stored
            self.assertEqual(self.handoff_rows(), before)
            self.poll()
            self.assertEqual(self.status(), "IN_PROGRESS")
        self.assertEqual(self.handoff(b).status_code, 200)    # the poll's own head: no read needed
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")

    def test_a_handoff_head_that_is_not_the_linked_pr_head_is_refused_and_writes_nothing(self):
        a = "94" * 20
        self.to_review_at(a)
        self.view_says(a)
        before = self.handoff_rows()
        r = self.handoff("96" * 20)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("nothing was written", r.json()["error"] if "error" in r.json() else r.text)
        self.assertEqual(self.handoff_rows(), before)
        self.assertEqual(len(self.gh_calls), 1)

    def test_a_handoff_at_the_linked_pr_head_is_accepted_without_a_github_read(self):
        a = "94" * 20
        self.to_review_at(a)
        self.assertEqual(self.handoff(a).status_code, 200)
        self.assertEqual(self.handoff_rows()[0]["head"], a)
        self.assertEqual(self.gh_calls, [])

    def test_a_just_pushed_head_the_poll_has_not_seen_is_accepted_after_one_fresh_read(self):
        a, b = "94" * 20, "95" * 20
        self.to_review_at(a)
        self.view_says(b)
        self.assertEqual(self.handoff(b).status_code, 200)
        self.assertEqual(self.handoff_rows()[0]["head"], b)
        self.assertEqual(self.gh_calls, [["gh", "pr", "view", "156", "--repo", self.gh_calls[0][5], "--json",
                                          "headRefOid"]])

    def test_a_failed_fresh_read_refuses_with_503_and_writes_nothing(self):
        a = "94" * 20
        self.to_review_at(a)
        before = self.handoff_rows()
        for reply in ((1, "", "gh: token ghp_SECRETTEXT"), (124, "", "timed out"), (0, "not json", ""),
                      (0, "[]", ""), (0, "{}", ""), (0, json.dumps({"headRefOid": "ABC"}), "")):
            with self.subTest(reply=reply):
                self.gh_reply = reply
                r = self.handoff("96" * 20)
                self.assertEqual(r.status_code, 503, r.text)
                self.assertNotIn("SECRETTEXT", r.text)        # CC-106: no gh text in the reply
                self.assertEqual(self.handoff_rows(), before)

    def test_a_handoff_head_with_no_linked_pr_is_unchanged(self):
        self.key = "SV-056"
        self.tickets.create("samvision", "feature", number=56, status="INBOX")
        self.step("plan", {"plan": {"summary": "the feature", "tests": ["unit"]}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        self.assertEqual(self.handoff("96" * 20).status_code, 200)
        self.assertEqual(self.gh_calls, [])

    def test_a_handoff_without_head_makes_no_check_and_no_read(self):
        self.to_review_at("94" * 20)
        r = self.step("handoff", {"done": "nothing pushed"}, "agent:implementer")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.gh_calls, [])

    def test_the_security_engineer_and_a_paused_project_are_refused_before_any_read(self):
        a = "94" * 20
        self.to_review_at(a)
        before = self.handoff_rows()
        r = self.step("handoff", {"done": "x", "head": "96" * 20}, "agent:security-engineer")
        self.assertEqual(r.status_code, 403, r.text)
        with mock.patch.object(registry, "paused", return_value="on hold"):
            r = self.handoff("96" * 20)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(self.handoff_rows(), before)

    def test_several_unpinned_prs_pass_any_of_their_heads_and_make_no_read(self):
        a, c = "94" * 20, "97" * 20
        self.to_review_at(a)
        self.gh.data["samvision"]["prs"].append(
            dict(pr(300, f"{self.key}: the second PR"), headRefName=f"{self.key}-second", headRefOid=c))
        self.poll()
        self.assertEqual(len(self.daemon._ticket_prs(self.tickets.get(self.key))), 2)
        before = self.handoff_rows()
        self.assertEqual(self.handoff("96" * 20).status_code, 409)
        self.assertEqual(self.handoff_rows(), before)
        self.assertEqual(self.handoff(c).status_code, 200)
        self.assertEqual(self.handoff(a).status_code, 200)
        self.assertEqual(self.gh_calls, [])

    def test_a_handoff_before_the_rework_does_not_count(self):
        a, b = "94" * 20, "95" * 20
        self.to_review_at(a)
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
        self.step("block", {"reason": "waiting on a decision"})
        self.at_head(b)
        self.poll()
        self.handoff(b)
        self.step("rework", {"reason": "fix it"})
        for _ in range(2):
            self.poll()
            self.assertEqual(self.status(), "IN_PROGRESS")

    def test_cc223_a_review_head_with_a_trailing_newline_is_refused_and_writes_no_verdict(self):
        head = "94" * 20
        self.to_review_at(head)
        r = self.step("review", {"verdict": "APPROVE", "head": head + "\n", "session": "review-1"}, "agent:reviewer")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIsNone(self.get(f"/api/tasks/{self.key}/work").json()["review"]["verdict"])
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)

    def test_a_handoff_head_must_be_the_full_lowercase_sha_and_a_bad_one_writes_nothing(self):
        self.to_review_at("94" * 20)
        work = lambda: self.get(f"/api/tasks/{self.key}/work").json()
        before = work()["handoff"]
        # CC-223: "$" matches before a final newline, so a 40-hex head plus "\n" passed the old match() check.
        for bad in ("abc1234", "G" * 40, "AB" * 20, 7, "94" * 20 + "\n"):
            r = self.handoff(bad)
            self.assertEqual(r.status_code, 400, (bad, r.text))
        self.assertEqual(work()["handoff"], before)
        # CC-223: a bad head is refused before any GitHub read (offline: gh_cli is the scripted fake, never gh).
        self.assertEqual(self.gh_calls, [])
        r = self.step("handoff", {"head": "94" * 20}, "agent:implementer")
        self.assertEqual(r.status_code, 400, r.text)                # a head alone is not a handoff
        self.assertEqual(self.handoff("94" * 20).status_code, 200)
        data = self.tickets.db.execute(
            "SELECT e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.key=? AND e.kind="
            "'pipeline.handoff' ORDER BY e.id DESC LIMIT 1", (self.key,)).fetchone()[0]
        # CC-234: the event also names the seat and the session the handoff was written under.
        self.assertEqual(json.loads(data), {"head": "94" * 20, "seat": "implementer", "session": "implementer-t1"})
        self.assertEqual(work()["handoff"]["head"], "94" * 20)

    def test_a_replacement_pr_returns_a_reworked_ticket_to_review(self):
        a = "94" * 20
        self.to_review_at(a)
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": a, "session": "review-1"}, "agent:reviewer")
        self.step("rework", {"reason": "start over"})
        self.poll()
        self.assertEqual(self.status(), "IN_PROGRESS")
        replacement = dict(pr(301, "SV-056: the feature again"), headRefName="SV-056-again", headRefOid="d4" * 20)
        self.gh.data["samvision"]["prs"] = [replacement]             # the old PR closed, a new one opened
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertIn("after rework", self.tickets.last_status_event("SV-056")["trigger"])

    def test_jay_status_edit_still_wins_on_a_pipeline_ticket(self):
        self.to_review_at("94" * 20)
        r = self.patch({"status": "IN_PROGRESS"}, "jay", self.unlock())      # Jay's manual edit: no trigger
        self.assertEqual((r.status_code, r.json()["status"]), (200, "IN_PROGRESS"), r.text)
        self.assertIsNone(self.tickets.last_status_event("SV-056")["trigger"])
        self.at_head("95" * 20)                                              # even a new head does not undo it
        self.poll()
        self.assertEqual(self.status(), "IN_PROGRESS")

    def test_a_new_pr_head_invalidates_the_approval(self):
        self.ticket("IN_REVIEW")
        self.tickets.link("SV-056", "github", "pr", "JayDalool/SamVisionAI#94", "https://github.com/JayDalool/SamVisionAI/pull/94", "t", "jay")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"))]
        self.poll()
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefOid="a" * 40)]
        self.poll()
        self.assertEqual(self.step("review", {"verdict": "APPROVE", "head": "a" * 40, "session": "review-1"}, "agent:reviewer")
                         .json()["status"], "READY_TO_MERGE")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefOid="b" * 40)]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")

    def test_owner_gates_need_jay_with_developer_unlock(self):
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"labels": ["migration"]}, "jay")
        self.assertEqual(self.step("plan", {"plan": {"summary": "x"}}, "agent:planner").json()["gate"], "plan")
        self.assertEqual(self.step("confirm", {"gate": "plan"}, "jay").status_code, 403)          # no unlock
        sid = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON).json()["session"]
        dev = {"x-ccd-developer": sid}
        self.assertEqual(self.step("confirm", {"gate": "plan"}, "agent:coordinator", dev).status_code, 403)  # not Jay
        r = self.step("confirm", {"gate": "plan"}, "jay", dev)
        self.assertEqual((r.status_code, r.json()["status"]), (200, "READY_TO_IMPLEMENT"))

    def test_samvision_and_mfe_plan_approvals_stay_on_the_original_ticket(self):
        headers = dict(JSON, **self.unlock())
        for project in ("samvision", "mfe"):
            t, _ = self.tickets.create(project, "Test decision", needs_jay=True)
            key = t["key"]
            self.daemon.pipeline.plan(key, {"summary": "Decision", "risk": "high"}, "agent:planner")
            path = f"/api/tasks/{key}/work/confirm"
            self.assertEqual(self.post(path, {"gate": "plan"}).status_code, 403)
            r = self.post(path, {"gate": "plan"}, headers=headers)
            self.assertEqual(r.status_code, 200, r.text)
            work = self.daemon.task_work(key)
            self.assertEqual((work["key"], work["gate"], work["planState"]), (key, None, "accepted"))


    def test_review_refuses_a_ticket_with_several_open_prs(self):
        self.ticket("IN_REVIEW")
        for n in (94, 95):
            self.tickets.link("SV-056", "github", "pr", f"JayDalool/SamVisionAI#{n}",
                              f"https://github.com/JayDalool/SamVisionAI/pull/{n}", "t", "jay")
        self.gh.data["samvision"]["prs"] = [dict(pr(94)), dict(pr(95))]
        self.poll()
        self.assertEqual(self.step("review", {"verdict": "APPROVE", "head": "a" * 40, "session": "review-1"}, "agent:reviewer").status_code, 409)

    def test_a_gate_is_one_needs_jay_item_even_with_a_flag(self):
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"needs_jay": True}, "jay")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        st = self.get("/api/state").json()
        mine = [n for n in st["needs"] if n.get("ref") == "SV-056"]
        self.assertEqual([n["kind"] for n in mine], ["gate"])

    def unlock(self):
        sid = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON).json()["session"]
        return {"x-ccd-developer": sid}

    def patch(self, body, actor="agent:coordinator", headers=None):
        h = dict(JSON, **{"x-ccd-actor": actor}, **(headers or {}))
        return self.client.patch("/api/tasks/SV-056", content=json.dumps(body), headers=h)

    def test_a_pipeline_ticket_never_jumps_a_gate_through_a_plain_edit(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        # (b) no status jump: not by an agent, not by Jay without Developer Unlock
        for actor in ("agent:coordinator", "jay"):
            self.assertEqual(self.patch({"status": "READY_TO_MERGE"}, actor).status_code, 409, actor)
        self.assertEqual(self.tickets.get("SV-056")["status"], "READY_TO_IMPLEMENT")
        r = self.patch({"status": "BLOCKED"}, "jay", self.unlock())                    # Jay's explicit override
        self.assertEqual((r.status_code, r.json()["status"]), (200, "BLOCKED"))
        self.assertEqual(self.patch({"priority": "HIGH"}).status_code, 200)            # ordinary fields still edit

    def test_an_open_gate_cannot_be_dodged_by_editing_what_opened_it(self):
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"labels": ["migration"]}, "jay")
        self.assertEqual(self.step("plan", {"plan": {"summary": "x"}}, "agent:planner").json()["gate"], "plan")
        # (c) drop the label, then re-plan: refused, and a re-plan never closes Jay's gate
        for body in ({"labels": []}, {"type": "DOCS"}, {"needs_jay": False}):
            self.assertEqual(self.patch(body).status_code, 409, body)
        self.tickets.update("SV-056", {"labels": []}, "jay")                            # even if it changed anyway…
        w = self.step("plan", {"plan": {"summary": "v2"}}, "agent:planner").json()
        self.assertEqual((w["gate"], w["planState"], w["status"]), ("plan", "proposed", "RESEARCHING"))

    def test_a_fix_pr_after_a_failed_verification_needs_review_and_merge_again(self):
        # CC-117: the merged nodes carry their head and Jay OKs each merge, as in the real flow (samvision is
        # `merge: owner`), so the zero-flag assertion below keeps testing the same thing. MERGED_94 is shared, so copy it.
        merged_94 = [dict(m, headRefOid="94" * 20) for m in self.MERGED_94]
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)]
        self.poll()
        self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = merged_94
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "VERIFYING")
        w = self.get("/api/tasks/SV-056/work").json()                    # CC-117 T15: the poll passes the head through
        self.assertEqual((w["merge"]["head"], w["merge"]["allowedBy"]), (head, "jay:ui"))
        self.assertEqual(self.step("verify", {"result": "fail", "evidence": "health 500"}, "agent:verifier").json()["status"],
                         "BLOCKED")
        r = self.step("rework", {"reason": "fix the 500"})
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)
        # the fix goes up as a NEW PR #97; #94 is still among GitHub's recently merged PRs
        head97 = "97" * 20
        self.gh.data["samvision"]["prs"] = [dict(pr(97, "SV-056: fix the 500"), headRefName="SV-056-feature",
                                                 headRefOid=head97)]
        for _ in range(2):
            self.poll()
            self.assertEqual(self.get("/api/tasks/SV-056/work").json()["status"], "IN_REVIEW")
        r = self.step("verify", {"result": "pass", "evidence": "looks fine"}, "agent:verifier")
        self.assertEqual(r.status_code, 409, r.text)
        # #97 is approved at its head, then merged: VERIFYING once, the merge record is #97
        self.assertEqual(self.step("review", {"verdict": "APPROVE", "head": head97, "session": "review-2"},
                                   "agent:reviewer").json()["status"], "READY_TO_MERGE")
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 97, "title": "SV-056: fix the 500", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-05T00:00:00Z",
                                                "mergeCommit": {"oid": "e" * 40}, "headRefOid": head97}] + merged_94
        for _ in range(2):
            self.poll()
            w = self.get("/api/tasks/SV-056/work").json()
            self.assertEqual(w["status"], "VERIFYING")
            self.assertEqual(w["merge"]["pr"], "JayDalool/SamVisionAI#97")
        unreviewed = [e for e in self.get("/api/activity?limit=200").json()["events"] if e["kind"] == "task.pipeline"
                      and e["data"].get("kind") == "pipeline.unreviewed_merge"]
        self.assertEqual(unreviewed, [])

    def test_t3_a_linked_pr_merged_at_a_head_jay_ok_d_for_another_pr_is_nobody(self):
        """CC-117 T3: two linked PRs share one head. Jay OK'd #94 at that head; #95 merges at it. His OK names #94, so
        the merge of #95 is `nobody` and flagged (an OK for one PR must not pass for another at the same head)."""
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        a = dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)
        b = dict(pr(95, "SV-056: the feature, again"), headRefName="SV-056-feature-b", headRefOid=head)
        self.gh.data["samvision"]["prs"] = [a]
        self.poll()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_MERGE", r.text)
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = [a, b]                      # #95 is opened at the same head and links by key
        self.poll()
        other = "JayDalool/SamVisionAI#95"
        self.gh.data["samvision"]["prs"] = [a]
        self.gh.data["samvision"]["merged"] = [{"number": 95, "title": "SV-056: merged", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z",
                                                "mergeCommit": {"oid": "f" * 40}, "headRefOid": head}]
        self.poll()
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual((w["status"], w["merge"]["pr"]), ("VERIFYING", other))
        self.assertEqual((w["merge"]["allowedBy"], w["merge"]["reviewed"], w["merge"]["head"]), ("nobody", False, head))
        # #94 never merged, so there is no reviewed anchor; the unreviewed merge of #95 must not become one (CC-075).
        self.assertIsNone(w["merge"]["reviewedPr"])
        flagged = [e for e in self.get("/api/activity?limit=200").json()["events"] if e["kind"] == "task.pipeline"
                   and e["data"].get("kind") == "pipeline.unreviewed_merge"]
        self.assertEqual(len(flagged), 1, flagged)
        self.assertEqual(flagged[0]["severity"], "action")

    def _same_head_second_pr(self):
        """CC-152: PR #94 is approved at a head and Jay OK'd it; #94 is replaced by #95 at the same head."""
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        a = dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)
        b = dict(pr(95, "SV-056: the feature, again"), headRefName="SV-056-feature-b", headRefOid=head)
        self.gh.data["samvision"]["prs"] = [a]
        self.poll()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_MERGE", r.text)
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = [b]
        self.poll()
        return head, a, b

    def test_cc152_c1_a_fresh_approval_of_another_pr_at_the_same_head_opens_a_new_merge_gate(self):
        head, a, b = self._same_head_second_pr()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-2"}, "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual(w["status"], "READY_TO_MERGE")
        self.assertEqual(w["gate"], "merge")
        self.assertNotIn(f"merge:{head}", w["confirmed"])
        mine = [n for n in self.get("/api/state").json()["needs"] if n.get("ref") == "SV-056"]
        self.assertEqual([n["kind"] for n in mine], ["gate"])

    def test_cc152_c2_an_approval_of_the_same_pr_at_the_same_head_keeps_jays_ok(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        a = dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)
        self.gh.data["samvision"]["prs"] = [a]
        self.poll()
        self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        before = self.get("/api/tasks/SV-056/work").json()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-2"}, "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertIn(f"merge:{head}", w["confirmed"])
        self.assertEqual((w["status"], w["gate"]), (before["status"], before["gate"]))

    def test_cc152_c3_after_jay_confirms_the_new_gate_the_merge_is_allowed_by_jay_and_not_flagged(self):
        head, a, b = self._same_head_second_pr()
        self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-2"}, "agent:reviewer")
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 95, "title": "SV-056: merged", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z",
                                                "mergeCommit": {"oid": "f" * 40}, "headRefOid": head}]
        self.poll()
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual((w["status"], w["merge"]["pr"]), ("VERIFYING", "JayDalool/SamVisionAI#95"))
        self.assertEqual((w["merge"]["allowedBy"], w["merge"]["reviewed"]), ("jay:ui", True))
        flagged = [e for e in self.get("/api/activity?limit=200").json()["events"] if e["kind"] == "task.pipeline"
                   and e["data"].get("kind") == "pipeline.unreviewed_merge"]
        self.assertEqual(flagged, [])

    def test_cc152_c4_a_replacement_pr_at_another_head_and_back_never_inherits_the_old_ok(self):
        """CC-152 review: A at H1 is approved and Jay OK'd it; B replaces A at H2; C replaces B at H1. The OK given to
        A must not reach C, and B returning to H1 must not pass either."""
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        h1, h2 = "94" * 20, "95" * 20
        a = dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=h1)
        b = dict(pr(95, "SV-056: again"), headRefName="SV-056-feature-b", headRefOid=h2)
        c = dict(pr(96, "SV-056: and again"), headRefName="SV-056-feature-c", headRefOid=h1)
        self.gh.data["samvision"]["prs"] = [a]
        self.poll()
        self.step("review", {"verdict": "APPROVE", "head": h1, "session": "review-1"}, "agent:reviewer")
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = [b]
        self.poll()
        self.step("review", {"verdict": "APPROVE", "head": h2, "session": "review-2"}, "agent:reviewer")
        self.gh.data["samvision"]["prs"] = [c]
        self.poll()
        r = self.step("review", {"verdict": "APPROVE", "head": h1, "session": "review-3"}, "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertNotIn(f"merge:{h1}", w["confirmed"])
        self.assertEqual((w["status"], w["gate"]), ("READY_TO_MERGE", "merge"))
        # B (same ticket, new PR) back at H1 after a review at H2 is a change of head too: no inherited OK.
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = [b]
        self.poll()
        self.step("review", {"verdict": "APPROVE", "head": h2, "session": "review-4"}, "agent:reviewer")
        self.gh.data["samvision"]["prs"] = [dict(b, headRefOid=h1)]
        self.poll()
        self.step("review", {"verdict": "APPROVE", "head": h1, "session": "review-5"}, "agent:reviewer")
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertNotIn(f"merge:{h1}", w["confirmed"])
        self.assertEqual(w["gate"], "merge")

    def test_cc152_c5_a_replacement_pr_with_red_ci_holds_no_pending_merge_gate(self):
        """CC-152 review: the gate opened for A must not stay on B when B's CI is red."""
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        a = dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)
        b = dict(pr(95, "SV-056: again", ci="FAILURE"), headRefName="SV-056-feature-b", headRefOid=head)
        self.gh.data["samvision"]["prs"] = [a]
        self.poll()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_MERGE", r.text)
        self.assertEqual(self.get("/api/tasks/SV-056/work").json()["gate"], "merge")
        self.gh.data["samvision"]["prs"] = [b]
        self.poll()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-2"}, "agent:reviewer")
        self.assertEqual(r.status_code, 200, r.text)
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual(w["status"], "IN_REVIEW")
        self.assertIsNone(w["gate"])

    def test_a_merge_node_whose_merge_commit_is_not_an_object_still_records_who_allowed_it(self):
        """CC-117: a merged node whose mergeCommit is a string, not an object, must not raise after the ticket moved to
        VERIFYING (that left the merge with no allowedBy record): the merge is recorded, with no commit id."""
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "the feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-feature", "worktree": "/srv/server/worktrees/sv/SV-056"})
        head = "94" * 20
        a = dict(pr(94, "SV-056: the feature"), headRefName="SV-056-feature", headRefOid=head)
        b = dict(pr(95, "SV-056: the feature, again"), headRefName="SV-056-feature-b", headRefOid=head)
        self.gh.data["samvision"]["prs"] = [a]
        self.poll()
        r = self.step("review", {"verdict": "APPROVE", "head": head, "session": "review-1"}, "agent:reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_MERGE", r.text)
        self.daemon.pipeline.confirm("SV-056", "merge", "jay")
        self.gh.data["samvision"]["prs"] = [a, b]                      # #95 is opened at the same head and links by key
        self.poll()
        other = "JayDalool/SamVisionAI#95"
        self.gh.data["samvision"]["prs"] = [a]
        self.gh.data["samvision"]["merged"] = [{"number": 95, "title": "SV-056: merged", "url": "u",
                                                "baseRefName": "main", "mergedAt": "2026-10-03T00:00:00Z",
                                                "mergeCommit": "not-an-object", "headRefOid": head}]
        self.poll()
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual((w["status"], w["merge"]["pr"]), ("VERIFYING", other))
        self.assertEqual((w["merge"]["allowedBy"], w["merge"]["reviewed"], w["merge"]["head"]), ("nobody", False, head))
        self.assertIsNone(w["merge"]["sha"])
        # #94 never merged, so there is no reviewed anchor; the unreviewed merge of #95 must not become one (CC-075).
        self.assertIsNone(w["merge"]["reviewedPr"])
        flagged = [e for e in self.get("/api/activity?limit=200").json()["events"] if e["kind"] == "task.pipeline"
                   and e["data"].get("kind") == "pipeline.unreviewed_merge"]
        self.assertEqual(len(flagged), 1, flagged)
        self.assertEqual(flagged[0]["severity"], "action")

    def test_stack_and_unknown_target_cannot_advance_a_linked_ticket(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "Feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-parent", "worktree": "/srv/w/SV-056"})
        git = self.gh.data["samvision"]
        parent = dict(pr(278, "SV-056: delivery"), baseRefName="main", headRefName="SV-056-parent")
        child = dict(pr(279, "SV-056: follow-up"), baseRefName="SV-056-parent", headRefName="SV-056-child")
        git["prs"] = [parent, child]
        self.poll()
        work = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual(work["status"], "IN_REVIEW")

        git["prs"] = [parent]
        git["merged"] = [{"number": 279, "title": child["title"], "url": child["url"], "mergedAt": "2026-10-03T00:00:00Z",
                          "baseRefName": "SV-056-parent", "mergeCommit": {"oid": "c" * 40}}]
        self.poll()
        work = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual(work["status"], "IN_REVIEW")
        self.assertIsNone(work["merge"])

        git["prs"] = []
        git["merged"] = [{"number": 278, "title": parent["title"], "url": parent["url"], "mergedAt": "2026-10-03T00:00:00Z"}]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")

        git["merged"][0]["baseRefName"] = "main"
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "VERIFYING")

    def test_a_stacked_pr_merged_before_it_was_seen_is_related_work_and_moves_nothing(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "Feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-parent", "worktree": "/srv/w/SV-056"})
        git = self.gh.data["samvision"]
        git["merged"] = [{"number": 281, "title": "SV-056: stacked part", "url": "u", "mergedAt": "2026-10-03T00:00:00Z",
                          "baseRefName": "SV-056-parent", "mergeCommit": {"oid": "c" * 40}}]
        for _ in range(2):                                                    # idempotent across polls
            self.poll()
        t = self.tickets.get("SV-056")
        self.assertEqual(t["status"], "IN_PROGRESS")
        self.assertEqual([lk["ref"] for lk in t["links"] if lk["kind"] == "pr"], ["JayDalool/SamVisionAI#281"])
        linked = [e for e in self.get("/api/activity?limit=200").json()["events"]
                  if e["kind"] == "task.updated" and "281" in e["text"] and "linked" in e["text"]]
        self.assertEqual(len(linked), 1)

    def test_a_stacked_pr_merged_before_its_first_poll_links_by_head_branch_only(self):
        # CC-076 round 3: the title names no ticket; only the head branch does. It links, and moves nothing.
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "Feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-parent", "worktree": "/srv/w/SV-056"})
        git = self.gh.data["samvision"]
        git["merged"] = [{"number": 282, "title": "Stacked part", "url": "u", "mergedAt": "2026-10-03T00:00:00Z",
                          "baseRefName": "SV-056-parent", "headRefName": "SV-056-child",
                          "mergeCommit": {"oid": "c" * 40}}]
        for _ in range(2):
            self.poll()
        t = self.tickets.get("SV-056")
        self.assertEqual(t["status"], "IN_PROGRESS")
        self.assertEqual([lk["ref"] for lk in t["links"] if lk["kind"] == "pr"], ["JayDalool/SamVisionAI#282"])

    def test_a_different_linked_pr_merging_into_main_moves_the_ticket_and_flags_it_unreviewed(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "Feature"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-a", "worktree": "/srv/w/SV-056"})
        git = self.gh.data["samvision"]
        git["prs"] = [dict(pr(278, "SV-056: delivery"), headRefName="SV-056-a")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")
        git["prs"] = []
        git["merged"] = [{"number": 279, "title": "SV-056: other path", "url": "u", "mergedAt": "2026-10-03T00:00:00Z",
                          "baseRefName": "main", "mergeCommit": {"oid": "d" * 40}}]
        self.tickets.link("SV-056", "github", "pr", "JayDalool/SamVisionAI#279", "https://x/279", "x",
                          "system:automation")
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "VERIFYING")
        kinds = [e["data"].get("kind") for e in self.get("/api/activity?limit=200").json()["events"]
                 if e["kind"] == "task.pipeline"]
        self.assertIn("pipeline.unreviewed_merge", kinds)

    def test_no_cap_on_agent_work_and_no_build_limit(self):
        # c15: six tickets in work do not queue a new one, and a third build starts too (no lane limit, Jay 2026-11-26).
        for n in range(1, 7):
            self.tickets.create("samvision", f"busy {n}", number=100 + n, status="RESEARCHING")
        agent = {"x-ccd-actor": "agent:coordinator"}
        made = self.post("/api/tasks", {"project": "samvision", "title": "new idea", "status": "RESEARCHING"},
                         headers=dict(JSON, **agent))
        self.assertEqual((made.status_code, made.json()["status"]), (201, "RESEARCHING"), made.text)
        self.assertNotIn("queued", made.json())
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"description": "do it"}, "jay")
        r = self.step("intake", {"size": "standard", "criteria": ["works"], "priority": "HIGH"})
        self.assertEqual((r.status_code, r.json()["status"]), (200, "RESEARCHING"), r.text)
        events = [e["data"].get("kind") for e in self.get("/api/activity?limit=200").json()["events"]]
        self.assertNotIn("pipeline.intake_queued", events)
        self.assertNotIn("pipeline.intake_queued", notify.TEAM_KINDS)
        for n in (1, 2):
            self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
            k = self.tickets.create("samvision", f"lane {n}", number=200 + n, status="INBOX")[0]["key"]
            self.client.post(f"/api/tasks/{k}/work/plan", content=json.dumps({"plan": {"summary": "x"}}),
                             headers=dict(JSON, **{"x-ccd-actor": "agent:planner"}))
            with legacy_start():
                r = self.client.post(f"/api/tasks/{k}/work/start", headers=dict(JSON, **agent),
                                     content=json.dumps({"branch": f"{k}-x", "worktree": f"/srv/w/{k}"}))
            self.assertEqual(r.status_code, 200, r.text)
        k = self.tickets.create("samvision", "third", number=210, status="INBOX")[0]["key"]
        self.client.post(f"/api/tasks/{k}/work/plan", content=json.dumps({"plan": {"summary": "x"}}),
                         headers=dict(JSON, **{"x-ccd-actor": "agent:planner"}))
        with legacy_start():
            r = self.client.post(f"/api/tasks/{k}/work/start", headers=dict(JSON, **agent),
                                 content=json.dumps({"branch": f"{k}-x", "worktree": f"/srv/w/{k}"}))
        self.assertEqual((r.status_code, r.json()["status"]), (200, "IN_PROGRESS"), r.text)

    def test_start_on_an_unsized_ticket_is_refused_409_and_writes_nothing(self):
        # CC-138: GYST-117 started with no size and no technical review.
        k = self.tickets.create("samvision", "unsized", number=220, status="INBOX")[0]["key"]
        self.client.post(f"/api/tasks/{k}/work/plan", content=json.dumps({"plan": {"summary": "x"}}),
                         headers=dict(JSON, **{"x-ccd-actor": "agent:planner"}))
        r = self.client.post(f"/api/tasks/{k}/work/start", headers=dict(JSON, **{"x-ccd-actor": "agent:coordinator"}),
                             content=json.dumps({"branch": f"{k}-x", "worktree": f"/srv/w/{k}"}))
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("has no size", r.json()["error"])
        self.assertEqual(self.tickets.get(k)["status"], "READY_TO_IMPLEMENT")

    def test_blocked_needs_triage_until_it_names_a_next_step_and_an_owner(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        row = lambda: next(t for t in self.get("/api/tasks").json()["tickets"] if t["key"] == "SV-056")  # noqa: E731
        self.assertFalse(row()["needsTriage"])
        self.assertEqual(self.step("block", {"reason": "CI broke", "action": "Fix", "owner": "nobody"}).status_code, 400)
        self.assertEqual(self.step("block", {"reason": "CI broke", "action": "Fix the test"}).status_code, 200)
        self.assertTrue(row()["needsTriage"])                                    # action without an owner
        self.assertEqual(self.step("handoff", {"next": "Fix the test", "owner": "nobody"}).status_code, 400)
        self.assertTrue(row()["needsTriage"])                                    # handoff next without an owner
        self.assertEqual(self.step("handoff", {"next": "Fix the test"}).status_code, 200)
        self.assertTrue(row()["needsTriage"])
        self.assertEqual(self.step("handoff", {"next": "Fix the test", "owner": "developer"}).status_code, 200)
        self.assertFalse(row()["needsTriage"])
        w = self.get("/api/tasks/SV-056/work").json()
        self.assertEqual(w["blocked"]["action"], "Fix the test")
        self.assertEqual(w["handoff"]["owner"], "developer")

    def test_the_work_mode_triage_line_and_the_list_agree(self):
        for n in range(1, 6):
            self.tickets.create("samvision", f"busy {n}", number=n, status="RESEARCHING")
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        self.step("block", {"reason": "CI broke"})
        rows = self.daemon.work_rows("samvision")
        from ccd import workmode
        self.assertEqual([r["key"] for r in workmode.triage(rows)], ["SV-056"])
        self.assertEqual(len(workmode.movable(rows)), 5)

    def test_a_ui_gate_cannot_be_skipped_by_marking_done(self):
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"needs_ui_review": True}, "jay")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-x", "worktree": "/srv/w/SV-056"})
        self.tickets.update("SV-056", {"status": "VERIFYING"}, "system:automation")
        self.assertEqual(self.step("verify", {"result": "pass", "evidence": "ok"}, "agent:verifier").json()["gate"], "ui")
        # (a) an agent cannot mark it DONE around the UI gate
        self.assertEqual(self.patch({"status": "DONE"}).status_code, 409)
        needs = [n for n in self.get("/api/state").json()["needs"] if n.get("ref") == "SV-056"]
        self.assertEqual([n["gate"] for n in needs], ["ui"])

    def test_a_merge_without_a_recorded_approval_is_flagged(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        self.step("start", {"branch": "SV-056-x", "worktree": "/srv/w/SV-056"})
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: x"), headRefName="SV-056-x")]
        self.poll()
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [{"number": 94, "title": "SV-056: x", "url": "u", "baseRefName": "main", "mergedAt": "x"}]
        self.poll()
        ev = [e for e in self.get("/api/activity?limit=200").json()["events"] if e["kind"] == "task.pipeline"
              and e["data"].get("kind") == "pipeline.unreviewed_merge"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["severity"], "action")

    def test_a_ticket_in_the_pipeline_by_review_alone_is_guarded_too(self):
        self.ticket("IN_REVIEW")
        self.tickets.link("SV-056", "github", "pr", "JayDalool/SamVisionAI#94",
                          "https://github.com/JayDalool/SamVisionAI/pull/94", "t", "jay")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: x"), headRefOid="a" * 40)]
        self.poll()
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": "a" * 40, "session": "review-1"}, "agent:reviewer")
        for body in ({"status": "READY_TO_MERGE"}, {"status": "DONE"}):
            self.assertEqual(self.patch(body).status_code, 409, body)
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")

    def test_archiving_cannot_hide_an_open_gate(self):
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"labels": ["migration"]}, "jay")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        self.assertEqual(self.patch({"archived": True}).status_code, 409)

    def test_untracked_ticket_cannot_be_edited_into_in_progress_cc183(self):
        t = self.ticket("READY_TO_IMPLEMENT")
        self.assertFalse(self.daemon.pipeline.participating(self.key))
        before = self.tickets.last_status_event(self.key)
        for first in ("READY_TO_IMPLEMENT", "RESEARCHING"):
            self.tickets.update(self.key, {"status": first}, "jay")
            before = self.tickets.last_status_event(self.key)
            for actor in ("agent:coordinator", "jay"):
                r = self.patch({"status": "IN_PROGRESS"}, actor)
                self.assertEqual(r.status_code, 409, (first, actor, r.text))
                self.assertIn("not tracked by the pipeline", r.json()["error"])
            stored = self.tickets.get(self.key)
            self.assertEqual((stored["status"], stored["startedAt"]), (first, t["startedAt"]))
            self.assertEqual(self.tickets.last_status_event(self.key), before)

    def test_untracked_in_progress_override_and_noop_still_pass_cc183(self):
        self.ticket("READY_TO_IMPLEMENT")
        r = self.patch({"status": "IN_PROGRESS"}, "jay", self.unlock())
        self.assertEqual((r.status_code, r.json()["status"]), (200, "IN_PROGRESS"), r.text)
        r = self.patch({"status": "IN_PROGRESS", "priority": "HIGH"})        # already there: a no-op, not refused
        self.assertEqual(r.status_code, 200, r.text)

    def test_implement_dispatch_leaves_an_untracked_ticket_where_it_is_cc183(self):
        self.ticket("READY_TO_IMPLEMENT")
        self.assertFalse(self.daemon.pipeline.participating(self.key))
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "SV-056", "verb": "implement"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.status(), "READY_TO_IMPLEMENT")
        evs = [e for e in self.get("/api/activity?limit=200").json()["events"]
               if e["data"].get("kind") == "dispatch" and e["kind"] == "task.updated"]
        self.assertTrue(evs, "the dispatch task.updated event is still written")

    def test_dispatch_never_moves_a_pipeline_ticket_past_start(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "SV-056", "verb": "implement"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.tickets.get("SV-056")["status"], "READY_TO_IMPLEMENT")
        r = self.step("start", {"branch": "SV-056-x", "worktree": "/srv/w/SV-056"})
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)

    def test_scenario_1_a_flag_cannot_be_dropped_before_its_gate(self):
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"needs_ui_review": True}, "jay")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")              # low risk: auto-accepted
        self.step("start", {"branch": "SV-056-x", "worktree": "/srv/w/SV-056"})
        for body in ({"needs_ui_review": False}, {"flags": []}, {"labels": ["x"]}, {"type": "DOCS"}):
            self.assertEqual(self.patch(body).status_code, 409, body)            # no gate open, still refused
            self.assertEqual(self.patch(body, "jay").status_code, 409, body)     # Jay without unlock too
        self.assertIn("needs_ui_review", self.tickets.get("SV-056")["flags"])
        self.tickets.update("SV-056", {"status": "VERIFYING"}, "system:automation")
        self.assertEqual(self.step("verify", {"result": "pass", "evidence": "ok"}, "agent:verifier").json()["gate"], "ui")
        self.assertEqual(self.patch({"needs_ui_review": False}, "jay", self.unlock()).status_code, 200)  # owner override

    def test_scenario_2_an_approved_plan_cannot_be_swapped_for_another(self):
        self.ticket("INBOX")
        self.tickets.update("SV-056", {"labels": ["security"]}, "jay")
        self.step("plan", {"plan": {"summary": "rate-limit login"}}, "agent:planner")
        dev = self.unlock()
        self.assertEqual(self.step("confirm", {"gate": "plan"}, "jay", dev).json()["status"], "READY_TO_IMPLEMENT")
        self.assertEqual(self.patch({"labels": []}).status_code, 409)               # can't strip the label
        self.tickets.update("SV-056", {"labels": []}, "jay")                          # …and even if it changed anyway
        w = self.step("plan", {"plan": {"summary": "rewrite the login flow"}}, "agent:planner").json()
        self.assertEqual((w["status"], w["gate"], w["planState"]), ("RESEARCHING", "plan", "proposed"))
        needs = [n for n in self.get("/api/state").json()["needs"] if n.get("ref") == "SV-056"]
        self.assertEqual([n["gate"] for n in needs], ["plan"])

    def test_a_pr_opened_before_start_waits_for_start(self):
        self.ticket("INBOX")
        self.step("plan", {"plan": {"summary": "x"}}, "agent:planner")
        self.gh.data["samvision"]["prs"] = [dict(pr(94, "SV-056: x"), headRefName="SV-056-x")]
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "READY_TO_IMPLEMENT")  # not straight to review
        self.assertEqual(self.step("start", {"branch": "SV-056-x", "worktree": "/srv/w/SV-056"}).json()["status"],
                         "IN_PROGRESS")
        self.poll()
        self.assertEqual(self.tickets.get("SV-056")["status"], "IN_REVIEW")

    def test_unknown_steps_and_bad_bodies_are_refused(self):
        self.ticket("INBOX")
        self.assertEqual(self.step("merge", {}).status_code, 404)
        self.assertEqual(self.step("plan", {"plan": "do it"}).status_code, 400)
        self.assertEqual(self.client.post("/api/tasks/SV-056/work/plan", content="{}",
                                          headers=dict(JSON, **{"x-ccd-actor": "root"})).status_code, 400)


class PinnedPr(Automation):
    """CC-071: the lead pins a ticket to exactly one PR; only that PR moves, reviews or merges it."""
    SV = "JayDalool/SamVisionAI#249"
    JD = "JayDalool/jay-dev#10"
    JDL = "jaydalool/jay-dev"          # the poll's own spelling: pins are matched in lowercase
    NATIVE = "SV-118-advisor-typed-guard"
    H1 = "a1" * 20
    H2 = "b2" * 20
    key = "SV-087"

    def equip(self, daemon):
        # CC-178: never the real gh; an unscripted read fails (503), so a test that expects none sees it.
        self.gh_calls, self.gh_reply = [], (1, "", "not scripted")
        daemon.gh_cli = lambda args: (self.gh_calls.append(list(args)), self.gh_reply)[1]

    def step(self, op, body, actor="agent:coordinator", key=None):
        h = dict(JSON, **{"x-ccd-actor": actor})
        body = seated(op, body, actor, lambda b: self.client.post(
            f"/api/tasks/{key or self.key}/work/role", content=json.dumps(b), headers=h))     # CC-234
        with legacy_start() if op == "start" else contextlib.nullcontext():     # CC-138: lifts only the no-size refusal; lanes get their APPROVE
            return self.client.post(f"/api/tasks/{key or self.key}/work/{op}", content=json.dumps(body), headers=h)

    def lane(self, number=87, project="samvision", size="standard"):
        """A planned ticket: READY_TO_IMPLEMENT, with an accepted plan. Later steps act on its key."""
        prefix = {"samvision": "SV", "commandcenter": "CC"}[project]
        self.key = f"{prefix}-{number:03d}"
        self.tickets.create(project, f"feature {number}", number=number, status="INBOX", description="Comps miss sold homes")
        self.step("intake", {"size": size, "criteria": ["Five comps show"], "priority": "HIGH"})
        self.step("role", {"role": "planner", "session": f"inv-{number}"}, "agent:planner")
        # CC-082: Command Center has approval tiers; with no tier an APPROVE is Tier 2 and waits for Jay, so these
        # lanes (which test PR pinning, not the plan gate) record a Tier 1 on a plan that names a plain, ordinary path.
        tiered = bool(registry.pipeline_of(project).get("plan_tiers"))
        # CC-082: ccd reads the project's folders from its git checkout at review time. A test must not depend on this
        # machine's checkout (CI has none, so every Tier 1 was refused and the lane never reached Build), so say which
        # folders exist.
        if tiered:
            patcher = mock.patch.object(pipeline, "_folders_in_tree", lambda project, folders: set(folders))
            patcher.start()
            self.addCleanup(patcher.stop)
            # CI's checkout has no refs/remotes/origin/HEAD, so the real symlink check reads "could not be read" and
            # refuses every Tier 1 (CC-082 CI, bbf4333). Say no entry is a symlink here; the check itself stays
            # fail-closed in production, and its own tests use a real repo.
            patcher = mock.patch.object(pipeline, "_not_plain_files", lambda project, entries: set())
            patcher.start()
            self.addCleanup(patcher.stop)
        self.step("plan", {"plan": {"summary": "the feature", **({"affected": ["server/tests/test_x.py"]} if tiered else {})},
                           "session": f"inv-{number}"}, "agent:planner")
        review = {"verdict": "APPROVE", "note": "ok", "session": f"tr-{number}"}
        if tiered:
            review.update(tier=1, tierReason="a test-only change")
        r = self.step("plan-review", review, "agent:tech-reviewer")
        self.assertEqual(r.json()["status"], "READY_TO_IMPLEMENT", r.text)
        return self.key

    def pin(self, ref="", key=None, actor="agent:coordinator"):
        return self.step("link", {"pr": self.SV if ref == "" else ref}, actor, key)

    def started(self, number=87, ref=None, branch=None, project="samvision"):
        self.lane(number, project)
        r = self.pin(ref or (self.SV if project == "samvision" else self.JD))
        self.assertEqual(r.status_code, 200, r.text)
        r = self.step("start", {"branch": branch or self.NATIVE, "worktree": f"/srv/server/worktrees/x/{self.key}"})
        self.assertEqual((r.status_code, r.json()["status"]), (200, "IN_PROGRESS"), r.text)
        return self.key

    def sv_open(self, *rows):
        """rows: (number, branch, head, title); the SamVision poll lists exactly these PRs open."""
        self.gh.data["samvision"]["prs"] = [dict(pr(n, t), headRefName=b, headRefOid=h) for n, b, h, t in rows]
        self.poll()

    def sv_merged(self, number=249, head=None, title="SV-118 advisor", **extra):
        node = {"number": number, "title": title, "url": "u", "mergedAt": "2026-10-03T00:00:00Z",
                "mergeCommit": {"oid": "f" * 40}}
        if head:
            node["headRefOid"] = head
        self.gh.data["samvision"]["prs"] = []
        self.gh.data["samvision"]["merged"] = [dict(node, **extra)]
        self.poll()

    def jd(self, opened=(), merged=()):
        """What jay-dev's poll lists. opened rows: (number, branch, head)."""
        self.gh.data[self.JDL] = {"issues": [], "prs": [dict(pr(n, "jay-dev change"), headRefName=b, headRefOid=h)
                                                        for n, b, h in opened], "merged": list(merged), "closed": [], "ci": []}
        self.poll()

    def cc_polled(self):
        """Make CommandCenter one of the polled projects, as it is in production, so a CC ticket has an own-repo poll."""
        base = next(p for p in self.daemon.cfg["projects"] if p["key"] == "samvision")
        self.daemon.cfg["projects"].append(dict(base, key="commandcenter", name="Command Center", session="commandcenter",
                                                repo="JayDalool/CommandCenter", branch="main"))
        self.daemon.gh["commandcenter"] = {k: (v.copy() if isinstance(v, dict) else v)
                                           for k, v in self.daemon.gh["samvision"].items()}
        self.gh.data["commandcenter"] = {"issues": [], "prs": [], "merged": [], "closed": [], "ci": []}

    def status(self, key=None):
        return self.tickets.get(key or self.key)["status"]

    def events(self, kind, key=None):
        return [json.loads(d or "{}") for (d,) in self.tickets.db.execute(
            "SELECT e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.key=? AND e.kind=?",
            (key or self.key, kind))]

    def work(self, key=None):
        return self.get(f"/api/tasks/{key or self.key}/work").json()

    def user_pass(self, head, key=None):
        """A pass as CC-104 wants it: one observation per criterion and a synthetic proof file ccd opens itself."""
        t = self.daemon.pipeline.ts.get(key or self.key)
        proof = make_proof(self.daemon.pipeline.evidence_root, t["project"], t["key"], head)
        return self.step("user-check", {"result": "pass", "head": head, "note": "tried it", "session": "ur-1",
                                        "criteria": seen_marks(["c1"]), "proof": proof}, "agent:user-reviewer", key)

    def approve(self, head, key=None):
        return self.step("review", {"verdict": "APPROVE", "head": head, "session": "cr-1"}, "agent:reviewer", key)

    def plain_link(self, actor, body, key=None):
        """POST /links as `actor`; actor None sends no X-CCD-Actor header (recorded as jay)."""
        h = dict(JSON, **({"x-ccd-actor": actor} if actor else {}))
        return self.client.post(f"/api/tasks/{key or self.key}/links", headers=h, content=json.dumps(body))

    def written(self, key=None):
        """Everything a link write would touch: links, timeline length, the ticket's event count and the
        ops event stream (task.updated is emitted by daemon._task_event, outside ticket_events)."""
        k = key or self.key
        t = self.tickets.get(k)
        n = self.tickets.db.execute("SELECT COUNT(*) FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                                    "WHERE t.key=?", (k,)).fetchone()[0]
        stream = [(e["seq"], e["kind"]) for e in self.daemon.store.since(0) if e["ref"] == k]
        return json.dumps(t["links"], sort_keys=True), len(t["timeline"]), n, stream

    # CC-073
    PRLINK = {"provider": "github", "kind": "pr", "ref": "JayDalool/SamVisionAI#300",
              "url": "https://github.com/JayDalool/SamVisionAI/pull/300"}
    AGENTS = ("agent:implementer", "agent:planner", "agent:reviewer", "agent:user-reviewer", "agent:lead-x",
              "agent:cto", "agent:tech-reviewer")

    def test_L1_an_agent_cannot_add_a_pr_link_and_nothing_is_written(self):
        self.lane()
        before = self.written()
        for actor in self.AGENTS:
            r = self.plain_link(actor, self.PRLINK)
            self.assertEqual(r.status_code, 403, actor)
            self.assertIn("lead's or Jay's", r.text)
            self.assertEqual(self.written(), before, actor)
        self.assertFalse([e for e in self.tickets.get(self.key)["timeline"] if e["kind"] == "linked"])

    def test_L2_kind_defaults_to_pr_and_any_provider_is_refused(self):
        self.lane()
        before = self.written()
        for body in ({"provider": "github", "ref": "JayDalool/SamVisionAI#300"},
                     {"provider": "github", "kind": "", "ref": "JayDalool/SamVisionAI#300"},
                     {"provider": "github", "kind": None, "ref": "JayDalool/SamVisionAI#300"},
                     dict(self.PRLINK, provider="url"), dict(self.PRLINK, provider="legacy")):
            self.assertEqual(self.plain_link("agent:planner", body).status_code, 403, body)
            self.assertEqual(self.written(), before, body)
        # tasks.link matches kind exactly, so another spelling is a 400 there and writes nothing
        self.assertEqual(self.plain_link("agent:implementer", dict(self.PRLINK, kind="PR")).status_code, 400)
        self.assertEqual(self.written(), before)

    def test_L3_the_lead_and_jay_can_add_and_remove_a_pr_link(self):
        self.lane()
        for actor, want in (("agent:coordinator", "agent:coordinator"), (None, "jay"), ("jay", "jay")):
            r = self.plain_link(actor, self.PRLINK)
            self.assertEqual(r.status_code, 200, (actor, r.text))
            link = [x for x in self.tickets.get(self.key)["links"] if x["kind"] == "pr"]
            self.assertEqual(len(link), 1)
            self.assertEqual(link[0]["createdBy"], want)
            self.assertEqual(self.plain_link(actor, dict(self.PRLINK, remove=True)).status_code, 200, actor)
            self.assertEqual([x for x in self.tickets.get(self.key)["links"] if x["kind"] == "pr"], [])

    def test_L4_an_agent_cannot_remove_a_pr_link(self):
        self.lane()
        self.assertEqual(self.plain_link("jay", self.PRLINK).status_code, 200)
        before = self.written()
        for actor in self.AGENTS:
            self.assertEqual(self.plain_link(actor, dict(self.PRLINK, remove=True)).status_code, 403, actor)
            self.assertEqual(self.written(), before, actor)

    def test_L5_a_refused_agent_link_cannot_move_an_unpinned_ticket(self):
        """The CC-073 probe: an agent links an unrelated approved PR; one poll must not move the ticket."""
        self.tickets.create("samvision", "plain", number=56, status="IN_PROGRESS")
        self.assertEqual(self.plain_link("agent:implementer", self.PRLINK, "SV-056").status_code, 403)
        self.gh.data["samvision"]["prs"] = [dict(pr(300, "SV-118 other", review="APPROVED"),
                                                 headRefName="SV-118-other", headRefOid=self.H1)]
        self.poll()
        self.assertEqual(self.status("SV-056"), "IN_PROGRESS")

    def test_L6_other_link_kinds_still_work_for_an_agent(self):
        self.lane()
        for body in ({"provider": "github", "kind": "issue", "ref": "JayDalool/SamVisionAI#12"},
                     {"provider": "url", "kind": "url", "ref": "https://example.com/doc", "url": "https://example.com/doc"},
                     {"provider": "github", "kind": "commit", "ref": "a" * 40},
                     {"provider": "legacy", "kind": "legacy_id", "ref": "OLD-1"}):
            r = self.plain_link("agent:implementer", body)
            self.assertEqual(r.status_code, 200, (body, r.text))
        links = self.tickets.get(self.key)["links"]
        self.assertEqual({x["kind"] for x in links}, {"issue", "url", "commit", "legacy_id"})
        self.assertEqual({x["createdBy"] for x in links}, {"agent:implementer"})
        self.assertEqual(len(links), 4)

    # P1
    def test_P1_only_the_lead_or_jay_pins_and_a_plain_link_never_does(self):
        self.lane()
        for actor in ("agent:implementer", "agent:reviewer", "agent:planner"):
            self.assertEqual(self.pin(actor=actor).status_code, 403, actor)
        self.assertEqual(self.events("pipeline.linked"), [])
        # a plain links row, by an agent or by Jay, is display only: native start is still refused
        # CC-073: an agent's plain PR link is now refused (403); Jay's is display only
        for actor, want in (("agent:implementer", 403), ("jay", 200)):
            r = self.plain_link(actor, {"provider": "github", "kind": "pr", "ref": self.SV,
                                        "url": "https://github.com/JayDalool/SamVisionAI/pull/249"})
            self.assertEqual(r.status_code, want, (actor, r.text))
        r = self.step("start", {"branch": self.NATIVE, "worktree": "/srv/server/worktrees/x/SV-087"})
        self.assertEqual(r.status_code, 400, r.text)
        for actor in ("agent:coordinator", "jay"):
            self.assertEqual(self.pin(actor=actor).status_code, 200, actor)
        self.assertEqual(len(self.events("pipeline.linked")), 1)          # the same ref again is a no-op

    # P2
    def test_P2_link_refuses_what_is_not_a_pinnable_pr(self):
        self.lane()
        bad = ["JayDalool/SamVisionAI#0249", "JayDalool/SamVisionAI#0", "JayDalool/./x#1", "JayDalool/SamVisionAI#1\\n",
               " JayDalool/SamVisionAI#1", "JayDalool/..#1", "JayDalool/SamVisionAI #1", "noslash#1", None, 5,
               "JayDalool/gyst-lifeops#1", "JayDalool/GauzeMate#1", "JayDalool/jay-dev#10", "other/repo#1"]
        for ref in bad:
            r = self.pin(ref)
            self.assertEqual(r.status_code, 400, (ref, r.text))
        self.tickets.create("samvision", "not planned", number=88, status="READY_TO_IMPLEMENT")
        self.assertEqual(self.pin(key="SV-088").status_code, 409)            # not in the pipeline
        self.assertEqual(self.pin("jaydalool/samvisionai#249").status_code, 200)
        self.assertEqual(self.events("pipeline.linked")[0]["pr"], self.SV)       # stored in the registry's casing
        self.tickets.create("gauzemate", "paused", number=1, status="READY_TO_IMPLEMENT")
        r = self.pin("JayDalool/GauzeMate#5", key="GZ-001", actor="jay")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.events("pipeline.linked", "GZ-001"), [])
        self.tickets.update(self.key, {"status": "IN_REVIEW"}, "jay")
        self.assertEqual(self.pin("JayDalool/SamVisionAI#250").status_code, 409)   # only before review

    def test_parent_goes_through_the_daemon_lead_only_and_refuses_a_paused_project(self):
        """CC-169: the parent op over the daemon route: the lead succeeds, another seat gets 403, and a paused
        project is refused (409) like link, with nothing written."""
        self.lane()
        self.tickets.create("samvision", "the parent", number=90, status="INBOX")
        r = self.step("parent", {"parent": "SV-090"}, "agent:implementer")
        self.assertEqual(r.status_code, 403, r.text)
        self.assertIsNone(self.tickets.get(self.key)["parent"])
        r = self.step("parent", {"parent": "SV-090"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.tickets.get(self.key)["parent"], "SV-090")
        self.tickets.create("gauzemate", "paused child", number=1, status="INBOX")
        self.tickets.create("gauzemate", "paused parent", number=2, status="INBOX")
        r = self.step("parent", {"parent": "GZ-002"}, key="GZ-001", actor="jay")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("paused", r.text)
        self.assertIsNone(self.tickets.get("GZ-001")["parent"])
        self.assertEqual(self.events("pipeline.parent", "GZ-001"), [])

    def test_P2_a_plain_row_in_another_case_does_not_break_the_pin_or_double_the_row(self):
        self.lane()
        self.tickets.link(self.key, "github", "pr", "jaydalool/samvisionai#249", None, "x", "agent:implementer")
        self.assertEqual(self.pin().status_code, 200)
        self.assertEqual(len([l for l in self.tickets.get(self.key)["links"] if l["ref"].lower() == self.SV.lower()]), 1)
        self.assertEqual(self.pin("JayDalool/SamVisionAI#250").status_code, 200)   # a re-pin before review

    # P3
    def test_P3_one_owner_and_a_cancelled_owner_gives_the_pr_up(self):
        a = self.started(87)
        self.lane(88)
        b = self.key
        r = self.pin(key=b)
        self.assertEqual(r.status_code, 409, r.text)
        self.tickets.update(a, {"status": "CANCELLED"}, "jay")
        self.assertEqual(self.pin(key=b).status_code, 200)
        self.step("start", {"branch": "SV-118-other-name", "worktree": "/srv/server/worktrees/x/SV-088"}, key=b)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 advisor"))
        self.assertEqual(self.status(b), "IN_REVIEW")
        # the old ticket is reopened: it still holds its pin, but it is inert, and the new owner still moves
        self.tickets.update(a, {"status": "IN_REVIEW"}, "jay")
        r = self.approve(self.H1, key=a)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.daemon._ticket_prs(self.tickets.get(a)), [])
        self.assertEqual([p["ref"] for p in self.daemon._ticket_prs(self.tickets.get(b))], [self.SV])

    # P4
    def test_P4_a_native_branch_needs_a_pin_and_a_safe_name(self):
        from ccd.pipeline import native_branch_problem
        self.lane()
        wt = {"worktree": "/srv/server/worktrees/x/SV-087"}
        self.assertEqual(self.step("start", dict(wt, branch=self.NATIVE)).status_code, 400)
        self.pin()
        for bad in ("main", "master", "Main", "HEAD", "refs/heads/x", "origin/x", "SV-118/", "x.lock", "a..b", "-x",
                    "a b", "x\\n", "a/b/c/d"):
            r = self.step("start", dict(wt, branch=bad))
            self.assertEqual(r.status_code, 400, (bad, r.text))
            self.assertEqual(self.status(), "READY_TO_IMPLEMENT")
        self.assertIn("base", native_branch_problem("develop", base="develop"))
        self.assertEqual(self.step("start", dict(wt, branch=self.NATIVE)).json()["status"], "IN_PROGRESS")

    def test_P4_a_key_led_branch_still_starts_without_a_pin(self):
        self.lane()
        r = self.step("start", {"branch": "SV-087-feature", "worktree": "/srv/server/worktrees/x/SV-087"})
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)

    # P5, P6
    def test_P5_an_explicit_pin_wins_over_key_led_linking_and_plain_links(self):
        self.tickets.create("samvision", "the SV-118 ticket", number=118, status="IN_PROGRESS")
        self.started(87)
        self.tickets.create("samvision", "plain", number=56, status="IN_PROGRESS")
        self.tickets.link("SV-056", "github", "pr", self.SV, None, "x", "agent:implementer")
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 advisor"))
        self.assertEqual((self.status("SV-087"), self.status("SV-118"), self.status("SV-056")),
                         ("IN_REVIEW", "IN_PROGRESS", "IN_PROGRESS"))
        self.assertEqual(self.tickets.get("SV-118")["links"], [])
        self.assertEqual(self.daemon._ticket_prs(self.tickets.get("SV-056")), [])     # not offered to review, rework, merge
        self.assertEqual(self.daemon._pr_state(self.tickets.get("SV-056")), None)

    def test_c3_without_a_pin_a_key_led_pr_still_links_and_a_pinned_native_one_moves_its_own_ticket(self):
        self.tickets.create("samvision", "keyled", number=56, status="IN_PROGRESS")
        self.started(57, ref=self.SV)
        self.sv_open((94, "sv-056-feature", "94" * 20, "SV-056: the feature"), (249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual((self.status("SV-056"), self.status("SV-057")), ("IN_REVIEW", "IN_REVIEW"))
        self.assertEqual(self.tickets.get("SV-056")["prNumber"], 94)

    def test_cc174_a_pinned_ticket_whose_pr_is_gone_takes_no_replacement_and_keeps_its_pin(self):
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-087: x"))
        self.assertEqual(self.status(), "IN_REVIEW")
        pin_before, work_before = self.daemon.pipeline.pin_of(self.key), self.work()["review"]
        self.gh.data["samvision"]["prsTruncated"] = False
        self.sv_open((250, self.NATIVE, self.H2, "SV-087: x again"))
        self.assertEqual(self.daemon.pipeline.pin_of(self.key), pin_before)
        self.assertEqual(self.work()["review"], work_before)
        surface = (self.daemon.pipeline._flow(self.tickets.get(self.key)["id"])["rounds"] or {}).get("surface") or {}
        self.assertNotEqual(surface.get("ref"), "JayDalool/SamVisionAI#250")

    def test_P6_a_pinned_ticket_ignores_a_key_led_pr_of_its_own_key(self):
        self.started(87)
        self.sv_open((300, "SV-087-other", self.H2, "SV-087: another PR"))
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.assertEqual(self.daemon._ticket_prs(self.tickets.get(self.key)), [])
        self.sv_open((300, "SV-087-other", self.H2, "SV-087: another PR"), (249, self.NATIVE, self.H1, "x"))
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertEqual([p["ref"] for p in self.daemon._ticket_prs(self.tickets.get(self.key))], [self.SV])
        self.assertEqual(self.approve(self.H2).status_code, 409)                  # #300's head is not the pin's

    # P7
    def test_P7_review_and_user_check_bind_to_the_pin_and_its_head(self):
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertEqual(self.user_pass(self.H2).status_code, 409)                # not the observed head
        self.assertEqual(self.approve(self.H2).status_code, 409)
        # CC-071 (Codex round 5): the user-check and APPROVE refusals above also have older, independent causes
        # (head guard, missing user check). A changes-requested review at a wrong head has none, so only the pin's
        # own head-equality guard (pipeline._one_pr) refuses it.
        r = self.step("review", {"verdict": "REQUEST_CHANGES", "head": self.H2, "session": "cr-1"}, "agent:reviewer")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual((self.status(), self.work()["review"]["cycles"]), ("IN_REVIEW", 0))
        # bootstrap data from before this process started never counts
        entry = self.daemon.gh["samvision"]
        old = entry["asOf"]
        entry["asOf"] = self.daemon.started - 5
        self.assertEqual(self.user_pass(self.H1).status_code, 409)
        self.assertEqual(self.approve(self.H1).status_code, 409)
        entry["asOf"] = old
        # a failed poll after an open one
        self.gh.fail = True
        self.poll()
        self.assertEqual(self.user_pass(self.H1).status_code, 409)
        self.gh.fail = False
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        r = self.user_pass(self.H1)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.work()["userCheck"]["pr"], self.SV)
        # a user check recorded on another ref at the same head does not carry to the pin
        pl = self.daemon.pipeline
        tid = pl.ts._id_of(self.key)
        uc = dict(self.work()["userCheck"], pr="JayDalool/other#1")
        pl._flow_set(tid, 1.0, user_check=uc)
        self.assertEqual(self.approve(self.H1).status_code, 409)
        pl._flow_set(tid, 2.0, user_check=dict(uc, pr=self.SV))
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")
        # the PR closed: nothing to approve against
        self.sv_open()
        self.assertEqual(self.daemon._ticket_prs(self.tickets.get(self.key)), [])

    def test_data_stored_before_this_process_started_moves_and_merges_nothing(self):
        """CC-071 (Codex round 5): the open and the merged automation both refuse pre-start data; asOf is only
        trusted once this process has polled."""
        self.started(87)
        self.daemon.started = self.daemon.started + 3600              # every poll below is "from before the start"
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.daemon.started = self.daemon.started - 3600
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.user_pass(self.H1).status_code, 200)
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")
        self.daemon.started = self.daemon.started + 3600
        self.sv_merged(249, head=self.H1)
        self.assertEqual((self.status(), self.events("pipeline.unreviewed_merge"), self.events("pipeline.merged")),
                         ("READY_TO_MERGE", [], []))
        self.daemon.started = self.daemon.started - 3600
        self.sv_merged(249, head=self.H1)
        self.assertEqual(self.status(), "VERIFYING")

    def test_a_pin_only_repos_stale_poll_moves_nothing_and_its_own_fresh_poll_moves_with_projects_failing(self):
        # CC-112 c2: the pin-only loop orders by its own repo entry's asOf, not by a project's poll left over in `g`.
        self.lane(7, "commandcenter")
        self.pin(self.JD)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.assertEqual(self.status("CC-007"), "IN_REVIEW")
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": self.H1, "session": "review-1"}, "agent:reviewer",
                  "CC-007")
        self.assertEqual(self.step("rework", {"reason": "fix"}, key="CC-007").json()["status"], "IN_PROGRESS")
        with mock.patch("ccd.daemon._now", return_value=self.daemon.started + 1e-6):    # fetched before the first poll
            self.jd(opened=[(10, "fix-thing", self.H2)])
        self.assertEqual(self.status("CC-007"), "IN_PROGRESS")
        inner = self.daemon.github_fn
        projects = {p["key"] for p in self.daemon.cfg["projects"]}
        self.daemon.github_fn = lambda project: ({"issues": {"error": "boom"}} if project["key"] in projects
                                                 else inner(project))
        self.jd(opened=[(10, "fix-thing", self.H2)])
        self.assertEqual(self.status("CC-007"), "IN_REVIEW")

    def test_a_jay_dev_poll_stored_before_this_process_started_moves_nothing(self):
        self.lane(7, "commandcenter")
        self.pin(self.JD)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.daemon.started = self.daemon.started + 3600
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.assertEqual(self.status("CC-007"), "IN_PROGRESS")
        self.daemon.started = self.daemon.started - 3600
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.assertEqual(self.status("CC-007"), "IN_REVIEW")
        self.assertEqual(self.user_pass(self.H1, "CC-007").status_code, 200)
        self.assertEqual(self.approve(self.H1, "CC-007").json()["status"], "IN_REVIEW")  # CC-202: a jay-dev PR is in no registered project, so its protected-path rule is unknown and the row is held
        self.daemon.started = self.daemon.started + 3600
        node = {"number": 10, "title": "x", "url": "u", "mergedAt": "x", "headRefOid": self.H1,
                "mergeCommit": {"oid": "e" * 40}}
        self.jd(merged=[node])
        self.assertEqual((self.status("CC-007"), self.events("pipeline.merged", "CC-007")), ("IN_REVIEW", []))

    def test_a_poll_node_without_a_head_does_not_move_a_pinned_ticket(self):
        """CC-071 (Codex round 5): "" is not an observed head, and new_head("") is true."""
        self.started(87)
        node = dict(pr(249, "SV-118 x"), headRefName=self.NATIVE)
        del node["headRefOid"]
        self.gh.data["samvision"]["prs"] = [node]
        self.poll()
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.status(), "IN_REVIEW")
        self.lane(7, "commandcenter")
        self.pin(self.JD)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.gh.data[self.JDL]["prs"][0].pop("headRefOid")
        self.tickets.update("CC-007", {"status": "IN_PROGRESS"}, "jay")
        self.poll()
        self.assertEqual(self.status("CC-007"), "IN_PROGRESS")

    def test_development_shows_the_pin_when_its_display_link_is_gone(self):
        """CC-071 (Codex round 5): the pin is durable, its plain link row is not; the row must not fall back to an
        unrelated link's PR."""
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"), (10, "other", self.H2, "SV-087 look-alike"))
        self.tickets.link(self.key, "github", "pr", "JayDalool/SamVisionAI#10", None, "other", "agent:implementer")
        self.tickets.link(self.key, "github", "pr", self.SV, None, None, "jay", remove=True)
        self.assertEqual(self.daemon.pipeline.pin_of(self.key), self.SV)
        row = next(r for r in self.daemon.development()["rows"] if r["key"] == self.key)
        self.assertEqual((row["pr"]["number"], row["pr"]["url"]), (249, "https://github.com/JayDalool/SamVisionAI/pull/249"))
        self.assertEqual(row["pr"]["state"], "OPEN")

    # P8
    def test_P8_a_merge_counts_only_for_the_pin_at_the_reviewed_head(self):
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.user_pass(self.H1).status_code, 200)
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")
        self.sv_merged(249, head=self.H2)                      # merged at another head: not what was reviewed
        self.sv_merged(249, head=self.H2)
        self.assertEqual(self.status(), "READY_TO_MERGE")
        self.assertEqual(len(self.events("pipeline.unreviewed_merge")), 1)
        self.sv_merged(249, head=self.H1)
        self.assertEqual(self.status(), "VERIFYING")
        w = self.work()
        self.assertEqual((w["merge"]["pr"], w["merge"]["sha"]), (self.SV, "f" * 40))
        self.assertEqual([e["pr"] for e in self.events("pipeline.merged")], [self.SV])
        # replay after a hand reopen does not fire again
        self.tickets.update(self.key, {"status": "IN_REVIEW"}, "jay")
        self.sv_merged(249, head=self.H1)
        self.assertEqual(len(self.events("pipeline.merged")), 1)
        self.assertEqual(self.status(), "IN_REVIEW")

    def test_a_pinned_merge_whose_merge_commit_is_not_an_object_is_still_recorded(self):
        """CC-117: the own-repo pinned place of the poll read mergeCommit with .get; a non-object raised and the merge
        was never recorded."""
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.user_pass(self.H1)
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")
        self.sv_merged(249, head=self.H1, mergeCommit="not-an-object")
        self.assertEqual(self.status(), "VERIFYING")
        w = self.work()
        self.assertEqual((w["merge"]["pr"], w["merge"]["sha"], w["merge"]["head"]), (self.SV, None, self.H1))

    def test_a_pinned_ticket_takes_no_stacked_link_and_its_pin_is_not_held_to_the_delivery_branch(self):
        # CC-076 meets CC-071: a key-led PR merged into a feature branch is related work for an unpinned ticket
        # only; a pinned ticket ignores it. The pin itself is ruled by pin_merged alone (approval at the head).
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.sv_merged(300, title="SV-087: stacked part", baseRefName="SV-087-parent", headRefName="SV-087-child")
        self.sv_merged(300, title="SV-087: stacked part", baseRefName="SV-087-parent", headRefName="SV-087-child")
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertNotIn("JayDalool/SamVisionAI#300", [lk["ref"] for lk in self.tickets.get(self.key)["links"]])
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.user_pass(self.H1).status_code, 200)
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")
        self.sv_merged(249, head=self.H1, baseRefName="release")
        self.assertEqual(self.status(), "VERIFYING")
        self.assertEqual([e["pr"] for e in self.events("pipeline.merged")], [self.SV])

    def test_P8_a_merge_before_any_review_does_not_move_the_ticket_and_notes_once(self):
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        for _ in range(2):
            self.sv_merged(249, head=self.H1)
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertEqual(len(self.events("pipeline.unreviewed_merge")), 1)

    def test_a_pinned_pr_first_seen_already_merged_in_progress_notes_once_and_does_not_advance(self):
        self.started(87)
        for _ in range(2):
            self.sv_merged(249, head=self.H1)
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.assertEqual(len(self.events("pipeline.unreviewed_merge")), 1)

    def test_a_merged_node_without_its_head_neither_moves_nor_notes_until_it_has_one(self):
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.user_pass(self.H1)
        self.approve(self.H1)
        self.sv_merged(249)                                     # data stored before headRefOid was fetched
        self.assertEqual((self.status(), self.events("pipeline.unreviewed_merge")), ("READY_TO_MERGE", []))
        self.sv_merged(249, head=self.H1)
        self.assertEqual(self.status(), "VERIFYING")

    def test_a_plain_linked_commandcenter_merge_leaves_the_jay_dev_pinned_ticket_alone(self):
        """CC-071 P8 (Codex round 5): CommandCenter#10 is not jay-dev#10, even when plain-linked to the ticket."""
        self.cc_polled()
        self.lane(7, "commandcenter")
        self.pin(self.JD)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.tickets.link("CC-007", "github", "pr", "JayDalool/CommandCenter#10", None, "plain", "agent:implementer")
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.assertEqual(self.user_pass(self.H1, "CC-007").status_code, 200)
        self.assertEqual(self.approve(self.H1, "CC-007").json()["status"], "IN_REVIEW")  # CC-202: a jay-dev PR is in no registered project, so its protected-path rule is unknown and the row is held

        def cc_merged():
            self.gh.data["commandcenter"]["merged"] = [{"number": 10, "title": "CC-007 look-alike", "url": "u",
                                                        "mergedAt": "x", "headRefOid": self.H1,
                                                        "mergeCommit": {"oid": "c" * 40}}]
            self.poll()
        cc_merged()
        self.assertEqual(self.status("CC-007"), "IN_REVIEW")
        self.assertEqual((self.events("pipeline.merged", "CC-007"), self.work("CC-007")["merge"]), ([], None))
        self.jd(merged=[{"number": 10, "title": "x", "url": "u", "mergedAt": "x", "headRefOid": self.H1,
                         "mergeCommit": {"oid": "e" * 40}}])
        self.assertEqual(self.status("CC-007"), "VERIFYING")
        cc_merged()                                                       # and again once VERIFYING
        w = self.work("CC-007")
        self.assertEqual((w["merge"]["pr"], w["merge"]["sha"]), (self.JD, "e" * 40))
        self.assertEqual(len(self.events("pipeline.merged", "CC-007")), 1)

    # re-pin
    def test_a_repin_drops_the_old_pr_and_an_old_approval_does_not_carry(self):
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"), (250, "SV-119-next", self.H1, "SV-119 y"))
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertEqual(self.user_pass(self.H1).status_code, 200)
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")      # both on #249
        self.assertEqual(self.step("rework", {"reason": "other PR"}, "jay").json()["status"], "IN_PROGRESS")
        self.assertEqual(self.pin("JayDalool/SamVisionAI#250").status_code, 200)
        self.assertEqual([p["ref"] for p in self.daemon._ticket_prs(self.tickets.get(self.key))],
                         ["JayDalool/SamVisionAI#250"])
        self.lane(88)
        self.assertEqual(self.pin(self.SV, key="SV-088").status_code, 200)       # #249 is free for another ticket
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"), (250, "SV-119-next", self.H1, "SV-119 y"))
        self.assertEqual(self.status("SV-087"), "IN_REVIEW")
        # #250 has the very head #249 was approved at: neither the approval nor the user check carries over
        self.assertEqual(self.approve(self.H1, "SV-087").status_code, 409)
        self.assertEqual(self.status("SV-087"), "IN_REVIEW")
        self.assertEqual(self.user_pass(self.H1, "SV-087").status_code, 200)
        self.assertEqual(self.work("SV-087")["userCheck"]["pr"], "JayDalool/SamVisionAI#250")
        self.assertEqual(self.approve(self.H1, "SV-087").json()["status"], "READY_TO_MERGE")

    def test_a_reworked_pinned_ticket_returns_to_review_only_on_its_repinned_pr(self):
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.user_pass(self.H1)
        self.approve(self.H1)
        self.sv_merged(249, head=self.H1)
        self.assertEqual(self.status(), "VERIFYING")
        r = self.step("rework", {"reason": "follow-up"}, "jay")
        self.assertEqual(r.json()["status"], "IN_PROGRESS", r.text)
        self.gh.data["samvision"]["merged"] = []
        self.sv_open((300, "SV-087-follow-up", self.H2, "SV-087: follow-up"))     # key-led: ignored
        self.assertEqual(self.status(), "IN_PROGRESS")
        self.assertEqual(self.pin("JayDalool/SamVisionAI#300").status_code, 200)
        self.sv_open((300, "SV-087-follow-up", self.H2, "SV-087: follow-up"))
        self.assertEqual(self.status(), "IN_REVIEW")

    def test_a_handoff_at_the_pinned_prs_head_returns_a_reworked_pinned_ticket_to_review(self):
        # CC-164: the pinned poll path (_pin_open) takes the same handoff head as the key-led one.
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.status(), "IN_REVIEW")
        self.step("review", {"verdict": "REQUEST_CHANGES", "head": self.H1, "session": "review-1"}, "agent:reviewer")
        self.step("block", {"reason": "waiting on a decision"})
        self.sv_open((249, self.NATIVE, self.H2, "SV-118 x"))
        self.assertEqual(self.step("rework", {"reason": "fix it"}).json()["status"], "IN_PROGRESS")
        self.sv_open((249, self.NATIVE, self.H2, "SV-118 x"))
        self.assertEqual(self.status(), "IN_PROGRESS")
        r = self.step("handoff", {"done": "fix pushed", "head": self.H2}, "agent:implementer")
        self.assertEqual(r.status_code, 200, r.text)
        self.sv_open((249, self.NATIVE, self.H2, "SV-118 x"))
        self.assertEqual(self.status(), "IN_REVIEW")

    def test_a_handoff_on_a_pinned_ticket_checks_the_pin_head(self):
        # CC-178: the pin is the linked PR; its head is the poll's, confirmed once when the handoff's differs.
        self.started(87)
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.gh_reply = (0, json.dumps({"headRefOid": self.H1}), "")
        r = self.step("handoff", {"done": "x", "head": self.H2}, "agent:implementer")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("re-pin with handoff --pr", r.text)     # a wrong pin is fixed by re-pinning (CC-178)
        self.assertLess(r.text.index("re-pin with handoff --pr"), r.text.index("push first"))
        self.assertEqual(len(self.gh_calls), 1)
        self.assertIsNone(self.tickets_work()["handoff"])
        r = self.step("handoff", {"done": "x", "head": self.H1}, "agent:implementer")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.gh_calls), 1)               # the pin's head matched: no second read

    def test_a_handoff_on_a_pin_not_yet_seen_open_is_read_fresh_once(self):
        self.started(87)                                       # no poll since start: ccd has not seen the pin open
        self.gh_reply = (0, json.dumps({"headRefOid": self.H2}), "")
        r = self.step("handoff", {"done": "x", "head": self.H1}, "agent:implementer")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(len(self.gh_calls), 1)
        r = self.step("handoff", {"done": "x", "head": self.H2}, "agent:implementer")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.gh_calls), 2)

    def tickets_work(self):
        return self.get(f"/api/tasks/{self.key}/work").json()

    def test_the_pin_matches_the_polled_slug_in_any_case(self):
        self.started(87)
        self.gh.data["samvision"]["prs"] = [dict(pr(249, "SV-118 x"), headRefName=self.NATIVE, headRefOid=self.H1)]
        self.daemon.cfg["projects"][0]["repo"] = "jaydalool/samvisionai"
        self.poll()
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertEqual([p["ref"] for p in self.daemon._ticket_prs(self.tickets.get(self.key))], [self.SV])

    # P9, c5
    def test_c5_a_ticket_pinned_to_a_jay_dev_pr_is_reviewed_there_and_its_merge_moves_it_on(self):
        polled = []
        inner = self.daemon.github_fn

        def spy(project):
            polled.append(project["key"])
            return inner(project)
        self.daemon.github_fn = spy
        self.lane(7, "commandcenter")
        self.poll()
        self.assertNotIn(self.JDL, polled)                                       # polled only while a ticket pins it
        self.assertEqual(self.pin(self.JD).status_code, 200)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.assertIn(self.JDL, polled)
        self.assertEqual(self.status(), "IN_REVIEW")
        self.assertEqual(set(self.daemon.health()["gh"]["projects"]), {p["key"] for p in self.cfg["projects"]})
        # jay-dev is not a project: it must not appear in the polled snapshot either
        self.assertEqual(set(self.daemon.gh), {p["key"] for p in self.cfg["projects"]})
        # ... nor in the public snapshot's GitHub map (CC-071 c5)
        self.assertEqual(set(self.daemon.state()["sources"]["github"]), {p["key"] for p in self.cfg["projects"]})
        r = self.user_pass(self.H1)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.work()["userCheck"]["pr"], self.JD)
        self.assertEqual(self.approve(self.H1).json()["status"], "IN_REVIEW")  # CC-202: a jay-dev PR is in no registered project, so its protected-path rule is unknown and the row is held
        self.assertEqual(self.work()["review"]["pr"], self.JD)
        row = next(r for r in self.daemon.development()["rows"] if r["key"] == self.key)
        self.assertEqual(row["pr"]["url"], "https://github.com/JayDalool/jay-dev/pull/10")
        self.assertEqual(row["pr"]["state"], "OPEN")
        ready, skipped = self.daemon.merge_batch("commandcenter")
        self.assertEqual(ready, [])
        self.assertEqual(skipped, [])         # CC-202: held at In Review, so it is not even a merge candidate
        # CC-202: a pass alone does not lift the hold: JayDalool/jay-dev is no project's repository, so its protected-path
        # rule is unknown and the row cannot reach Ready to Merge (the "another repository" skip is tested below).
        self.assertEqual(self.step("role", {"role": "security-engineer", "session": "sec-1"}, "agent:security-engineer").status_code, 200)
        r = self.step("evidence", {"kind": "note", "ref": "security-signoff", "note": "pass: scope, findings",
                                   "session": "sec-1", "head": self.H1, "result": "pass"}, "agent:security-engineer")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.approve(self.H1).json()["status"], "IN_REVIEW")
        ready, skipped = self.daemon.merge_batch("commandcenter")
        self.assertEqual((ready, skipped), ([], []))
        self.jd(merged=[{"number": 10, "title": "jay-dev change", "url": "u", "mergedAt": "x", "headRefOid": self.H1,
                         "mergeCommit": {"oid": "e" * 40}}])
        self.assertEqual(self.status(), "VERIFYING")
        self.assertEqual(self.work()["merge"]["pr"], self.JD)
        kinds = [e["data"].get("kind") for e in self.get("/api/activity?limit=200").json()["events"] if e["kind"] == "task.pipeline"]
        self.assertIn("pipeline.merged", kinds)                                  # announced like any merge

    def test_a_jay_dev_pinned_merge_whose_merge_commit_is_not_an_object_is_still_recorded(self):
        """CC-117: the jay-dev (pin-only repository) place of the poll had the same direct mergeCommit read."""
        self.lane(7, "commandcenter")
        self.assertEqual(self.pin(self.JD).status_code, 200)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.assertEqual(self.user_pass(self.H1).status_code, 200)
        self.assertEqual(self.approve(self.H1).json()["status"], "IN_REVIEW")  # CC-202: a jay-dev PR is in no registered project, so its protected-path rule is unknown and the row is held
        self.jd(merged=[{"number": 10, "title": "jay-dev change", "url": "u", "mergedAt": "x", "headRefOid": self.H1,
                         "mergeCommit": "not-an-object"}])
        self.assertEqual(self.status(), "VERIFYING")
        w = self.work()
        self.assertEqual((w["merge"]["pr"], w["merge"]["sha"], w["merge"]["head"]), (self.JD, None, self.H1))

    def test_cc202_merge_ready_still_skips_a_jay_dev_pr_when_no_gate_holds_it(self):
        """CC-202: the c5 test above holds a jay-dev PR at In Review, so it can no longer reach the "another repository"
        skip. With no protected-path reader wired (the gate off) the row is Ready, and Merge ready must still say
        merge it by hand: the one place that skip is proved."""
        self.lane(7, "commandcenter")
        self.assertEqual(self.pin(self.JD).status_code, 200)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.jd(opened=[(10, "fix-thing", self.H1)])
        self.assertEqual(self.user_pass(self.H1).status_code, 200)
        self.daemon.pipeline.protected_paths = None
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")
        ready, skipped = self.daemon.merge_batch("commandcenter")
        self.assertEqual(ready, [])
        self.assertEqual([s["key"] for s in skipped], [self.key])
        self.assertIn("another repository", skipped[0]["reason"])

    def test_an_approved_own_repo_pin_is_merge_ready_with_its_full_ref(self):
        self.cc_polled()
        CC = "JayDalool/CommandCenter#20"
        self.lane(7, "commandcenter")
        self.assertEqual(self.pin(CC).status_code, 200)
        self.step("start", {"branch": "CC-007-x", "worktree": "/srv/server/worktrees/x/CC-007"})
        self.gh.data["commandcenter"]["prs"] = [dict(pr(20, "CC-007 x"), headRefName="CC-007-x", headRefOid=self.H1)]
        self.poll()
        self.assertEqual(self.user_pass(self.H1).status_code, 200)
        self.assertEqual(self.approve(self.H1).json()["status"], "READY_TO_MERGE")
        ready, skipped = self.daemon.merge_batch("commandcenter")
        self.assertEqual([(r["key"], r["pr"]) for r in ready], [("CC-007", CC)], skipped)

    def test_P9_a_failed_repo_poll_stops_only_itself(self):
        self.cc_polled()
        self.started(87)
        self.lane(7, "commandcenter")
        self.pin(self.JD)
        self.step("start", {"branch": "fix-thing", "worktree": "/srv/server/worktrees/x/CC-007"})
        inner = self.daemon.github_fn
        broken = {"key": self.JDL}

        def flaky(project):
            if project["key"] == broken["key"]:
                e = {"error": "gh failed"}
                return {k: e for k in ("issues", "prs", "merged", "closed", "ci")}
            return inner(project)
        self.daemon.github_fn = flaky
        self.gh.data[self.JDL] = {"issues": [], "prs": [dict(pr(10, "x"), headRefName="fix-thing", headRefOid=self.H1)],
                                  "merged": [], "closed": [], "ci": []}
        self.key = "SV-087"
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual((self.status("SV-087"), self.status("CC-007")), ("IN_REVIEW", "IN_PROGRESS"))
        broken["key"] = "commandcenter"                                          # the pinned ticket's own repo fails
        self.poll()
        self.assertEqual(self.status("CC-007"), "IN_REVIEW")                     # jay-dev still moves it

    def test_a_plain_samvision_link_on_a_cc_ticket_does_not_move_it(self):
        self.tickets.create("commandcenter", "cc", number=9, status="IN_PROGRESS")
        self.tickets.link("CC-009", "github", "pr", self.SV, None, "x", "agent:implementer")
        self.sv_open((249, self.NATIVE, self.H1, "SV-118 x"))
        self.assertEqual(self.status("CC-009"), "IN_PROGRESS")


class HandoffPrRead(__import__("unittest").IsolatedAsyncioTestCase):
    """CC-194: a handoff with `pr` makes exactly one `gh pr view`, and a failed read refuses it with nothing written."""

    HEAD = "a" * 40

    async def asyncSetUp(self):
        from ccd import registry
        from ccd.config import task_projects
        from ccd.daemon import Daemon
        from ccd.store import Store
        from ccd.tasks import TaskStore
        from .helpers import cfg, new_db
        self.tmp = tempfile.mkdtemp(prefix="hp-")
        config = cfg(task_projects=[{"key": "commandcenter"}])
        self.store = Store(new_db())
        self.tickets = TaskStore(os.path.join(self.tmp, "tasks.db"), task_projects(config))
        self.calls = []
        self.reply = None
        self.daemon = Daemon(config, self.store, None, tasks=self.tickets, gh_cli=self.gh)
        pl = self.daemon.pipeline
        t, _ = self.tickets.create("commandcenter", "Pin it")
        self.key = t["key"]
        self.ref = f"{registry.github_of('commandcenter')}#7"
        from .helpers import legacy_plan, legacy_start
        with legacy_plan():    # CC-191: the ticket is planned unsized and needs the plan accepted to start
            pl.plan(self.key, {"summary": "s", "requirements": [], "approach": "a", "affected": [], "risk": "low",
                               "tests": ["t"], "questions": []}, "agent:planner")
        if pl.work(self.key)["gate"] == "plan":
            pl.confirm(self.key, "plan", "jay")
        with legacy_start():
            pl.start(self.key, f"{self.key}-x", f"/srv/server/worktrees/x/{self.key}", "agent:coordinator")
        pl.role(self.key, "implementer", "agent:implementer", session="dev-1")     # CC-234: the developer's own seat
        pl.role(self.key, "reviewer", "agent:reviewer", session="rev-1")

    async def asyncTearDown(self):
        self.store.close()

    def gh(self, args):
        self.calls.append(list(args))
        if self.reply is not None:
            return self.reply
        return 0, json.dumps({"state": "OPEN", "headRefOid": self.HEAD, "headRefName": f"{self.key}-x",
                              "title": "t", "isCrossRepository": False}), ""

    def body(self, **over):
        return dict({"done": "PR open", "pr": self.ref, "head": self.HEAD, "session": "dev-1"}, **over)

    def nothing_written(self):
        self.assertIsNone(self.daemon.pipeline.work(self.key)["handoff"])
        self.assertNotIn(self.key, self.daemon.pipeline.pins().values())
        self.assertEqual(self.tickets.db.execute("SELECT COUNT(*) FROM ticket_links").fetchone()[0], 0)

    async def test_one_read_with_gh_own_sign_in_then_the_pin(self):
        await self.daemon.task_work_op_async(self.key, "handoff", self.body(), "agent:implementer")
        self.assertEqual(self.calls, [["gh", "pr", "view", "7", "--repo", self.ref.split("#")[0], "--json",
                                       "state,headRefOid,headRefName,title,isCrossRepository"]])
        self.assertEqual(self.daemon.pipeline.pin_of(self.key), self.ref)

    async def test_cc217_a_lead_pin_refuses_the_developers_handoff_pr(self):
        from ccd.daemon import ActionError
        pl = self.daemon.pipeline
        other = self.ref.replace("#7", "#5")
        pl.link(self.key, other, "agent:coordinator")
        with self.assertRaises(ActionError) as e:
            await self.daemon.task_work_op_async(self.key, "handoff", self.body(), "agent:implementer")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(pl.pin_of(self.key), other)
        self.assertIsNone(pl.work(self.key)["handoff"])

    async def test_no_pr_no_read(self):
        await self.daemon.task_work_op_async(self.key, "handoff", {"done": "x", "session": "rev-1"}, "agent:reviewer")
        self.assertEqual(self.calls, [])

    async def test_a_refused_actor_or_other_repo_makes_no_read(self):
        from ccd.daemon import ActionError
        for who, body in (("agent:reviewer", self.body()), ("agent:security-engineer", self.body()),
                          ("agent:implementer", self.body(pr="JayDalool/jay-dev#7"))):
            with self.assertRaises(ActionError):
                await self.daemon.task_work_op_async(self.key, "handoff", body, who)
        self.assertEqual(self.calls, [])
        self.nothing_written()

    async def test_a_failed_timed_out_or_garbled_read_is_503_and_writes_nothing(self):
        from ccd.daemon import ActionError
        for reply in ((1, "", "gh: not logged in"), (124, "", "timed out after 25s"), (0, "not json", ""),
                      (0, "[]", "")):
            self.reply = reply
            with self.assertRaises(ActionError) as e:
                await self.daemon.task_work_op_async(self.key, "handoff", self.body(), "agent:implementer")
            self.assertEqual(e.exception.status, 503)
            self.nothing_written()

    async def test_a_closed_pr_is_409(self):
        from ccd.daemon import ActionError
        self.reply = (0, json.dumps({"state": "MERGED", "headRefOid": self.HEAD, "headRefName": f"{self.key}-x",
                                     "title": "t", "isCrossRepository": False}), "")
        with self.assertRaises(ActionError) as e:
            await self.daemon.task_work_op_async(self.key, "handoff", self.body(), "agent:implementer")
        self.assertEqual(e.exception.status, 409)
        self.nothing_written()

    def test_the_sync_step_without_a_read_fails_closed(self):
        from ccd.daemon import ActionError
        with self.assertRaises(ActionError) as e:
            self.daemon.task_work_op(self.key, "handoff", self.body(), "agent:implementer")
        self.assertEqual(e.exception.status, 409)
        self.nothing_written()
