"""CC-105: the Zaylo Labs website is registered paused, and no test may reach its real checkout.

Nothing here opens, lists, stats or runs git in /srv/server/repos/Zaylolabs-Web, starts a zaylolabs terminal, a child
ccd or cc-terminal, or calls GitHub for that repository: tests/__init__.py points the registry row at an empty temp
folder, and every config below uses a temp path.
"""
import copy
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.websockets import WebSocketDisconnect

from ccd import autonomy, config, profiles, registry, security
from ccd.config import task_projects
from ccd.pipeline import Pipeline, policy
from ccd.tasks import TaskError, TaskStore
from ccd.workmode import WorkMode

import tests
from tests import ZAYLOLABS_ROOT

from .helpers import FakeGitHub, legacy_plan, legacy_start
from .test_api import AUTH, HOST, JSON, PORT, TOKEN, ApiBase
from .test_autonomy import facts

REASON = "Onboarding: Jay confirms the steps in MY_ACTIONS.md"
REPO_ROOT = Path(__file__).resolve().parents[2]
LIVE_WEBSITE = "/srv/server/repos/Zaylolabs-Web"


class SuiteGuard(unittest.TestCase):
    """Runs first (step 1 of CC-105): the guard exists before the registry row does."""

    def test_the_real_checkout_path_is_pinned(self):
        self.assertEqual(ZAYLOLABS_ROOT, LIVE_WEBSITE)

    def test_the_registered_root_is_an_empty_temp_folder(self):
        root = registry.root_of("zaylolabs")
        if root is None:
            self.skipTest("zaylolabs is not registered yet")
        self.assertNotEqual(root, ZAYLOLABS_ROOT)
        self.assertTrue(root.startswith(tests._TMP + os.sep), root)
        self.assertEqual(os.listdir(root), [])  # empty, not missing: terminal tests skip on a missing root


