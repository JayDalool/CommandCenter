"""The HTTP/WS surface: what exists, who may call it, what leaves it."""
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from ccd import coordinators, coordid, security
from ccd.api import create_app
from ccd.daemon import DISPATCH_TEMPLATE, Daemon
from ccd.herdr import Herdr
from ccd.config import task_projects
from ccd.store import Store
from ccd.tasks import TaskStore

from . import ZAYLOLABS_ROOT
from .fake_herdr import FakeHerdr
from .helpers import PROJECTS, WORKTREES, FakeGitHub, cfg, fake_git, fake_host, legacy_plan, new_db, wait_sync

PORT = 7777
TOKEN = "t" * 43
HOST = {"host": f"127.0.0.1:{PORT}"}
AUTH = dict(HOST, **{"x-ccd-token": TOKEN})
JSON = dict(AUTH, **{"content-type": "application/json"})

ALLOWED = {
    ("GET", "/api/fleet"),
    ("GET", "/api/health"), ("GET", "/api/state"), ("GET", "/api/activity"),
    ("GET", "/api/agents/{agent_id}/tail"), ("WS", "/api/events"),
    ("POST", "/api/action/answer"), ("POST", "/api/action/focus"),
    ("POST", "/api/action/ack"), ("POST", "/api/action/dispatch"),
    # P4B ticket system: product data, no infrastructure reach
    ("GET", "/api/development"),
    ("GET", "/api/tasks"), ("POST", "/api/tasks"), ("GET", "/api/tasks/import-preview"),
    ("POST", "/api/tasks/check"), ("POST", "/api/tasks/night-shift"),
    ("GET", "/api/night-shift"), ("POST", "/api/night-shift/end"),
    ("POST", "/api/tasks/ui-test"), ("GET", "/api/ui-tests"), ("POST", "/api/ui-tests/decide"),
    ("GET", "/api/jay/merge"), ("POST", "/api/jay/merge"), ("POST", "/api/jay/go-live"),
    ("POST", "/api/jay/update-branch"),
    # HQ QC (CC-122): read the cards; Jay AND Developer Unlock records a pass or fail (a fail also reaches the lead)
    ("GET", "/api/qc/cards"), ("POST", "/api/qc/decide"),
    ("GET", "/api/tasks/{key}"), ("PATCH", "/api/tasks/{key}"), ("GET", "/api/tasks/{key}/context"),
    ("POST", "/api/tasks/{key}/comments"), ("POST", "/api/tasks/{key}/relations"),
    ("POST", "/api/tasks/{key}/links"),
    # Workspace: registered roots only; every write needs Developer Unlock too
    ("GET", "/api/development/{key}/commits"), ("GET", "/api/workspace/projects"),
    ("GET", "/api/files/list"), ("GET", "/api/files/read"), ("GET", "/api/files/download"),
    ("POST", "/api/files/save"), ("POST", "/api/files/upload"),
    ("GET", "/api/attachments"), ("POST", "/api/attachments"), ("GET", "/api/attachments/{aid}/download"),
    ("DELETE", "/api/attachments/{aid}"),
    ("GET", "/api/developer"), ("POST", "/api/developer/unlock"), ("POST", "/api/developer/lock"),
    ("POST", "/api/developer/lock-all"), ("GET", "/api/developer/devices"),
    ("GET", "/api/desktop/launcher"), ("GET", "/api/desktop/launcher/download"),
    # Workstation: explorer ops, search, source control (no push/reset/force), Claude input, terminals
    ("POST", "/api/files/mkdir"), ("POST", "/api/files/rename"), ("POST", "/api/files/duplicate"),
    ("POST", "/api/files/remove"), ("GET", "/api/search/files"), ("GET", "/api/search/text"),
    ("GET", "/api/scm/status"), ("GET", "/api/scm/diff"), ("GET", "/api/scm/ticket-branch"),
    ("POST", "/api/scm/stage"), ("POST", "/api/scm/unstage"), ("POST", "/api/scm/stage-all"),
    ("POST", "/api/scm/discard"), ("POST", "/api/scm/commit"), ("POST", "/api/scm/branch"),
    ("POST", "/api/action/prompt"), ("POST", "/api/action/key"),
    # CC-109: resolve the current lead in ccd so a stale Task Room cannot address a reused pane.
    ("POST", "/api/task-room/ask"),
    ("POST", "/api/coordinators/adopt"),
    ("GET", "/api/tasks/{key}/work"), ("POST", "/api/tasks/{key}/work/{op}"), ("GET", "/api/flow"), ("GET", "/api/release"), ("PUT", "/api/release/window"), ("PUT", "/api/release/projects/{project}"), ("PUT", "/api/release/projects/{project}/policy"), ("GET", "/api/work-mode"), ("PUT", "/api/work-mode/projects/{project}"),
    # CC-064 (a): Jay with Developer Unlock saves the weekly budget and the per-app shares; nothing is held
    ("POST", "/api/budgets/week"), ("POST", "/api/budgets/shares"),
    ("POST", "/api/budgets/release"),
    # Control room: Jay answers Claude's questions (resumes the same task session); the readable record
    ("POST", "/api/tasks/{key}/answers"), ("GET", "/api/tasks/{key}/record"),
    # SSH sign-in: cc-session (over Jay's SSH login) mints a one-time code; the page redeems it once
    ("POST", "/api/developer/handoff"), ("POST", "/api/developer/redeem"),
    ("GET", "/api/pty"), ("POST", "/api/pty/close"), ("WS", "/api/pty/{name}"),
    # v2 Phase 1: Project Operating Profiles, read-only
    ("GET", "/api/profiles"), ("GET", "/api/autonomy"), ("GET", "/api/decisions"), ("GET", "/api/inbox"), ("GET", "/api/audit"), ("GET", "/api/usage"), ("GET", "/api/notify"), ("PUT", "/api/notify"), ("POST", "/api/notify/test"), ("POST", "/api/hooks/ask"), ("POST", "/api/notify/summary"), ("GET", "/api/actors"), ("POST", "/api/actors/issue"), ("POST", "/api/actors/revoke"), ("GET", "/api/workers"), ("GET", "/api/broker"), ("POST", "/api/workers/enrol"),
    ("POST", "/api/workers/heartbeat"), ("POST", "/api/workers/approve"), ("POST", "/api/workers/revoke"),
    # Onboarding groundwork (D-024 proposed): 404 unless config onboarding_groundwork is true; records only.
    ("GET", "/api/onboarding"), ("GET", "/api/onboarding/agents"), ("GET", "/api/onboarding/agents/{id}"),
    ("POST", "/api/onboarding/agents/{id}/retire"), ("POST", "/api/onboarding/agents/{id}/amend"),
    ("GET", "/api/onboarding/roles"), ("GET", "/api/onboarding/projects/{project}/agents"), ("GET", "/api/onboarding/drafts"), ("POST", "/api/onboarding/drafts"),
    ("GET", "/api/onboarding/drafts/{id}"), ("PUT", "/api/onboarding/drafts/{id}"),
    ("POST", "/api/onboarding/drafts/{id}/discard"), ("POST", "/api/onboarding/drafts/{id}/register"),
    ("POST", "/api/onboarding/validate"), ("GET", "/api/onboarding/events"), ("GET", "/api/onboarding/budgets"),
    # Messages (Jay's answers C1-C8): conversations with the CTO and project leads; a fixed nudge, never Jay's words
    ("GET", "/api/chat"), ("GET", "/api/chat/{conv}"), ("POST", "/api/chat/{conv}/messages"),
    ("POST", "/api/chat/{conv}/seen"), ("GET", "/api/chat/{conv}/inbox"), ("POST", "/api/chat/{conv}/start"),
    ("POST", "/api/chat/files"), ("GET", "/api/chat/files/{fid}"),
    # HQ next (ccd/hq.py): milestones are notes like Messages; the briefing is read-only; a logo upload is Jay +
    # Developer Unlock, typed from its bytes and only ever served as an attachment
    ("GET", "/api/milestones"), ("POST", "/api/milestones/{project}"), ("PUT", "/api/milestones/{project}/order"),
    ("PATCH", "/api/milestones/{project}/{mid}"), ("DELETE", "/api/milestones/{project}/{mid}"),
    ("GET", "/api/briefing"), ("GET", "/api/projects/logos"), ("PUT", "/api/projects/{project}/logo"),
    ("GET", "/api/projects/{project}/logo"), ("DELETE", "/api/projects/{project}/logo"),
}
JAY_PRESSES = {"/api/jay/merge", "/api/jay/go-live", "/api/jay/update-branch"}
FORBIDDEN_WORDS = ("merge", "deploy", "prod", "docker", "secret", "config", "rule", "git", "apply", "exec", "push",
                   "reset", "force", "sudo",
                   "shell", "run", "kill", "restart", "delete", "worktree", "settings")