class Pins(unittest.TestCase):
    """The registry row and the profile say the same thing, and nothing is enforced."""

    def setUp(self):
        self.policy = profiles.load()
        self.profile = self.policy.profile("zaylolabs")

    def test_the_row_and_the_profile_carry_one_identical_reason(self):
        # The pause comes only from the registry row; the profile reports it. A row without the key, or with it
        # misspelled or nested, loads unpaused, so the literal text is pinned (CC-105 review condition).
        self.assertEqual(registry.PROJECTS["zaylolabs"].get("paused"), REASON)
        self.assertEqual(registry.paused("zaylolabs"), REASON)
        self.assertEqual(self.profile["enforced"]["paused"], REASON)
        self.assertNotIn("paused", registry.PROJECTS["zaylolabs"]["pipeline"])

    def test_the_profile_loads_clean_and_enforces_nothing(self):
        self.assertEqual(self.policy.problems(), [])
        self.assertEqual(self.policy.profiles["zaylolabs"]["drift"], [])
        p = self.profile
        self.assertEqual((p["mode"], p["decisions"], p["learning"]), ("paused", ["D-008"], "off"))
        self.assertEqual(p["target"], {})
        self.assertEqual(p["enforced"], {"merge": "owner", "night": "normal", "paused": REASON, "ui_fix": "ask"})
        self.assertNotIn("max_lanes", p["enforced"])
        self.assertEqual(p["capabilities"], {"health_checks": False, "auto_rollback": False})

    def test_the_comments_cite_cc_105_and_make_no_claim_the_review_rejected(self):
        # Review round 1: no "added by Jay on <date>" and no D-024 as fact; cite the ticket and its plan gate.
        text = (REPO_ROOT / "policy" / "projects" / "zaylolabs.toml").read_text()
        reg = (REPO_ROOT / "server" / "ccd" / "registry.py").read_text()
        row = reg[reg.index('"zaylolabs":'):reg.index("# Ticket pipeline defaults")]
        for name, chunk in (("profile", text), ("row", row)):
            self.assertIn("CC-105", chunk, name)
            for banned in ("added by Jay", "2026-11-25", "D-024"):
                self.assertNotIn(banned, chunk, name)

    def test_merge_stays_with_jay_and_no_auto_merge_allowlist_exists(self):
        from ccd import merge_policy
        self.assertEqual(policy({}, "zaylolabs")["merge"], "owner")
        self.assertNotIn("zaylolabs", merge_policy.ALLOW)
        self.assertNotIn("zaylolabs", merge_policy.BASE)
        self.assertNotIn("zaylolabs", merge_policy.REQUIRED_CHECKS)
        self.assertEqual(merge_policy.file_reasons("zaylolabs", [{"path": "docs/a.md", "changeType": "MODIFIED"}])[:1],
                         ["zaylolabs has no auto-merge allowlist"])

    def test_the_engine_refuses_every_action_and_enforces_nothing(self):
        for action in autonomy.ACTIONS:
            for env in ("live", "preview"):
                v = autonomy.evaluate(action, self.profile, facts(project="zaylolabs", env=env))
                self.assertEqual((v["outcome"], v["rule"], v["enforced"]), ("refuse", "mode:paused", False),
                                 (action, env))
        # Even if the mode were controlled_production with an empty [target], merge and deploy are never auto.
        loose = copy.deepcopy(self.profile)
        loose["mode"] = "controlled_production"
        loose["enforced"]["paused"] = ""
        for action in ("merge", "deploy"):
            v = autonomy.evaluate(action, loose, facts(project="zaylolabs"))
            self.assertNotEqual(v["outcome"], "auto", action)
            self.assertFalse(v["enforced"])

    def test_the_unpause_must_change_both_halves_at_once(self):
        # c9: lifting the pause is one PR that changes the registry line AND the profile; one half alone fails CI.
        def check(p):
            return profiles.validate_profile(p, self.policy.decisions, "zaylolabs", True)

        both = copy.deepcopy(self.profile)
        both["mode"], both["enforced"]["paused"] = "controlled_production", ""
        self.assertEqual((check(both), profiles.drift("zaylolabs", both))[0], [])
        self.assertEqual(profiles.drift("zaylolabs", both)[0]["field"], "paused")        # profile only: drift
        with mock.patch.dict(registry.PROJECTS["zaylolabs"], {"paused": None}):
            self.assertEqual(profiles.drift("zaylolabs", self.profile)[0]["field"], "paused")   # registry only: drift
            self.assertEqual(profiles.drift("zaylolabs", both), [])                           # both: none
            self.assertEqual(policy({}, "zaylolabs")["merge"], "owner")
        mode_only = copy.deepcopy(self.profile)
        mode_only["mode"] = "controlled_production"
        self.assertTrue(check(mode_only))                                                    # validation error

    def test_the_pause_cannot_be_lifted_by_config(self):
        path = os.path.join(tempfile.mkdtemp(prefix="zl-cfg-"), "config.json")
        with open(path, "w") as f:
            json.dump({"projects": [{"key": "zaylolabs", "path": tempfile.mkdtemp(prefix="zl-root-"), "paused": "",
                                     "pipeline": {"merge": "low-risk"}}]}, f)
        cfg = config.load(path)
        self.assertEqual(registry.paused("zaylolabs"), REASON)
        self.assertEqual(policy({}, "zaylolabs")["merge"], "owner")
        self.assertEqual(cfg["projects"][0]["prefix"], "ZL")


class MyActions(unittest.TestCase):
    EXPECTED = (
        "1/7 Before deploy: check checkout .git/config; no zaylolabs config entry",
        "2/7 Say whether a push to main deploys the website",
        "3/7 After deploy: check the checkout, add config entry, restart",
        "4/7 Choose the website's Project Lead, or none for now",
        "5/7 Create the Slack channel and map it in config",
        "6/7 Decide the health check; capabilities stay false until rehearsed",
        "7/7 Merge the unpause PR after steps 1 to 6",
    )

    def lines(self):
        text = (REPO_ROOT / "docs" / "jay" / "MY_ACTIONS.md").read_text().splitlines()
        return [ln for ln in text if "CC-105" in ln]

    def test_the_lines_are_in_order_one_checkbox_ten_words_with_a_real_link(self):
        parsed = []
        for ln in self.lines():
            m = re.fullmatch(r"- \[ \] CC-105 · (.+) · (docs/runbooks/zaylolabs-onboarding\.md)", ln)
            self.assertTrue(m, ln)
            self.assertLessEqual(len(m.group(1).split()), 10, ln)
            self.assertTrue((REPO_ROOT / m.group(2)).is_file())
            parsed.append(m.group(1))
        # Jay deletes a line when it is done, so what is left is an in-order subsequence of the seven.
        it = iter(self.EXPECTED)
        self.assertTrue(all(any(p == e for e in it) for p in parsed), parsed)


class DeployGate(unittest.TestCase):
    """c7, on Pipeline directly: the paused API would refuse an agent earlier, so this is the gate underneath."""

    def setUp(self):
        self.enterContext(legacy_plan())    # CC-191: the fixtures here plan unsized tickets and need them accepted
        self.ts = TaskStore(":memory:", [{"key": "zaylolabs", "name": "Zaylo Labs Website", "prefix": "ZL"}])
        self.pl = Pipeline(self.ts)
        from .test_pipeline import HEAD, PLAN
        t, _ = self.ts.create("zaylolabs", "Launch page")
        self.key = k = t["key"]
        self.pl.plan(k, PLAN, "agent:planner")
        with legacy_start():
            self.pl.start(k, f"{k}-launch", f"/srv/server/worktrees/zl/{k}", "agent:coordinator")
        self.ts.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        pr = {"ref": "JayDalool/Zaylolabs-Web#1", "head": HEAD, "ciGreen": True, "draft": False}
        self.pl.review(k, "APPROVE", HEAD, "agent:reviewer", session="review-1", pr=pr)
        self.pl.confirm(k, "merge", "jay")
        self.ts.update(k, {"status": "VERIFYING"}, "system:automation", trigger="PR #1 merged")
        self.pl.merged(k, "JayDalool/Zaylolabs-Web#1", "f" * 40)

    def test_a_live_deploy_waits_for_jay_and_an_agent_cannot_approve_it(self):
        k = self.key
        self.pl.deploy_request(k, "live", "launch page", "preview checked", "agent:coordinator")
        self.assertEqual(self.pl.work(k)["gate"], "deploy")
        with self.assertRaises(TaskError) as e:
            self.pl.deployed(k, "live", "pass", "health 200", "agent:coordinator")
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(TaskError):
            self.pl.confirm(k, "deploy", "agent:coordinator")
        self.pl.confirm(k, "deploy", "jay")
        t, _, _ = self.pl.deployed(k, "live", "pass", "health 200", "agent:coordinator")
        self.assertEqual(self.pl.work(k)["deploy"]["result"], "pass")

    def test_preview_and_dev_need_no_gate_as_for_every_project(self):
        for env in ("preview", "dev"):
            self.pl.deploy_request(self.key, env, f"{env} build", "", "agent:coordinator")
            w = self.pl.work(self.key)
            self.assertIsNone(w["gate"], env)
            self.assertEqual(w["deploy"]["approvedBy"], "policy", env)


class ZlBase(ApiBase):
    """Over HTTP with a ZL entry in the test config and ZL in dispatch_projects, so a 409 is the pause and not a
    missing project. The checkout is a temp folder (MISSING: a path that does not exist; TASK_ONLY: the entry is in
    task_projects instead of projects; the runbook's entry is in projects)."""
    DEV = "d" * 43
    MISSING = False
    TASK_ONLY = False

    def setUp(self):
        self.zl_root = tempfile.mkdtemp(prefix="zl-api-")
        if self.MISSING:
            self.zl_root = os.path.join(self.zl_root, "nothing-here")
            p = mock.patch.dict(registry.PROJECTS["zaylolabs"], {"root": self.zl_root})
            p.start()
            self.addCleanup(p.stop)
        zl = {"key": "zaylolabs", "name": "Zaylo Labs Website", "repo": "JayDalool/Zaylolabs-Web",
              "path": self.zl_root, "branch": "main", "model": "opus", "effort": "", "index": ""}
        real_cfg = ApiBase.setUp.__globals__["cfg"]

        def zl_cfg(**over):
            c = real_cfg(**over)
            entry = dict(zl, session="zaylolabs", ui_tests="docs/jay/UI_TESTS.md",
                         actions="docs/jay/MY_ACTIONS.md", links=[], commands=[])
            if self.TASK_ONLY:
                c["task_projects"] = list(c.get("task_projects") or []) + [{"key": "zaylolabs"}]
            else:
                c["projects"].append(entry)
            c["dispatch_projects"] = ["samvision", "gauzemate", "zaylolabs"]
            return c

        class ZlGitHub(FakeGitHub):
            def __init__(self):
                super().__init__()
                self.data["zaylolabs"] = {"issues": [], "prs": [], "merged": [], "closed": [], "ci": []}

        for target, value in ((f"{ApiBase.__module__}.cfg", zl_cfg), (f"{ApiBase.__module__}.FakeGitHub", ZlGitHub)):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        super().setUp()

    def equip(self, daemon):
        from ccd import attachments as attach_mod
        from ccd import gitops, search
        from ccd import pty as pty_mod
        from ccd.files import Roots
        daemon.dev_gate = security.DeveloperGate(self.DEV)
        from ccd import hq as hq_mod
        hq_base = tempfile.mkdtemp(prefix="zl-hq-")
        daemon.hq = hq_mod.HqStore(os.path.join(hq_base, "hq.db"), os.path.join(hq_base, "project-logos"))
        self.addCleanup(daemon.hq.close)
        daemon.work = WorkMode(os.path.join(tempfile.mkdtemp(prefix="zl-work-"), "work-mode.json"))
        # Roots() reads the registry: the zaylolabs root is the empty temp folder from tests/__init__.py.
        daemon.files = Roots(upload_max=4096)
        base = tempfile.mkdtemp(prefix="zl-att-")
        daemon.attachments = attach_mod.Attachments(os.path.join(base, "att.db"), os.path.join(base, "blobs"), 4096)
        self.addCleanup(daemon.attachments.close)
        daemon.search = search.Search(daemon.files)
        daemon.scm = gitops.SourceControl(daemon.files)
        daemon.ptys = pty_mod.PtyManager(roots={p["prefix"]: p["root"] for p in registry.PROJECTS.values()},
                                         home=tempfile.mkdtemp(prefix="zl-home-"), shell="/bin/sh",
                                         audit=lambda k, t, d: daemon._event("pty", k, t, data=d))

    def dev(self):
        r = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON)
        return dict(JSON, **{"x-ccd-developer": r.json()["session"]})

    def prompts(self):
        return [p for m, p in self.fake.calls if m == "agent.prompt"]

    def as_agent(self, **extra):
        return dict(JSON, **{"x-ccd-actor": "agent:coordinator"}, **extra)

    def jay_ticket(self):
        r = self.client.post("/api/tasks", content=json.dumps({"project": "zaylolabs", "title": "First page"}),
                             headers=JSON)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["key"]