# CC-062: the project paths in tests.helpers are the real repos, so the API tests used to read live checklists and
# agent folders (CC-061 found it through a failing NoSecrets scan). NoLiveData gives every project a throwaway root and
# an audit hook fails the test if anything still touches the live repos, the worktrees or ~/command-center.
LIVE_ROOTS = tuple(sorted({os.path.realpath(p) for p in
                           [q["path"] for q in PROJECTS] + [w for ws in WORKTREES.values() for w in ws]
                           + ["/srv/server/worktrees", os.path.expanduser("~/command-center")]}))
# CC-105: the Zaylo Labs checkout is a live root too. Kept as an unresolved string (no realpath, which would stat it)
# and matched before any realpath, so the tripwire itself never touches that folder.
ZL_LIVE = os.path.abspath(ZAYLOLABS_ROOT)
_WATCH = {"on": False, "hits": []}
_PATH_EVENTS = {"open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rename"}


def _is_live(path):
    try:
        path = os.fsdecode(path)
        # abspath only for the early ZL match (no stat of that checkout). The realpath below runs on the ORIGINAL
        # path: realpath(abspath(p)) would collapse link/../x lexically and miss a symlink into a live root.
        raw = os.path.abspath(path)
        if raw == ZL_LIVE or raw.startswith(ZL_LIVE + os.sep):
            return True
        path = os.path.realpath(path)
    except (TypeError, ValueError):
        return False
    return any(path == r or path.startswith(r + os.sep) for r in LIVE_ROOTS + (ZL_LIVE,))


def _live_data_hook(event, args):
    if not _WATCH["on"]:
        return
    if event in _PATH_EVENTS and args and isinstance(args[0], (str, bytes, os.PathLike)):
        targets = [args[0]]
    elif event == "subprocess.Popen" and len(args) > 2:
        # ccd runs git as `git -C <root> ...` (gitops.py, sources.py), so the cwd alone misses a live-repo read
        # (CC-062 review). Check the cwd and every argument, including the value of --git-dir=<path> style flags.
        targets = [args[2]] if args[2] else []
        for a in (args[1] if isinstance(args[1], (list, tuple)) else [args[1]]):
            if isinstance(a, (str, bytes, os.PathLike)):
                a = os.fsdecode(a)
                targets += [a, a.split("=", 1)[1]] if "=" in a else [a]
    else:
        return
    for target in targets:
        if _is_live(target):
            _WATCH["hits"].append((event, os.fsdecode(target)))

sys.addaudithook(_live_data_hook)  # audit hooks cannot be removed; _WATCH["on"] scopes it to one test


class NoLiveData:
    roots = None

    def make_temp_roots(self):
        self.roots = {}
        for p in PROJECTS:
            root = tempfile.mkdtemp(prefix="nolive-")
            os.makedirs(os.path.join(root, "docs", "jay"))
            self.roots[p["key"]] = root

    def setUp(self):
        if self.roots is None:
            self.make_temp_roots()
        real_cfg = cfg

        def temp_cfg(**over):
            c = real_cfg(**over)
            for p in c["projects"]:
                p["path"] = self.roots[p["key"]]
            return c

        patcher = mock.patch(f"{__name__}.cfg", temp_cfg)
        patcher.start()
        self.addCleanup(patcher.stop)
        _WATCH["hits"].clear()
        _WATCH["on"] = True
        self.addCleanup(self.assert_no_live_reads)
        super().setUp()

    def assert_no_live_reads(self):
        # runs after tearDown, so the daemon threads are already stopped
        _WATCH["on"] = False
        hits, _WATCH["hits"] = sorted(set(_WATCH["hits"])), []
        self.assertEqual(hits, [], "the test touched live project data")