class Api(ZlBase):
    def test_every_agent_action_is_refused_with_the_reason_and_nothing_is_sent(self):
        dev = self.dev()
        body = json.dumps({"project": "zaylolabs"})
        for path in ("/api/tasks/night-shift", "/api/tasks/check", "/api/tasks/ui-test", "/api/jay/go-live"):
            r = self.client.post(path, content=body, headers=dev)
            self.assertEqual(r.status_code, 409, path)
            self.assertIn(REASON, r.json()["error"], path)
        r = self.client.post("/api/jay/merge", content=json.dumps(
            {"project": "zaylolabs", "items": [{"key": "ZL-001", "head": "a" * 40}]}), headers=dev)
        self.assertEqual((r.status_code, REASON in r.json()["error"]), (409, True))
        r = self.post("/api/action/dispatch", {"project": "zaylolabs", "taskId": "#24", "verb": "plan"})
        self.assertEqual((r.status_code, REASON in r.json()["error"]), (409, True))
        self.assertEqual(self.prompts(), [])

    def test_agents_cannot_create_or_step_a_ticket_but_jay_can_still_read_and_create(self):
        key = self.jay_ticket()
        self.assertEqual(key, "ZL-001")
        r = self.client.post("/api/tasks", content=json.dumps({"project": "zaylolabs", "title": "x"}),
                             headers=self.as_agent())
        self.assertEqual(r.status_code, 409)
        from ccd.daemon import Daemon
        for op in Daemon.PIPELINE_OPS:
            r = self.client.post(f"/api/tasks/{key}/work/{op}", content="{}", headers=self.as_agent())
            self.assertEqual(r.status_code, 409, op)
            self.assertIn(REASON, r.json()["error"], op)
        self.assertEqual(self.get(f"/api/tasks/{key}").status_code, 200)
        self.assertEqual(self.get(f"/api/tasks/{key}/work").status_code, 200)
        listing = self.get("/api/tasks?project=zaylolabs").json()
        self.assertEqual([t["key"] for t in listing["tickets"]], [key])
        self.assertEqual(listing["paused"]["zaylolabs"], REASON)

    def test_the_limits_the_runbook_names_are_pinned_as_they_are_today(self):
        # Not covered by the pause (CC-105 review condition 4): an agent can still PATCH and comment on a ZL
        # ticket, and a request without X-CCD-Actor is Jay (except, CC-234, on an agent seat's step). These pins say so;
        # they are not a promise to fix it.
        key = self.jay_ticket()
        r = self.client.patch(f"/api/tasks/{key}", content=json.dumps({"title": "renamed"}), headers=self.as_agent())
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post(f"/api/tasks/{key}/comments", content=json.dumps({"body": "note"}),
                             headers=self.as_agent())
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post(f"/api/tasks/{key}/work/role", content=json.dumps({"role": "planner"}),
                             headers=JSON)               # no X-CCD-Actor: CC-234 c3 refuses it on a seat's step, not as the pause
        self.assertEqual(r.status_code, 403, r.text)
        self.assertNotIn(REASON, r.text)
        events = [e for e in self.get(f"/api/tasks/{key}").json()["timeline"] if e["kind"] == "pipeline.role"]
        self.assertEqual(events, [])                     # nothing was recorded as jay

    EMPTY_PROMPT = "assistant text\n╭" + "─" * 20 + "╮\n│ > " + " " * 16 + "│\n╰" + "─" * 20 + "╯"

    def work_mode_setup(self):
        """Work Mode on for ZL, an idle lead pane at the (temp) ZL root, one open ticket, idle for an hour."""
        self.jay_ticket()
        self.fake.add_agent("wZ:p1", registry.root_of("zaylolabs"), name="zaylolabs", status="idle")
        self.fake.tails["wZ:p1"] = self.EMPTY_PROMPT
        self.client.portal.call(self.daemon.resync, "test")
        r = self.client.put("/api/work-mode/projects/zaylolabs", content=json.dumps({"on": True}), headers=self.dev())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["projects"]["zaylolabs"]["on"])
        self.daemon.work.state.setdefault("zaylolabs", {})["idleSince"] = time.time() - 3600

    def test_work_mode_can_be_switched_on_for_zl_but_the_tick_sends_nothing_while_paused(self):
        # work_set does not check the pause (limit in the runbook); work_tick does. The control: the SAME setup with
        # the pause removed does type a reminder into the ZL lead's pane, so "nothing sent" is the pause and not a
        # setup that could never send (CC-105 user check).
        self.work_mode_setup()
        with mock.patch.dict(registry.PROJECTS["zaylolabs"], {"paused": None}):
            self.client.portal.call(self.daemon.work_tick)
            sent = self.prompts()
            self.assertEqual([p["target"] for p in sent], ["wZ:p1"])
            self.assertIn("ZL-001", sent[0]["text"])
        self.fake.calls.clear()
        self.daemon.work.state["zaylolabs"].update(idleSince=time.time() - 3600, lastReminderAt=None, remindersToday=0)
        self.daemon.work.state["zaylolabs"].pop("nextAt", None)
        self.client.portal.call(self.daemon.work_tick)
        self.assertEqual(self.prompts(), [])
        self.assertEqual(self.daemon.work.get("zaylolabs")["why"], "project paused")
        self.assertTrue(self.get("/api/work-mode").json()["projects"]["zaylolabs"]["paused"])

    def test_a_night_tick_sends_nothing_and_night_shift_cannot_start(self):
        self.work_mode_setup()
        self.client.portal.call(self.daemon.night_tick)
        r = self.client.post("/api/tasks/night-shift", content=json.dumps({"project": "zaylolabs"}), headers=self.dev())
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.prompts(), [])
        self.assertFalse(self.get("/api/night-shift").json()["projects"]["zaylolabs"]["active"])

    def test_a_merge_from_slack_is_refused_with_the_reason(self):
        key = self.jay_ticket()

        class Notifier:                        # only what _slack_ticket reads: replies set to "all", not a client
            settings = {"replyScope": "all"}

            @staticmethod
            def client(project):
                return None

        self.daemon.notifier = Notifier()
        from ccd.daemon import ActionError
        for call in (lambda: self.daemon.act_merge("zaylolabs", [{"key": key, "head": "a" * 40}], via="slack"),
                     lambda: self.daemon.slack_merge(key, "a" * 40)):
            with self.assertRaises(ActionError) as e:
                self.client.portal.call(call)
            self.assertEqual(e.exception.status, 409)
            self.assertIn(REASON, e.exception.message)
        self.assertEqual(self.prompts(), [])

    def test_link_is_refused_for_jay_too_and_relate_link_and_milestone_are_not_covered_for_an_agent(self):
        key = self.jay_ticket()
        other = self.client.post("/api/tasks", content=json.dumps({"project": "zaylolabs", "title": "two"}),
                                 headers=JSON).json()["key"]
        r = self.client.post(f"/api/tasks/{key}/work/link", content=json.dumps({"pr": "JayDalool/Zaylolabs-Web#1"}),
                             headers=JSON)
        # link refuses with its own sentence (Pipeline.link, ccd/pipeline.py: `if registry.paused(project)`), not the
        # reason text; it is the registry pause that raises it, and it does so for Jay as well.
        self.assertEqual((r.status_code, r.json()["error"]),
                         (409, "zaylolabs is paused; nothing is pinned there, not even by Jay"), r.text)
        agent = self.as_agent()
        r = self.client.post(f"/api/tasks/{key}/relations", content=json.dumps({"kind": "related", "target": other}),
                             headers=agent)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post(f"/api/tasks/{key}/links", content=json.dumps(
            {"kind": "pr", "ref": "JayDalool/Zaylolabs-Web#1"}), headers=agent)
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post("/api/milestones/zaylolabs", content=json.dumps({"track": "technical", "title": "Launch"}),
                             headers=dict(JSON, **{"x-ccd-actor": "agent:lead-zaylolabs"}))   # the project's lead
        self.assertIn(r.status_code, (200, 201), r.text)

    def test_the_cli_says_paused_for_zl(self):
        import contextlib
        import io
        from ccd import pipeline_cli
        self.jay_ticket()
        out = self.get("/api/tasks?project=zaylolabs").json()
        old = pipeline_cli.call
        pipeline_cli.call = lambda *a, **k: (0, out)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                pipeline_cli.main(["tasks", "zaylolabs"])
        finally:
            pipeline_cli.call = old
        self.assertTrue(buf.getvalue().startswith(f"PAUSED: {REASON}"))
        self.assertNotIn("ZL-001", buf.getvalue())

    def test_the_unpause_still_leaves_merge_with_jay_and_the_auto_merge_list_alone(self):
        with mock.patch.dict(registry.PROJECTS["zaylolabs"], {"paused": None}):
            self.assertEqual(self.daemon._auto_merge_projects(), ["commandcenter"])
            self.assertEqual(policy({}, "zaylolabs")["merge"], "owner")
            self.assertEqual(profiles.load().profile("zaylolabs")["target"], {})

    def test_scm_changes_and_uploads_need_the_unlock_too(self):
        for path in ("/api/scm/commit", "/api/scm/stage-all", "/api/files/upload"):
            r = self.client.post(path, content=json.dumps({"project": "zaylolabs"}), headers=JSON)
            self.assertEqual(r.status_code, 403, path)

    def test_the_route_table_has_no_way_to_lift_the_pause(self):
        paths = {getattr(r, "path", "") for r in self.app.routes}
        self.assertFalse([p for p in paths if "pause" in p.lower() or "resume" in p.lower()], paths)

    def test_the_workspace_is_read_only_without_developer_unlock(self):
        self.assertEqual(self.get("/api/files/list?project=zaylolabs").status_code, 200)    # temp root, empty
        r = self.client.post("/api/files/save", content=json.dumps(
            {"project": "zaylolabs", "path": "a.txt", "content": "x"}), headers=JSON)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(os.listdir(self.zl_root), [])
        self.assertEqual(os.listdir(registry.root_of("zaylolabs")), [])
        for name in ("repo:ZL", "codex:ZL", "claude:ZL"):
            with self.assertRaises(WebSocketDisconnect) as e:
                with self.client.websocket_connect(
                        f"/api/pty/{name}?cols=80&rows=24", subprotocols=["ccd.v1", f"ccd-token.{TOKEN}"],
                        headers=dict(HOST, origin=f"http://127.0.0.1:{PORT}")) as ws:
                    ws.receive_text()
            self.assertEqual(e.exception.code, 4403, name)

    def test_protected_names_stay_refused_even_with_the_unlock(self):
        for rel in (".env", ".git/config"):
            r = self.client.get(f"/api/files/read?project=zaylolabs&path={rel}", headers=self.dev())
            self.assertEqual(r.status_code, 403, rel)

    def test_workspace_projects_lists_zaylolabs_without_running_git_anywhere_live(self):
        # Limit the registry to this one row so the listing runs git only in the empty temp folder.
        with mock.patch.dict(registry.PROJECTS, {"zaylolabs": registry.PROJECTS["zaylolabs"]}, clear=True):
            rows = self.get("/api/workspace/projects").json()["projects"]
        row = rows[0]
        self.assertEqual((len(rows), row["key"], row["prefix"], row["exists"]), (1, "zaylolabs", "ZL", True))
        self.assertTrue(row["root"].startswith(tests._TMP + os.sep))


class NoConfigEntry(ApiBase):
    """Registered but not configured: ccd knows the prefix and holds no project, poll or Slack row for it."""
    DEV = "d" * 43

    def equip(self, daemon):
        daemon.dev_gate = security.DeveloperGate(self.DEV)

    def test_merge_go_live_and_the_polls_never_reach_it(self):
        r = self.client.post("/api/developer/unlock", content=json.dumps({"token": self.DEV}), headers=JSON)
        dev = dict(JSON, **{"x-ccd-developer": r.json()["session"]})
        for path, body in (("/api/jay/merge", {"project": "zaylolabs", "items": [{"key": "ZL-001", "head": "a" * 40}]}),
                           ("/api/jay/go-live", {"project": "zaylolabs"}),
                           ("/api/tasks/night-shift", {"project": "zaylolabs"})):
            r = self.client.post(path, content=json.dumps(body), headers=dev)
            self.assertEqual(r.status_code, 404, (path, r.text))
        asked = []
        real = self.gh.__class__.__call__
        self.gh.__class__.__call__ = lambda me, project: (asked.append(project["key"]), real(me, project))[1]
        try:
            self.client.portal.call(self.daemon.poll_github_once)
        finally:
            self.gh.__class__.__call__ = real
        self.assertTrue(asked)
        self.assertNotIn("zaylolabs", asked)
        self.assertNotIn("zaylolabs", [p["key"] for p in self.daemon.cfg["projects"]])

    def test_nothing_acts_on_a_project_that_has_no_config_entry(self):
        r = self.client.post("/api/tasks", content=json.dumps({"project": "zaylolabs", "title": "x"}), headers=JSON)
        self.assertEqual(r.status_code, 404, r.text)
        for path, body in (("/api/action/dispatch", {"project": "zaylolabs", "taskId": "#24", "verb": "plan"}),
                           ("/api/tasks/night-shift", {"project": "zaylolabs"}),
                           ("/api/jay/go-live", {"project": "zaylolabs"})):
            r = self.client.post(path, content=json.dumps(body), headers=JSON)
            self.assertIn(r.status_code, (403, 404), path)     # 403: Developer Unlock is checked before the project
            self.assertNotIn("paused", r.text, path)
        self.assertNotIn("zaylolabs", [p["key"] for p in self.daemon._projects()])
        self.assertNotIn("zaylolabs", self.gh.data)