class ApiBase(unittest.TestCase):
    def setUp(self):
        # CC-228: coordid.BINDINGS is one file in the suite-wide state dir. Tests that unlink or rewrite it (the
        # unidentified-coordinator dispatch test, CoordinatorAdopt) left it changed for every later test, so they
        # failed together. Each test now gets its own file, gone with its temp dir.
        bindings_dir = tempfile.mkdtemp(prefix="bindings-")
        self.addCleanup(shutil.rmtree, bindings_dir, ignore_errors=True)
        patcher = mock.patch.object(coordid, "BINDINGS", Path(bindings_dir) / "coordinator-bindings.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = FakeHerdr().start_in_thread()
        self.gh = FakeGitHub()
        self.store = Store(new_db())
        self.cfg = cfg()
        self.tickets = TaskStore(new_db().replace("ccd.db", "tasks.db"), task_projects(self.cfg))
        self.daemon = Daemon(self.cfg, self.store, Herdr(self.fake.path, timeout=2.0), github_fn=self.gh,
                             host_fn=fake_host, git_fn=fake_git, oom_fn=lambda: 0, tasks=self.tickets)
        daemon = self.daemon
        if hasattr(self, "equip"):
            self.equip(daemon)

        @contextlib.asynccontextmanager
        async def lifespan(app):
            daemon.start()
            yield
            await daemon.stop()

        guarded, self.app = create_app(daemon, TOKEN, PORT, lifespan=lifespan, ui=getattr(self, "ui", ""))
        self.client = TestClient(guarded, base_url=f"http://127.0.0.1:{PORT}")
        self.client.__enter__()
        wait_sync(lambda: daemon.snap is not None and daemon.herdr_state["connected"]
                  and daemon.git["asOf"] is not None, what="daemon ready")
        self.settle()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.store.close()
        self.tickets.close()
        self.fake.stop_thread()

    def settle(self):
        before = self.daemon.snap
        self.daemon._dirty.set()
        wait_sync(lambda: self.daemon.snap is not before, what="rederive")

    def get(self, path, **kw):
        return self.client.get(path, headers=kw.pop("headers", AUTH), **kw)

    def post(self, path, body, headers=JSON):
        return self.client.post(path, content=json.dumps(body), headers=headers)


class Surface(NoLiveData, ApiBase):
    def test_route_table_is_exactly_the_allowlist(self):
        table = set()
        for r in self.app.state.routes_table:
            methods = getattr(r, "methods", None)
            if methods is None:
                table.add(("WS", r.path))
            else:
                table |= {(m, r.path) for m in methods if m != "HEAD"}
        self.assertEqual(table, ALLOWED)

    def test_no_route_names_a_forbidden_capability(self):
        for _, path in ALLOWED:
            if path in JAY_PRESSES:
                continue
            for word in FORBIDDEN_WORDS:
                self.assertNotIn(word, path.lower(), f"{path} mentions {word}")

    def test_fleet_report_is_for_jay_and_the_cto_only(self):
        # CC-079: counts of production accounts. Other agents get 403; the answer carries the written definition.
        from unittest import mock
        self.assertEqual(self.client.get("/api/fleet").status_code, 401)
        self.assertEqual(self.get("/api/fleet", headers={**AUTH, "X-CCD-Actor": "agent:developer"}).status_code, 403)
        with mock.patch("ccd.fleet.build", return_value={"total": {"accounts": 0}}), \
                mock.patch("ccd.fleet._cache", {"at": 0.0, "report": None}):
            for who in ("jay", "agent:cto"):
                r = self.get("/api/fleet", headers={**AUTH, "X-CCD-Actor": who})
                self.assertEqual(r.status_code, 200)
        self.assertEqual(self.post("/api/fleet", {}).status_code, 405)

    def test_profiles_are_read_only_and_token_gated(self):
        # v2 Phase 1: GET /api/profiles shows policy; nothing changes it over HTTP.
        self.assertEqual(self.client.get("/api/profiles").status_code, 401)
        body = self.get("/api/profiles").json()
        self.assertEqual(body["problems"], [])
        self.assertEqual(body["projects"]["gauzemate"]["mode"], "paused")
        self.assertRegex(body["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.post("/api/profiles", {}).status_code, 405)
        self.assertTrue(any(e["kind"] == "policy.loaded" for e in self.store.since(0)))

    def test_autonomy_shadow_is_read_only_and_token_gated(self):
        # v2 Phase 1 (D-008): the engine's shadow record is visible; nothing over HTTP changes or enables it.
        self.assertEqual(self.client.get("/api/autonomy").status_code, 401)
        body = self.get("/api/autonomy").json()
        self.assertEqual(body["mode"], "shadow")
        self.assertIn("disagreements", body)
        self.assertEqual(self.post("/api/autonomy", {}).status_code, 405)

    def test_decisions_are_read_only_and_token_gated(self):
        # v2 Phase 1 PR 4: Decision and Approval records are visible; nothing over HTTP writes them.
        self.assertEqual(self.client.get("/api/decisions").status_code, 401)
        body = self.get("/api/decisions").json()
        self.assertIn("approvals", body)
        self.assertEqual(self.get("/api/decisions?state=bogus").status_code, 400)
        self.assertEqual(self.get("/api/decisions?limit=x").status_code, 400)
        self.assertEqual(self.post("/api/decisions", {}).status_code, 405)

    def test_only_the_approved_jay_presses_live_under_api_jay(self):
        # Merge and Go Live (2026-10-09, Jay): Jay + Developer Unlock approve exactly what is listed and ask the
        # coordinator to act by the repo's workflow; ccd merges and deploys nothing. Nothing else may join them.
        self.assertEqual({p for _, p in ALLOWED if p.startswith("/api/jay/")}, JAY_PRESSES)
        for path in ("/api/jay/merge", "/api/jay/go-live", "/api/jay/update-branch"):
            self.assertEqual(self.post(path, {"project": "samvision"}).status_code, 403, path)

    def test_unknown_paths_404_and_wrong_methods_405(self):
        self.assertEqual(self.get("/api/merge").status_code, 404)
        self.assertEqual(self.post("/api/action/merge", {}).status_code, 404)
        self.assertEqual(self.get("/api/action/answer").status_code, 405)
        self.assertEqual(self.post("/api/state", {}).status_code, 405)


class Guarding(NoLiveData, ApiBase):
    def test_health_is_open_but_nothing_else_is(self):
        self.assertEqual(self.client.get("/api/health", headers=HOST).status_code, 200)
        for path in ("/api/state", "/api/activity", "/api/agents/wE:p2/tail"):
            self.assertEqual(self.client.get(path, headers=HOST).status_code, 401, path)

    def test_wrong_token_is_refused(self):
        r = self.client.get("/api/state", headers=dict(HOST, **{"x-ccd-token": "nope"}))
        self.assertEqual(r.status_code, 401)

    def test_dns_rebinding_host_is_refused(self):
        r = self.client.get("/api/state", headers=dict(AUTH, host=f"evil.example:{PORT}"))
        self.assertEqual(r.status_code, 403)

    def test_cross_origin_browser_request_is_refused(self):
        r = self.client.get("/api/state", headers=dict(AUTH, origin="https://evil.example"))
        self.assertEqual(r.status_code, 403)
        r = self.client.get("/api/state", headers=dict(AUTH, origin=f"http://127.0.0.1:{PORT}"))
        self.assertEqual(r.status_code, 200)

    def test_actions_need_json_so_a_form_post_cannot_trigger_them(self):
        r = self.client.post("/api/action/focus", content="agentId=wE:p2",
                             headers=dict(AUTH, **{"content-type": "application/x-www-form-urlencoded"}))
        self.assertEqual(r.status_code, 415)
        r = self.client.post("/api/action/focus", content='{"agentId":"wE:p2"}',
                             headers=dict(AUTH, **{"content-type": "text/plain"}))
        self.assertEqual(r.status_code, 415)

    def test_no_cors_headers_are_ever_sent(self):
        r = self.get("/api/state", headers=dict(AUTH, origin=f"http://localhost:{PORT}"))
        self.assertNotIn("access-control-allow-origin", {k.lower() for k in r.headers})
        self.assertEqual(r.headers.get("cache-control"), "no-store")

    def test_websocket_without_token_is_closed(self):
        with self.assertRaises(Exception):
            with self.client.websocket_connect("/api/events", headers=HOST) as ws:
                ws.receive_json()


class Reads(NoLiveData, ApiBase):
    def test_state_shape(self):
        st = self.get("/api/state").json()
        for key in ("seq", "latestSeq", "agents", "coordinators", "projects", "alerts", "host", "sources",
                    "needs", "blocked", "stale", "totals", "health"):
            self.assertIn(key, st)
        self.assertEqual({a["id"] for a in st["agents"]}, {"wE:p2", "wE:p4"})
        self.assertEqual(sorted(st["coordinators"]), ["gauzemate", "gyst", "mfe", "samvision"])
        self.assertIsNone(st["agents"][0]["context"], "context meter deferred: rendered as —")

    def test_health(self):
        h = self.client.get("/api/health", headers=HOST).json()
        self.assertTrue(h["ok"])
        self.assertTrue(h["herdr"]["connected"])
        self.assertIn("calls", h)
        self.assertNotIn("token", json.dumps(h).lower())

    def _release(self, share, name):
        """A throwaway UI release folder named like deploy-web.sh's, with `current` pointing at it (CC-125)."""
        rel = os.path.join(share, "web", "releases", name)
        os.makedirs(rel, exist_ok=True)
        with open(os.path.join(rel, "index.html"), "w") as f:
            f.write("<!doctype html>")
        link = os.path.join(share, "web", "current")
        if os.path.islink(link):
            os.remove(link)
        os.symlink(rel, link)

    def _started(self, share):
        """A client for an app created now, as a daemon start does: the build is read at this moment (CC-125)."""
        guarded, _ = create_app(self.daemon, TOKEN, PORT)
        return TestClient(guarded, base_url=f"http://127.0.0.1:{PORT}")

    def test_health_reports_the_live_build_id_and_commit(self):
        with tempfile.TemporaryDirectory() as share, mock.patch.dict(os.environ, {"CCD_SHARE_DIR": share}):
            self._release(share, "20261207T114320Z-b153d3f")
            raw = self._started(share).get("/api/health", headers=HOST)
            self.assertEqual(raw.json()["build"], {"id": "20261207T114320Z-b153d3f", "commit": "b153d3f"})
            self.assertNotIn(share, raw.text, "the response names the folder, never its path")
            self.assertNotIn("/", json.dumps(raw.json()["build"]))

    def test_health_keeps_the_build_the_process_started_with_when_the_link_moves(self):
        # CC-125 review P1: the link moves at deploy, before the daemon restarts; health must still name the old build.
        with tempfile.TemporaryDirectory() as share, mock.patch.dict(os.environ, {"CCD_SHARE_DIR": share}):
            self._release(share, "20261207T114320Z-b153d3f")
            running = self._started(share)
            self.assertEqual(running.get("/api/health", headers=HOST).json()["build"]["commit"], "b153d3f")
            self._release(share, "20261207T074334Z-7a6b784")
            self.assertEqual(running.get("/api/health", headers=HOST).json()["build"]["commit"], "b153d3f",
                             "the running process still reports the commit it started with")
            restarted = self._started(share)
            self.assertEqual(restarted.get("/api/health", headers=HOST).json()["build"]["commit"], "7a6b784")

    def test_health_build_is_null_when_no_release_names_one(self):
        with tempfile.TemporaryDirectory() as share, mock.patch.dict(os.environ, {"CCD_SHARE_DIR": share}):
            self.assertEqual(self._started(share).get("/api/health", headers=HOST).json()["build"], {"id": None, "commit": None})
            self._release(share, "manual-HEAD")
            self.assertEqual(self._started(share).get("/api/health", headers=HOST).json()["build"], {"id": None, "commit": None})

    def test_health_gates_are_two_integers_and_nothing_else(self):
        self.assertEqual(self.client.get("/api/health", headers=HOST).json()["gates"], {"open": 0, "last": 0})
        k = self.tickets.create("gyst", "Risky change", labels=["migration"])[0]["key"]
        with legacy_plan():     # CC-191: an unsized plan opens no gate now; this counts a gate the old rule opened
            self.daemon.pipeline.plan(k, {"summary": "s", "requirements": ["r"], "approach": "a", "affected": ["x"],
                                          "risk": "high", "tests": ["t"], "questions": []}, "agent:planner")
        raw = self.client.get("/api/health", headers=HOST)        # no token: it is open
        g = raw.json()["gates"]
        self.assertEqual(sorted(g), ["last", "open"])
        self.assertEqual(g["open"], 1)
        self.assertIsInstance(g["last"], int)
        self.assertGreater(g["last"], 0)
        self.assertNotIn(k, raw.text)
        self.assertNotIn("Risky change", raw.text)

    def test_activity_lists_events_newest_first(self):
        ev = self.get("/api/activity?limit=5").json()["events"]
        self.assertTrue(ev)
        self.assertEqual([e["seq"] for e in ev], sorted((e["seq"] for e in ev), reverse=True))
        self.assertEqual(self.get("/api/activity?limit=abc").status_code, 400)

    def test_tail_is_redacted_and_bounded(self):
        self.fake.tails["wE:p2"] = "ok\nexport GH_TOKEN=ghp_" + "A" * 36 + "\npassword: hunter2hunter2\ndone"
        r = self.get("/api/agents/wE:p2/tail?lines=999").json()
        self.assertEqual(r["lines"], 200)
        self.assertNotIn("ghp_AAAA", r["text"])
        self.assertNotIn("hunter2", r["text"])
        self.assertGreaterEqual(r["redactions"], 2)
        self.assertEqual(self.get("/api/agents/samvision/tail").json()["agentId"], "wE:p2", "canonical name works")
        self.assertEqual(self.get("/api/agents/wE:p1/tail").status_code, 404, "a shell pane is not an agent")

    def test_tails_are_never_persisted(self):
        self.fake.tails["wE:p2"] = "UNIQUE-TAIL-MARKER-7731"
        self.get("/api/agents/wE:p2/tail")
        rows = self.store.db.execute("SELECT text, data FROM events").fetchall()
        kv = self.store.db.execute("SELECT value FROM kv").fetchall()
        self.assertNotIn("UNIQUE-TAIL-MARKER-7731", json.dumps(rows) + json.dumps(kv))


class WebSocket(NoLiveData, ApiBase):
    def test_hello_then_live_event(self):
        with self.client.websocket_connect("/api/events", headers=AUTH) as ws:
            hello = ws.receive_json()
            self.assertEqual(hello["type"], "hello")
            self.fake.run(self.fake.push_status, "wE:p2", "working")
            msg = ws.receive_json()
            while msg["type"] != "event" or msg["event"]["kind"] != "agent.state_changed":
                msg = ws.receive_json()
            self.assertEqual(msg["event"]["agentId"], "wE:p2")

    def test_reconnect_replays_what_was_missed(self):
        with self.client.websocket_connect("/api/events", headers=AUTH) as ws:
            seq = ws.receive_json()["seq"]
        self.fake.run(self.fake.push_status, "wE:p4", "working")      # while disconnected
        wait_sync(lambda: any(e["kind"] == "agent.state_changed" for e in self.store.since(seq)), what="logged")
        t0 = time.monotonic()
        with self.client.websocket_connect(f"/api/events?since={seq}", headers=AUTH) as ws:
            got = []
            msg = ws.receive_json()
            while msg["type"] != "replay_done":
                got.append(msg)
                msg = ws.receive_json()
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(any(m["event"]["kind"] == "agent.state_changed" and m["event"]["agentId"] == "wE:p4"
                            for m in got))
        self.assertEqual([m["event"]["seq"] for m in got], sorted(m["event"]["seq"] for m in got))

    def test_token_in_query_works_for_browsers(self):
        with self.client.websocket_connect(f"/api/events?token={TOKEN}", headers=HOST) as ws:
            self.assertEqual(ws.receive_json()["type"], "hello")

    def test_since_out_of_range_says_events_lost(self):
        with self.client.websocket_connect("/api/events?since=99999999", headers=AUTH) as ws:
            self.assertEqual(ws.receive_json()["type"], "events_lost")
        with self.client.websocket_connect("/api/events?since=banana", headers=AUTH) as ws:
            self.assertEqual(ws.receive_json()["type"], "events_lost")

    def test_slow_client_is_told_to_resync(self):
        q = self.daemon.subscribe(maxsize=2)
        for i in range(5):
            self.daemon._event("test", "test.flood", str(i))
        self.assertTrue(q.lost)
        self.daemon.unsubscribe(q)


class Actions(NoLiveData, ApiBase):
    def test_answer_only_reaches_a_blocked_agent(self):
        r = self.post("/api/action/answer", {"agentId": "wE:p2", "text": "1"})
        self.assertEqual(r.status_code, 409)
        self.fake.set_status("wE:p2", "blocked")
        r = self.post("/api/action/answer", {"agentId": "samvision", "text": "1"})
        self.assertEqual(r.status_code, 200, r.text)
        sent = [(m, p) for m, p in self.fake.calls if m in ("pane.send_text", "pane.send_keys")]
        self.assertEqual(sent, [("pane.send_text", {"pane_id": "wE:p2", "text": "1"}),
                                ("pane.send_keys", {"pane_id": "wE:p2", "keys": ["Enter"]})])

    def test_answer_text_cannot_smuggle_keystrokes(self):
        self.fake.set_status("wE:p2", "blocked")
        for bad in ("", "a\nb", "\x1b[A", "x" * 2001, 5, None):
            r = self.post("/api/action/answer", {"agentId": "wE:p2", "text": bad})
            self.assertEqual(r.status_code, 400, repr(bad))

    def test_answer_is_audited_without_its_text(self):
        self.fake.set_status("wE:p2", "blocked")
        self.post("/api/action/answer", {"agentId": "wE:p2", "text": "my-private-answer"})
        ev = [e for e in self.store.since(0) if e["kind"] == "action.answer"]
        self.assertEqual(len(ev), 1)
        self.assertNotIn("my-private-answer", json.dumps(ev))

    def test_focus(self):
        r = self.post("/api/action/focus", {"agentId": "gauzemate"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(("agent.focus", {"target": "wE:p4"}), self.fake.calls)
        self.assertEqual(self.post("/api/action/focus", {"agentId": "wE:p1"}).status_code, 404)

    def test_ack(self):
        self.fake.run(self.fake.push_status, "wE:p4", "blocked")
        wait_sync(lambda: any(a["id"] == "blocked:wE:p4" for a in self.daemon.alerts), what="alert raised")
        r = self.post("/api/action/ack", {"alertId": "blocked:wE:p4"})
        self.assertEqual(r.status_code, 200, r.text)
        st = self.get("/api/state").json()
        self.assertTrue(next(a for a in st["alerts"] if a["id"] == "blocked:wE:p4")["ack"])
        self.assertEqual(self.post("/api/action/ack", {"alertId": "nope"}).status_code, 404)

    def test_dispatch_sends_the_skill_message_verbatim(self):
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "SV-056", "verb": "plan",
                                               "note": "look at SV-056"})
        self.assertEqual(r.status_code, 200, r.text)
        prompt = [p for m, p in self.fake.calls if m == "agent.prompt"]
        self.assertEqual(len(prompt), 1)
        self.assertEqual(prompt[0]["target"], "wE:p2")   # the resolver's pane, not a name
        text = prompt[0]["text"]
        self.assertIn("Not authorized by this message: merge, deploy, production, --apply, secrets, rule changes.",
                      text)
        self.assertTrue(text.startswith("Dispatch from Jay via command-center: plan SV-056."))
        self.assertEqual(text.count("\n"), DISPATCH_TEMPLATE.count("\n"))

    def test_dispatch_guards(self):
        cases = [
            ({"project": "gyst", "taskId": "#4", "verb": "plan"}, 409),        # no coordinator: lanes
            ({"project": "nope", "taskId": "#4", "verb": "plan"}, 404),
            ({"project": "samvision", "taskId": "SV-1", "verb": "merge"}, 400),
            ({"project": "samvision", "taskId": "SV-1", "verb": "deploy"}, 400),
            ({"project": "samvision", "taskId": "rm -rf /", "verb": "plan"}, 400),
            ({"project": "samvision", "taskId": "SV-1", "verb": "plan", "note": "a\nb"}, 400),
        ]
        for body, code in cases:
            self.assertEqual(self.post("/api/action/dispatch", body).status_code, code, body)
        self.assertEqual([m for m, _ in self.fake.calls if m == "agent.prompt"], [])

    def test_dispatch_never_interrupts_a_busy_coordinator(self):
        self.fake.set_status("wE:p2", "working")
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "#24", "verb": "plan"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("working", r.json()["error"])

    def test_dispatch_refuses_a_paused_project(self):
        r = self.post("/api/action/dispatch", {"project": "gauzemate", "taskId": "#24", "verb": "plan"})
        self.assertEqual(r.status_code, 409)                     # registry: Jay paused GauzeMate
        self.assertIn("paused", r.json()["error"])
        self.assertEqual([m for m, _ in self.fake.calls if m == "agent.prompt"], [])

    def test_dispatch_refuses_a_coordinator_the_resolver_cannot_identify(self):
        from ccd import coordid
        coordid.BINDINGS.unlink(missing_ok=True)
        del self.fake.agent("wE:p2")["name"]
        for pane in self.fake.snapshot["panes"]:
            if pane["pane_id"] == "wE:p2":
                pane["label"] = ""
        self.settle()
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "SV-1", "verb": "plan"})
        self.assertEqual(r.status_code, 409, r.text)   # found, not identified: adopt first
        self.assertIn("adopt", r.json()["error"])
        self.assertEqual([p for m, p in self.fake.calls if m == "agent.prompt"], [])

    def test_dispatch_follows_a_bound_coordinator_after_a_rename(self):
        from ccd import coordid
        self.assertEqual(coordid.load()["samvision"]["sessionId"], self.fake.agent("wE:p2")["agent_session"]["value"])
        del self.fake.agent("wE:p2")["name"]               # renamed: the binding still knows it
        self.settle()
        r = self.post("/api/action/dispatch", {"project": "samvision", "taskId": "SV-056", "verb": "plan"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([p["target"] for m, p in self.fake.calls if m == "agent.prompt"], ["wE:p2"])

    def test_herdr_down_actions_fail_closed(self):
        self.fake.stop_thread()
        wait_sync(lambda: not self.daemon.herdr_state["ok"], what="herdr down")
        self.assertEqual(self.post("/api/action/focus", {"agentId": "wE:p2"}).status_code, 503)
        self.fake = FakeHerdr().start_in_thread()  # for tearDown


class TaskRoomAsk(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from pathlib import Path

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = str(root)
        self.enterContext(mock.patch.object(coordinators, "root_of", return_value=self.root))
        self.enterContext(mock.patch.object(coordid, "BINDINGS", root / "bindings.json"))
        config = cfg()
        store = Store(root / "ccd.db")
        self.addCleanup(store.close)
        tickets = TaskStore(root / "tasks.db", task_projects(config))
        self.addCleanup(tickets.close)
        self.ticket = tickets.create("samvision", "Test task room")[0]["key"]
        self.other_ticket = tickets.create("gyst", "Test another project")[0]["key"]
        self.prompt = mock.AsyncMock()
        herdr = mock.Mock(prompt=self.prompt)
        self.daemon = Daemon(config, store, herdr, tasks=tickets, policy={})
        self.daemon.herdr_state["ok"] = True
        self.daemon.files = self.daemon.attachments = object()
        self.daemon.dev_gate = security.DeveloperGate("d" * 43)
        sid, _ = self.daemon.dev_gate.unlock("d" * 43)
        self.dev = dict(AUTH, **{"x-ccd-developer": sid})
        guarded, self.app = create_app(self.daemon, TOKEN, PORT)
        self.client = await self.enterAsyncContext(AsyncClient(transport=ASGITransport(app=guarded),
                                                              base_url=f"http://127.0.0.1:{PORT}"))
        self.lead = self.agent("wE:p2", "lead-session", "samvision")
        self.sync([self.lead])

    def agent(self, pane, session, name, status="idle"):
        return {"pane_id": pane, "session_id": session, "agent_name": name, "status": status,
                "agent": "claude", "live": True, "cwd": self.root}

    def sync(self, first, second=None):
        snapshots = iter((first, first if second is None else second))

        async def resync(_):
            self.daemon.panes = next(snapshots)

        self.daemon.resync = mock.AsyncMock(side_effect=resync)

    async def ask(self, headers=None, **body):
        return await self.client.post("/api/task-room/ask", headers=self.dev if headers is None else headers,
                                      json={"project": "samvision", "ticket": self.ticket, **body})

    async def test_moved_lead_gets_the_exact_cc107_message(self):
        self.daemon.panes = [self.lead]
        coordinators.resolution(self.daemon._project("samvision"), self.daemon.panes)
        moved = dict(self.lead, pane_id="wE:p9", agent_name="renamed")
        other = self.agent("wE:p2", "another-session", "another-claude")
        self.sync([other, moved])
        response = await self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        key = self.ticket.lower()
        message = (
            f"Start the Claude task session for {self.ticket}. Start Claude in a new herdr pane, then name that new "
            f"agent {key} (herdr agent rename <new pane> {key}); Command Center's Task Room attaches to that name. "
            "The project lead (canonical name samvision) never renames its own agent or pane: Command Center "
            f"finds it by its recorded session, then by that name. Then continue {self.ticket} in that new session "
            f"from its recorded work state (python -m ccd.pipeline_cli work {self.ticket})."
        )
        self.prompt.assert_awaited_once_with("wE:p9", message)
        # CC-107's wording guarantees, from the old UI test: a new pane and the new agent's name, never a pane named
        # after the key, and no bare "pane rename" target.
        self.assertIn(f"(herdr agent rename <new pane> {key})", message)
        self.assertIn("in a new herdr pane, then name that new agent", message)
        self.assertNotIn("pane rename", message)
        self.assertNotIn("a herdr pane named", message)

    async def test_a_failed_delivery_records_action_failed(self):
        # CC-130: a herdr failure on the ask is logged as action.failed (the audit trail shows the failed ask), not only
        # answered with a 502 that nothing records.
        self.daemon.panes = [self.lead]
        coordinators.resolution(self.daemon._project("samvision"), self.daemon.panes)
        self.prompt.side_effect = OSError("herdr socket gone; remote text SECRET-XYZ")
        response = await self.ask()
        self.assertEqual(response.status_code, 502, response.text)
        failed = self.daemon.store.recent(kind="action.failed")
        self.assertTrue(failed, "action.failed is recorded for the failed ask")
        self.assertEqual(failed[0]["data"].get("kind"), "task_room_ask")
        # CC-130 review: the exception's own text (which can carry the remote's message) never reaches the audit event.
        self.assertEqual(failed[0]["data"].get("error"), "OSError")
        self.assertNotIn("SECRET-XYZ", json.dumps(failed[0]))

    async def test_canonical_name_differs_from_the_key(self):
        # CC-107's "lead-x" guarantee: the message names the canonical lead, not the project key. Here the two differ.
        from unittest import mock
        with mock.patch.dict(coordid.CANONICAL, {"samvision": "lead-x"}):
            response = await self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        message = self.prompt.await_args.args[1]
        self.assertIn("(canonical name lead-x)", message)
        self.assertNotIn("(canonical name samvision)", message)

    async def test_base_alert_is_one_action_event_on_the_activity_feed(self):
        # CC-110 API-level: the alert the poll writes reaches /api/activity as one action event, with its PR, base,
        # target and stage, and a second write for the same PR, base and stage adds nothing.
        k = self.daemon.tasks.create("samvision", "Base alert")[0]["key"]
        ref = "JayDalool/SamVisionAI#9"
        self.daemon._base_alert(k, ref, "feature/x", "before_merge")
        self.daemon._base_alert(k, ref, "feature/x", "before_merge")
        self.daemon._base_alert(k, ref, None, "before_merge")   # an unknown base records nothing
        events = (await self.client.get("/api/activity?limit=200", headers=self.dev)).json()["events"]
        rows = [e for e in events if (e.get("data") or {}).get("kind") == "pipeline.base_changed"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["severity"], "action")
        timeline = [e for e in self.daemon.tasks.get(k)["timeline"] if e["kind"] == "pipeline.base_changed"]
        self.assertEqual(len(timeline), 1, "the ticket records it once too")
        self.assertEqual(timeline[0]["data"], {"pr": ref, "base": "feature/x", "target": "main", "stage": "before_merge"})

    async def test_none_found_or_multiple_refuses_without_prompting(self):
        unnamed = self.agent("wE:p8", "other-session", "")
        named = self.agent("wE:p8", "other-session", "samvision")
        for panes, reason in (([], "No project lead"), ([unnamed], "No project lead"),
                              ([self.lead, named], "Several possible project leads")):
            with self.subTest(reason=reason, panes=len(panes)):
                self.daemon._last_action.clear()
                self.sync(panes)
                response = await self.ask()
                self.assertEqual(response.status_code, 409, response.text)
                self.assertTrue(response.json()["error"].startswith(reason))
                self.prompt.assert_not_awaited()

    async def test_a_lead_gone_or_replaced_on_the_second_snapshot_refuses(self):
        replacement = self.agent("wE:p2", "other-session", "samvision")
        for panes in ([], [replacement], [replacement, dict(self.lead, pane_id="wE:p9")]):
            with self.subTest(panes=len(panes)):
                self.daemon._last_action.clear()
                self.sync([self.lead], panes)
                response = await self.ask()
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["error"], "The project lead moved or left its pane. Try again.")
                self.prompt.assert_not_awaited()

    async def test_working_or_blocked_lead_refuses(self):
        for status in ("working", "blocked"):
            with self.subTest(status=status):
                self.daemon._last_action.clear()
                self.sync([self.lead], [dict(self.lead, status=status)])
                response = await self.ask()
                self.assertEqual(response.status_code, 409, response.text)
                self.prompt.assert_not_awaited()

    async def test_requires_unlock_and_a_ticket_of_the_project(self):
        for headers, args, expected in (
            (AUTH, {}, 403),
            (None, {"ticket": "SV-999999"}, 404),
            (None, {"ticket": self.other_ticket}, 409),
            (None, {"paneId": "wE:p2"}, 400),
            (None, {"text": "custom prompt"}, 400),
        ):
            with self.subTest(args=args, expected=expected):
                response = await self.ask(headers, **args)
                self.assertEqual(response.status_code, expected, response.text)
                self.daemon.resync.assert_not_awaited()
                self.prompt.assert_not_awaited()

    async def test_requests_are_throttled_per_project(self):
        first = await self.ask()
        self.assertEqual(first.status_code, 200, first.text)
        second_ticket = self.daemon.tasks.create("samvision", "Another task room")[0]["key"]
        self.sync([dict(self.lead, pane_id="wE:p9")])
        second = await self.ask(ticket=second_ticket)
        self.assertEqual(second.status_code, 429, second.text)
        self.daemon.resync.assert_not_awaited()
        self.prompt.assert_awaited_once()


class NoSecrets(NoLiveData, ApiBase):
    # Credential-SHAPED values. The bare word "password" is allowed: checklist
    # lines like "create restic password" are instructions, not secrets.
    PATTERNS = [r"gh[pousr]_[A-Za-z0-9]{20,}", r"github_pat_", r"sk-[A-Za-z0-9_-]{20,}", r"ntfy\.sh/",
                r"(?i)\b(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*[^\s'\",]{6,}",
                r"(?i)bearer\s+[A-Za-z0-9._-]{10,}", r"BEGIN [A-Z ]*PRIVATE KEY", r"postgres(ql)?://[^\s:@]+:[^\s@]+@"]

    # CC-061: /api/state used to read the real repos' docs/jay/*.md and failed whenever a real task slug looked like
    # an sk- key ("sk-status-in-github-issues"). NoLiveData (CC-062) now supplies the throwaway roots; each one holds
    # only a made-up checklist.
    def setUp(self):
        self.make_temp_roots()
        for key in self.roots:
            self.write_checklist(key, "UI_TESTS.md", "- [ ] T-1 \u00b7 check the made-up screen \u00b7 https://example.test/x\n")
        super().setUp()

    def write_checklist(self, project, name, text):
        import os
        with open(os.path.join(self.roots[project], "docs", "jay", name), "w") as f:
            f.write(text)

    def test_reads_only_its_own_temp_projects(self):
        paths = {p["path"] for p in self.cfg["projects"]}
        self.assertEqual(paths, set(self.roots.values()))
        self.assertIn("made-up screen", self.get("/api/state").text)

    def test_a_planted_real_looking_key_still_fails_the_scan(self):
        key = "sk-" + "a1B2c3D4e5" * 4
        self.write_checklist("samvision", "MY_ACTIONS.md", f"- [ ] T-2 \u00b7 rotate {key} \u00b7 https://example.test/y\n")
        self.settle()
        blob = self.get("/api/state").text
        self.assertIn(key, blob, "the planted line reaches the response, so the scan below is exercised")
        self.assertTrue(any(re.search(pat, blob) for pat in self.PATTERNS))

    def test_no_read_endpoint_leaks_the_token_or_credentials(self):
        blobs = [self.client.get("/api/health", headers=HOST).text, self.get("/api/state").text,
                 self.get("/api/activity?limit=1000").text]
        for blob in blobs:
            self.assertNotIn(TOKEN, blob)
            for pat in self.PATTERNS:
                self.assertIsNone(re.search(pat, blob), pat)
            self.assertEqual(security.redact(blob)[1], 0, "the tail redactor finds nothing to redact either")

    def test_config_contents_beyond_public_fields_never_leave(self):
        self.cfg["ntfy_url"] = "https://ntfy.sh/supersecret-topic-123"
        self.settle()
        st = self.get("/api/state").text
        self.assertNotIn("supersecret-topic-123", st)
        self.assertNotIn("ntfy", st)


class NoLiveDataTripwire(unittest.TestCase):
    """CC-062: the audit hook really fires, so a clean run of the five API classes means something."""

    def tripwire(self, action):
        _WATCH["hits"].clear()
        _WATCH["on"] = True
        try:
            action()
            return list(_WATCH["hits"])
        finally:
            _WATCH["on"] = False
            _WATCH["hits"].clear()

    def attempt(self, fn, path):
        def run():
            try:
                fn(path)
            except OSError:
                pass  # the event fires before the open, so a missing path still counts
        return self.tripwire(run)

    def test_reading_a_live_repo_or_home_is_caught(self):
        self.assertTrue(self.attempt(open, os.path.join(PROJECTS[1]["path"], "docs", "jay", "UI_TESTS.md")))
        self.assertTrue(self.attempt(os.listdir, PROJECTS[0]["path"]))
        self.assertTrue(self.attempt(os.scandir, os.path.expanduser("~/command-center")))

    def test_git_against_a_live_repo_is_caught_by_argument(self):
        import subprocess
        live = PROJECTS[1]["path"]
        for argv in (["git", "-C", live, "status"], ["git", f"--git-dir={live}/.git", "log"],
                     ["git", "--work-tree", live, "diff"], ["ls", live]):
            self.assertTrue(self.attempt(lambda _p, a=argv: subprocess.run(a, capture_output=True), live), argv)

    def test_the_zaylolabs_checkout_is_caught_without_touching_it(self):
        # sys.audit raises the event only; nothing opens, lists or stats the checkout (CC-105).
        for event, args in (("open", (ZL_LIVE,)), ("os.listdir", (ZL_LIVE + "/src",)),
                            ("subprocess.Popen", ("git", ["git", "-C", ZL_LIVE, "status"], None, None))):
            self.assertTrue(self.tripwire(lambda e=event, a=args: sys.audit(e, *a)), event)

    def test_a_symlink_into_a_live_root_is_caught_even_with_dotdot_after_it(self):
        # Hermetic (CC-105 review): a stand-in live root in a temp folder, never a real checkout. link -> <live>/docs,
        # so link/../x really is <live>/x. realpath on the ORIGINAL path sees that; collapsing the ".." lexically
        # first (abspath) lands beside the stand-in, outside it, and misses. Only the audit event is raised.
        with tempfile.TemporaryDirectory(prefix="tripwire-link-") as d:
            live = os.path.join(os.path.realpath(d), "live")
            os.makedirs(os.path.join(live, "docs"))
            link = os.path.join(d, "link")
            os.symlink(os.path.join(live, "docs"), link)
            with mock.patch.object(sys.modules[__name__], "LIVE_ROOTS", (live,)):
                self.assertTrue(self.tripwire(lambda: sys.audit("open", os.path.join(link, "..", "x"))))

    def test_git_in_a_temp_root_is_not_flagged(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.tripwire(lambda: subprocess.run(["git", "-C", d, "status"], capture_output=True)), [])

    def test_a_temp_root_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.tripwire(lambda: os.listdir(d)), [])


class Tokens(unittest.TestCase):
    def test_token_file_is_private_and_stable(self):
        import os
        import stat
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "sub", "ccd.token")
        a = security.load_or_create_token(path)
        b = security.load_or_create_token(path)
        self.assertEqual(a, b)
        self.assertGreaterEqual(len(a), 32)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_redaction_patterns(self):
        text, n = security.redact("token=abcdef123456 and sk-ant-" + "x" * 30 + " and https://ntfy.sh/mytopic123")
        self.assertEqual(n, 3)
        self.assertNotIn("abcdef123456", text)

    def test_cc213_a_long_run_of_spaces_after_authorization_does_not_stall_redact(self):
        """The first CC-213 separator was quadratic here (5.4 s for 32,000 spaces); linear is a few milliseconds."""
        import re
        import time
        for text in ("Authorization" + " " * 32000 + "x", "Authorization" + " : " * 16000 + "x",
                     "Authorization" + " Basic " * 16000 + "x"):
            start = time.monotonic()
            security.redact(text)
            self.assertLess(time.monotonic() - start, 0.5, text[:30])
            # CC-237: the board check (plan reviews, sign-off notes) must stay linear on the same inputs.
            start = time.monotonic()
            security.board_hides(text)
            self.assertLess(time.monotonic() - start, 0.5, text[:30])
        for text in ("token" + " " * 32000 + "x", "token " * 6000 + "x", "token" + " : " * 16000 + "x",
                     "token " + "a" * 32000, "Authorization" + " Digest " * 8000 + "x"):
            start = time.monotonic()
            security.board_hides(text)
            self.assertLess(time.monotonic() - start, 0.5, text[:30])
        # CTO: no pattern may put an optional separator between two whitespace quantifiers (the quadratic shape).
        nested = re.compile(r"\\s[*+]\[[^\]]*\][?*]\\s[*+]")
        for pat in security._SECRET_PATTERNS + security._BOARD_PATTERNS:
            self.assertIsNone(nested.search(pat.pattern), pat.pattern)

    def test_cc213_authorization_basic_with_a_value_is_redacted_with_and_without_a_colon(self):
        """Placeholders only: base64 of the letters A to H and A to L."""
        for line in ("Authorization: Basic QUJDREVGR0g=", "Authorization Basic QUJDREVGR0hJSktM",
                     "authorization = basic QUJDREVGR0hJSktM"):
            text, n = security.redact(line)
            self.assertGreaterEqual(n, 1, line)
            self.assertNotIn("QUJDREVG", text)
        for line in ("Authorization Basic", "Authorization: Basic", "Authorization Basic header",
                     "Authorization: Basic Authentication is refused"):
            self.assertEqual(security.redact(line), (line, 0), line)


if __name__ == "__main__":
    unittest.main()


class LogScrub(unittest.TestCase):
    def test_websocket_token_in_a_query_string_never_reaches_the_log(self):
        import logging
        import os
        from ccd import __main__ as main_mod
        main_mod.setup_logging()
        logging.getLogger("uvicorn.error").info('%s - "WebSocket %s" [accepted]', "127.0.0.1:5",
                                                "/api/events?since=3&token=" + TOKEN)
        for h in logging.getLogger().handlers:
            h.flush()
        text = open(os.path.join(os.environ["CCD_STATE_DIR"], "ccd.log")).read()
        self.assertNotIn(TOKEN, text)
        self.assertIn("token=[redacted]", text)
        self.assertIn("since=3", text, "the rest of the line survives")