class TaskProjectsEntry(ZlBase):
    """The runbook's entry is read as a project, but the same pause must hold when ZL is only in task_projects."""
    TASK_ONLY = True

    def test_the_pause_still_applies(self):
        key = self.jay_ticket()
        r = self.client.post("/api/tasks", content=json.dumps({"project": "zaylolabs", "title": "x"}),
                             headers=self.as_agent())
        self.assertEqual(r.status_code, 409)
        r = self.client.post(f"/api/tasks/{key}/work/plan", content=json.dumps({"plan": {"summary": "x"}}),
                             headers=self.as_agent())
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/api/tasks/check", content=json.dumps({"project": "zaylolabs"}), headers=self.dev())
        self.assertEqual((r.status_code, REASON in r.json()["error"]), (409, True))
        self.assertEqual(self.prompts(), [])


class MissingCheckoutApi(ZlBase):
    MISSING = True

    def test_ccd_runs_and_every_workspace_read_is_a_404(self):
        self.assertTrue(self.daemon.snap is not None)                       # the daemon started
        for path in ("/api/files/list?project=zaylolabs", "/api/files/read?project=zaylolabs&path=a.txt",
                     "/api/scm/status?project=zaylolabs"):
            self.assertEqual(self.get(path).status_code, 404, path)
        with mock.patch.dict(registry.PROJECTS, {"zaylolabs": registry.PROJECTS["zaylolabs"]}, clear=True):
            row = self.get("/api/workspace/projects").json()["projects"][0]
        self.assertEqual((row["key"], row["exists"], row["branch"]), ("zaylolabs", False, None))
        self.assertFalse(os.path.exists(self.zl_root))

    def test_the_polls_do_not_raise_and_other_projects_are_still_polled(self):
        self.gh.fail = True
        before = self.gh.calls
        self.client.portal.call(self.daemon.poll_github_once)
        self.assertGreater(self.gh.calls, before)
        self.gh.fail = False
        self.client.portal.call(self.daemon.poll_github_once)
        self.client.portal.call(self.daemon.poll_git_once)
        self.assertIsNotNone(self.daemon.git["asOf"])


class MissingCheckout(unittest.TestCase):
    def test_a_missing_root_never_stops_the_workspace_or_a_terminal_lookup(self):
        gone = os.path.join(tempfile.mkdtemp(prefix="zl-gone-"), "nothing-here")
        from ccd import pty
        from ccd.files import FileError, Roots
        with mock.patch.dict(registry.PROJECTS["zaylolabs"], {"root": gone}):
            roots = Roots()
            with self.assertRaises(FileError) as e:
                roots.root("zaylolabs")
            self.assertEqual(e.exception.status, 404)
            for name in ("repo:ZL", "claude:ZL", "codex:ZL"):
                with self.assertRaises(pty.PtyError) as e:
                    pty.session_cwd(name)
                self.assertEqual(e.exception.status, 404)
        self.assertFalse(os.path.exists(gone))                    # nothing created it either


class ConfigEntry(unittest.TestCase):
    """The config entry is Jay's step; these run on temp configs only."""

    def load(self, entry):
        path = os.path.join(tempfile.mkdtemp(prefix="zl-cfg-"), "config.json")
        with open(path, "w") as f:
            json.dump({"projects": [], "task_projects": [entry]}, f)
        return config.load(path)

    def test_an_entry_without_prefix_or_repo_is_filled_from_the_registry(self):
        cfg = self.load({"key": "zaylolabs"})
        p = cfg["task_projects"][0]
        self.assertEqual((p["prefix"], p["repo"], p["name"]), ("ZL", "JayDalool/Zaylolabs-Web", "Zaylo Labs Website"))

    def test_a_project_entry_gets_an_empty_path_by_default(self):
        path = os.path.join(tempfile.mkdtemp(prefix="zl-cfg-"), "config.json")
        with open(path, "w") as f:
            json.dump({"projects": [{"key": "zaylolabs"}]}, f)
        p = config.load(path)["projects"][0]
        self.assertEqual((p["prefix"], p["repo"], p["path"]), ("ZL", "JayDalool/Zaylolabs-Web", ""))

    def test_a_contradicting_prefix_or_repo_stops_start_up(self):
        for entry in ({"key": "zaylolabs", "prefix": "ZZ"}, {"key": "zaylolabs", "repo": "JayDalool/Other"}):
            with self.assertRaises(registry.RegistryError):
                self.load(entry)

    def test_rolling_back_the_row_while_the_entry_stays(self):
        # Why the runbook removes the config entry BEFORE reverting the row: an entry without a prefix stops ccd,
        # and an entry that names prefix ZL loads the project UNPAUSED.
        without = {k: v for k, v in registry.PROJECTS.items() if k != "zaylolabs"}
        with mock.patch.dict(registry.PROJECTS, without, clear=True):
            with self.assertRaises(registry.RegistryError):
                self.load({"key": "zaylolabs"})
            cfg = self.load({"key": "zaylolabs", "prefix": "ZL"})
            self.assertEqual(cfg["task_projects"][0]["prefix"], "ZL")
            self.assertIsNone(registry.paused("zaylolabs"))

    def test_removing_the_row_lifts_the_pause_on_kept_tickets(self):
        # The limit the runbook states: _not_paused asks only the registry (daemon.py), never the config entry, so
        # once the row is gone an agent step on an existing ZL ticket is no longer refused. Jay cancels every open
        # ZL ticket (archived ones too) BEFORE the rollback; archiving alone leaves the status open and pipeline steps
        # do not refuse archived tickets (CC-105 review). This test proves only the pause helper's behaviour, not that
        # the rollback steps stop a ticket's progress.
        from ccd.daemon import ActionError, Daemon
        with self.assertRaises(ActionError) as e:
            Daemon._not_paused("zaylolabs", "agent work")
        self.assertEqual(e.exception.status, 409)
        without = {k: v for k, v in registry.PROJECTS.items() if k != "zaylolabs"}
        with mock.patch.dict(registry.PROJECTS, without, clear=True):
            self.assertIsNone(registry.paused("zaylolabs"))
            Daemon._not_paused("zaylolabs", "agent work")          # no longer raises

    def test_with_the_row_gone_and_no_entry_the_ticket_database_still_opens(self):
        path = os.path.join(tempfile.mkdtemp(prefix="zl-db-"), "tasks.db")
        ts = TaskStore(path, [{"key": "commandcenter"}, {"key": "zaylolabs"}])
        key = ts.create("zaylolabs", "kept")[0]["key"]
        ts.close()
        self.assertEqual(key, "ZL-001")
        without = {k: v for k, v in registry.PROJECTS.items() if k != "zaylolabs"}
        with mock.patch.dict(registry.PROJECTS, without, clear=True):
            reopened = TaskStore(path, [{"key": "commandcenter"}])
            try:
                self.assertEqual(reopened.get("ZL-001")["title"], "kept")
                self.assertEqual(policy({"project": "zaylolabs"})["merge"], "owner")
            finally:
                reopened.close()
        con = sqlite3.connect(path)
        try:
            self.assertEqual(con.execute("SELECT prefix FROM task_projects WHERE key='zaylolabs'").fetchone(), ("ZL",))
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
