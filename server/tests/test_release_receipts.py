"""CC-140: release receipts (c1-c3). Fixture database, fixture repo and fixture releases.jsonl only: nothing here
reads the live tasks.db, the live ccd or the real log."""
import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ccd import receipts
from ccd.config import task_projects
from ccd.daemon import Daemon
from ccd.store import Store
from ccd.tasks import TaskStore

from .helpers import cfg

AT = "2026-12-11T03:18:00Z"


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout.strip()


class Env(unittest.IsolatedAsyncioTestCase):
    # c4: the temp repo's root commit already holds server/ccd/receipts.py, so no accepted line predates it and the
    # backfill gate is off for c1-c3; the Gate tests turn this off and add the file at a later commit.
    ROOT_HAS_RECEIPTS = True

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="receipts-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
        if self.ROOT_HAS_RECEIPTS:
            self.add_receipts_src("root")
        self.log = self.tmp / "deploys" / "releases.jsonl"
        self.log.parent.mkdir()
        self.share = self.tmp / "share"
        (self.share / "web").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"CCD_DEPLOY_DIR": str(self.log.parent), "CCD_SHARE_DIR": str(self.share)})
        env.start()
        self.addCleanup(env.stop)
        self.tasks = TaskStore(":memory:", task_projects(cfg()))
        self.store = Store(":memory:")
        self.addCleanup(self.tasks.close)
        self.addCleanup(self.store.close)
        self.daemon = self.new_daemon()
        self.n = 0

    def add_receipts_src(self, msg):
        f = self.repo / "server" / "ccd" / "receipts.py"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("# placeholder\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD")

    def new_daemon(self):
        d = Daemon(cfg(release_repo=str(self.repo), release_receipts=True), self.store, None, tasks=self.tasks, policy={})
        d._event = mock.Mock()
        return d

    def commit(self, msg, parent=None):
        if parent:
            git(self.repo, "checkout", "-q", "--detach", parent)
        git(self.repo, "commit", "-q", "--allow-empty", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD")

    def ticket(self, sha, project="commandcenter", status=None):
        key = self.tasks.create(project, f"t{sha[:6]}")[0]["key"]
        tid = self.tasks._id_of(key)
        self.tasks._begin()
        self.tasks._audit(tid, "system:automation", "pipeline.merged", data={"pr": "x#1", "sha": sha})
        self.tasks._commit()
        if status:
            self.tasks.db.execute("UPDATE tickets SET status=? WHERE id=?", (status, tid))
        return key

    def line(self, frm, to, result="healthy", web=None, at=AT, **extra):
        self.n += 1
        d = {"at": at, "from": frm, "to": to, "web": web or f"20261211T03150{self.n}Z-{to[:7]}", "prevWeb": "p",
             "result": result, "check": "", "reason": "", "samples": 9, "notified": False, **extra}
        return json.dumps(d, separators=(",", ":")) + "\n"

    def append(self, *lines, raw=False):
        with open(self.log, "a") as f:
            f.write("".join(lines))

    async def run_pass(self):
        await asyncio.wait_for(self.daemon.release_receipts_once(), 5)

    def receipts_of(self, key):
        return self.daemon.task_work(key)["liveReleases"]

    def audit_rows(self):
        return self.tasks.db.execute("SELECT COUNT(*) FROM audit_events WHERE path='pipeline.live_release'").fetchone()[0]

    def events(self, key=None):
        q = "SELECT COUNT(*) FROM ticket_events WHERE kind='pipeline.live_release'"
        return self.tasks.db.execute(q).fetchone()[0]


class C1Forward(Env):
    async def test_ordinary_and_pinned_merges_get_the_lines_build_and_time_with_one_feed_event_each(self):
        c0 = self.commit("c0")
        m1, m2 = self.commit("m1"), self.commit("m2")
        k1, k2 = self.ticket(m1), self.ticket(m2)
        self.append(self.line(c0, m2))
        await self.run_pass()
        r = self.receipts_of(k1)
        self.assertEqual([(x["build"], x["releasedAt"], x["sha"]) for x in r],
                         [(f"20261211T031501Z-{m2[:7]}", AT, m1)])
        self.assertEqual(self.receipts_of(k2)[0]["build"], r[0]["build"])
        kinds = [c.args[2] for c in self.daemon._event.call_args_list]
        self.assertEqual(len(kinds), 2)
        self.assertEqual({c.kwargs["data"]["kind"] for c in self.daemon._event.call_args_list}, {"pipeline.live_release"})

    async def test_a_line_appended_after_startup_is_credited_by_the_next_pass_and_an_unchanged_mark_does_no_work(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k1 = self.ticket(m1)
        c2 = self.commit("c2")
        self.append(self.line(c0, c0))
        await self.run_pass()
        self.assertEqual(self.receipts_of(k1), [])
        self.append(self.line(c0, c2))
        await self.run_pass()
        self.assertEqual(len(self.receipts_of(k1)), 1)
        with mock.patch.object(receipts, "compute", side_effect=AssertionError("no work expected")):
            await self.run_pass()

    async def test_a_partial_line_gives_no_receipt_until_it_is_complete(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k1 = self.ticket(m1)
        whole = self.line(c0, m1)
        self.append(self.line(c0, c0), whole[:-1])
        await self.run_pass()
        self.assertEqual(self.receipts_of(k1), [])
        self.append("\n")
        await self.run_pass()
        self.assertEqual(len(self.receipts_of(k1)), 1)

    async def test_no_usable_from_credits_nothing_and_a_merge_in_the_baseline_is_never_credited(self):
        m0 = self.commit("m0")
        c1 = self.commit("c1")
        k0 = self.ticket(m0)
        self.append(self.line("", c1))
        await self.run_pass()
        self.assertEqual(self.events(), 0)
        self.append(self.line(c1, c1))
        await self.run_pass()
        self.assertEqual(self.receipts_of(k0), [])      # m0 is inside B0 = c1

    async def test_merge_metadata_that_arrives_after_two_healthy_lines_still_gets_the_first_build(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        c2 = self.commit("c2")
        self.append(self.line(c0, m1), self.line(m1, c2))
        await self.run_pass()
        k1 = self.ticket(m1)
        await self.run_pass()
        self.assertEqual(self.receipts_of(k1)[0]["build"], f"20261211T031501Z-{m1[:7]}")

    async def test_a_line_with_an_impossible_date_or_time_earns_no_receipt_and_the_next_valid_line_does(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k1 = self.ticket(m1)
        self.append(self.line(c0, m1, at="2026-02-30T25:61:00Z"))
        await self.run_pass()
        self.assertEqual(self.receipts_of(k1), [])
        self.append(self.line(c0, m1))
        await self.run_pass()
        self.assertEqual(len(self.receipts_of(k1)), 1)

    async def test_done_ticket_is_credited_but_other_projects_missing_sha_and_unknown_commits_are_not(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        done = self.ticket(m1, status="DONE")
        other = self.ticket(m1, project="samvision")
        nosha = self.tasks.create("commandcenter", "no sha")[0]["key"]
        self.tasks._begin()
        self.tasks._audit(self.tasks._id_of(nosha), "system:automation", "pipeline.merged", data={"sha": None})
        self.tasks._commit()
        ghost = self.ticket("a" * 40)
        self.append(self.line(c0, m1))
        await self.run_pass()
        self.assertEqual(len(self.receipts_of(done)), 1)
        for k in (other, nosha, ghost):
            self.assertEqual(self.receipts_of(k), [])


class C2Stays(Env):
    async def test_replay_restart_and_a_later_line_leave_one_event_and_one_audit_row_per_receipt(self):
        c0 = self.commit("c0")
        m1, m2 = self.commit("m1"), self.commit("m2")
        k1, k2 = self.ticket(m1), self.ticket(m2)
        self.append(self.line(c0, m2))
        await self.run_pass()
        await self.run_pass()
        first = self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE kind='pipeline.live_release' "
                                      "ORDER BY id").fetchall()
        self.daemon = self.new_daemon()       # a restart: the in-memory mark is gone
        await self.run_pass()
        self.append(self.line(m2, m2))
        await self.run_pass()
        self.assertEqual(self.events(), 2)
        self.assertEqual(self.audit_rows(), 2)
        self.assertEqual(self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE "
                                               "kind='pipeline.live_release' ORDER BY id").fetchall(), first)

    async def test_a_crash_after_the_first_ticket_then_a_rerun_keeps_the_first_receipt_unchanged(self):
        c0 = self.commit("c0")
        m1, m2 = self.commit("m1"), self.commit("m2")
        k1, k2 = self.ticket(m1), self.ticket(m2)
        self.append(self.line(c0, m2))
        real = self.daemon.pipeline.live_release
        calls = []

        def boom(*a, **kw):
            calls.append(a)
            if len(calls) == 2:
                raise RuntimeError("crash")
            return real(*a, **kw)
        with mock.patch.object(self.daemon.pipeline, "live_release", boom), self.assertRaises(RuntimeError):
            await self.run_pass()
        before = self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE kind='pipeline.live_release'").fetchall()
        self.assertEqual(len(before), 1)
        self.assertEqual(self.audit_rows(), 1)      # the first receipt's system audit was written before the crash
        await self.run_pass()
        after = self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE kind='pipeline.live_release' "
                                      "ORDER BY id").fetchall()
        self.assertEqual(after[0], before[0])
        self.assertEqual(len(after), 2)
        # CC-140 review p3: one receipt and one audit row per merge after the restart, not just the event count.
        self.assertEqual(self.audit_rows(), 2)
        for k in (k1, k2):
            self.assertEqual(len(self.receipts_of(k)), 1)

    async def test_a_crash_between_the_receipt_and_its_audit_row_keeps_the_receipt_and_leaves_one_audit_gap(self):
        # Accepted gap: the receipt commits first and the system audit row follows it. A crash between them leaves a
        # receipt with no audit row, and the restart does not add it, because a replayed receipt is a no-op that
        # reports no event. The other receipts are audited normally.
        c0 = self.commit("c0")
        m1, m2 = self.commit("m1"), self.commit("m2")
        k1, k2 = self.ticket(m1), self.ticket(m2)
        self.append(self.line(c0, m2))
        with mock.patch.object(self.daemon, "_audit_system", side_effect=RuntimeError("crash")), \
                self.assertRaises(RuntimeError):
            await self.run_pass()
        self.assertEqual(self.events(), 1)
        self.assertEqual(self.audit_rows(), 0)
        self.daemon = self.new_daemon()
        await self.run_pass()
        self.assertEqual(self.events(), 2)
        self.assertEqual(self.audit_rows(), 1)      # the gap: the first receipt has none
        for k in (k1, k2):
            self.assertEqual(len(self.receipts_of(k)), 1)

    async def test_a_reopened_ticket_has_two_receipts_newest_first_and_the_older_one_unchanged(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        await self.run_pass()
        m2 = self.commit("m2")
        self.tasks._begin()
        self.tasks._audit(self.tasks._id_of(k), "system:automation", "pipeline.merged", data={"pr": "x#2", "sha": m2})
        self.tasks._commit()
        self.append(self.line(m1, m2, at="2026-12-12T04:00:00Z"))
        await self.run_pass()
        r = self.receipts_of(k)
        self.assertEqual([x["sha"] for x in r], [m2, m1])
        self.assertEqual(r[1]["releasedAt"], AT)

    async def test_a_receipt_changes_no_state_and_survives_deploy_request_and_replan(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1, status="VERIFYING")
        keys = ("status", "gate", "confirmed", "review", "verification", "deploy", "userCheck", "stage", "flow")
        before = self.daemon.task_work(k)
        self.append(self.line(c0, m1))
        await self.run_pass()
        after = self.daemon.task_work(k)
        for f in keys:
            if f == "flow":
                for g in ("stage", "waitingOn", "holder"):
                    self.assertEqual(after["flow"].get(g), before["flow"].get(g), g)
                self.assertEqual(after["handoffs"], before["handoffs"])
            else:
                self.assertEqual(after.get(f), before.get(f), f)
        p = self.daemon.pipeline
        p.deploy_request(k, "live", "x", "y", "agent:implementer")
        self.assertEqual(len(self.receipts_of(k)), 1)
        p.replan(k, "again", "agent:coordinator")
        self.assertEqual(len(self.receipts_of(k)), 1)
        self.assertIsNone(self.daemon.task_work(k)["deploy"])      # replan reset deploy; the receipt stayed

    async def test_a_receipt_survives_confirm_deploy(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1, status="VERIFYING")
        self.append(self.line(c0, m1))
        await self.run_pass()
        p = self.daemon.pipeline
        p.deploy_request(k, "live", "x", "y", "agent:implementer")
        self.assertEqual(self.daemon.task_work(k)["gate"], "deploy")
        p.confirm(k, "deploy", "jay")
        self.assertIsNotNone(self.daemon.task_work(k)["deploy"]["approvedAt"])
        self.assertEqual([r["sha"] for r in self.receipts_of(k)], [m1])

    def _in_review(self, k):
        p = self.daemon.pipeline
        self.tasks.update(k, {"description": "A synthetic ticket: show the thing, and why."}, "agent:coordinator")
        p.intake(k, "standard", ["It shows", "It saves"], "agent:coordinator", priority="MEDIUM")
        p.role(k, "planner", "agent:planner", session="inv-1")
        p.plan(k, {"summary": "s", "approach": "a", "reproduced": "yes", "findings": ["f"]}, "agent:planner", session="inv-1")
        p.plan_review(k, "APPROVE", "agent:tech-reviewer", "ok", blast="one view", tests=["unit"], session="tr-1")
        if self.tasks.get(k)["status"] != "READY_TO_IMPLEMENT":     # an owner-plan project waits for Jay
            p.confirm(k, "plan", "jay")
        p.start(k, f"{k}-x", "/tmp/wt/" + k, "agent:coordinator")
        self.tasks.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        return p

    async def test_a_receipt_survives_a_failed_user_check_and_rework(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        await self.run_pass()
        p = self._in_review(k)
        head = "abcdef1234567890abcdef1234567890abcdef12"
        pr = {"ref": "x/y#1", "head": head, "ciGreen": True, "draft": False,
              "files": [{"path": "server/tests/test_x.py", "changeType": "MODIFIED"}], "filesComplete": True}
        p.user_check(k, "fail", head, "agent:user-reviewer", "overlaps", ["c1=fail"], pr=pr, open_prs=[pr], session="ur-1")
        self.assertEqual(self.tasks.get(k)["status"], "IN_PROGRESS")
        self.assertEqual([r["sha"] for r in self.receipts_of(k)], [m1])
        self.tasks.update(k, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #1 is open")
        p.rework(k, "defect found", "agent:coordinator")
        w = self.daemon.task_work(k)
        self.assertEqual([r["sha"] for r in w["liveReleases"]], [m1])
        self.assertIsNone(w["deploy"])                              # rework resets deploy; the receipt stayed
        self.assertNotIn("deploy", w["confirmed"])

    async def test_release_receipts_is_a_config_switch_that_defaults_to_on(self):
        from ccd import config
        self.assertIs(config.DEFAULTS["release_receipts"], True)
        off = Daemon(cfg(release_repo=str(self.repo), release_receipts=False), self.store, None, tasks=self.tasks, policy={})
        self.assertFalse(off.cfg.get("release_receipts", True))

    async def test_an_unreadable_first_from_stops_everything_instead_of_moving_to_a_later_baseline(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line("a" * 40, c0, result="failed"), self.line(c0, m1))   # line 1 names a commit this clone lacks
        res = receipts.compute(self.log, self.repo, [(k, m1)])
        self.assertEqual((res.credits, res.retry), ([], True))
        self.assertIn("line 1", res.diag)

    async def test_a_log_that_stats_but_cannot_be_read_retries_and_the_mark_does_not_advance(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.log.mkdir()                    # stat works, open() raises IsADirectoryError
        await self.run_pass()
        self.assertIsNone(self.daemon._receipt_mark)
        self.assertEqual(self.receipts_of(k), [])
        self.log.rmdir()
        self.append(self.line(c0, m1))
        await self.run_pass()
        self.assertEqual(len(self.receipts_of(k)), 1)

    async def test_the_dry_run_exits_non_zero_for_a_missing_baseline_or_an_unreadable_log_and_never_overwrites(self):
        import sqlite3
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        self.ticket(m1)
        db = self.tmp / "t.db"
        disk = sqlite3.connect(db)
        self.tasks.db.backup(disk)
        disk.close()

        def dry(out):
            return receipts.main(["--db", str(db), "--log", str(self.log), "--repo", str(self.repo), "--out", str(out)])
        self.assertEqual(dry(self.tmp / "o1.json"), 1)              # no log at all: no baseline
        self.log.mkdir()
        self.assertEqual(dry(self.tmp / "o2.json"), 1)              # unreadable log
        self.log.rmdir()
        self.append(self.line(c0, m1))
        out = self.tmp / "o3.json"
        self.assertEqual(dry(out), 0)
        first = out.read_bytes()
        self.assertEqual(dry(out), 2)                               # --out exists: refused, left as it was
        self.assertEqual(out.read_bytes(), first)

    async def test_web_dir_follows_ccd_web_dir_and_a_failed_refresh_makes_live_state_unknown(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        web = self.tmp / "otherweb"
        (web / "releases" / f"20261211T031500Z-{m1[:7]}").mkdir(parents=True)
        (web / "current").symlink_to(web / "releases" / f"20261211T031500Z-{m1[:7]}")
        self.append(self.line(c0, m1))
        with mock.patch.dict(os.environ, {"CCD_WEB_DIR": str(web)}):
            await self.run_pass()
            self.assertIs(self.receipts_of(k)[0]["liveNow"], True)
            self.append(self.line(m1, m1))                         # the log changed, so the pass runs again
            with mock.patch.object(receipts, "compute", side_effect=RuntimeError("git down")):
                with self.assertLogs("ccd", "WARNING"):
                    await self.daemon.git_receipts_safe()
        w = self.daemon.task_work(k)
        self.assertIsNone(w["liveBuild"])
        self.assertIsNone(w["liveReleases"][0]["liveNow"])

    async def test_the_pass_yields_to_the_loop_between_receipts(self):
        c0 = self.commit("c0")
        m1, m2, m3 = self.commit("m1"), self.commit("m2"), self.commit("m3")
        for m in (m1, m2, m3):
            self.ticket(m)
        self.append(self.line(c0, m3))
        from ccd import daemon as daemon_mod
        calls = []
        real = asyncio.sleep

        async def spy(d, *a, **kw):
            calls.append(d)
            return await real(d, *a, **kw)
        with mock.patch.object(daemon_mod.asyncio, "sleep", spy):
            await self.run_pass()
        self.assertGreaterEqual(calls.count(0), 3)

    async def test_ordinary_and_pinned_merges_recorded_by_the_real_merge_paths_get_receipts(self):
        c0 = self.commit("c0")
        m1, m2 = self.commit("m1"), self.commit("m2")
        p = self.daemon.pipeline
        ka = self.tasks.create("commandcenter", "ordinary")[0]["key"]
        self.tasks.update(ka, {"status": "VERIFYING"}, "system:automation", trigger="PR merged")
        p.merged(ka, "x/y#1", m1, head="1" * 40)
        kb = self.tasks.create("commandcenter", "pinned", description="A synthetic ticket: what and why.")[0]["key"]
        p.intake(kb, "small", ["It works"], "agent:coordinator", priority="MEDIUM")
        p.start(kb, f"{kb}-x", "/tmp/wt/" + kb, "agent:coordinator")
        self.tasks.update(kb, {"status": "IN_REVIEW"}, "system:automation", trigger="PR #2 is open")
        head = "2" * 40
        pin = "x/y#2"
        pr = {"ref": pin, "head": head, "ciGreen": True, "draft": False,
              "files": [{"path": "server/tests/test_x.py", "changeType": "MODIFIED"}], "filesComplete": True}
        p.review(kb, "APPROVE", head, "agent:reviewer", session="cr-1", pr=pr)
        with mock.patch.object(p, "_pin_of", return_value=pin), mock.patch.object(p, "pins", return_value={pin: kb}):
            p.pin_merged(kb, pin, head, m2)
        self.assertEqual(self.tasks.get(kb)["status"], "VERIFYING")
        self.append(self.line(c0, m2))
        await self.run_pass()
        self.assertEqual([r["sha"] for r in self.receipts_of(ka)], [m1])
        self.assertEqual([r["sha"] for r in self.receipts_of(kb)], [m2])

    async def test_a_divergent_release_credits_its_own_candidate_ticket_nothing(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        side = self.commit("side", parent=c0)           # not a descendant of m1
        ks = self.ticket(side)
        self.append(self.line(c0, m1), self.line(m1, side))
        await self.run_pass()
        self.assertEqual(self.receipts_of(ks), [])

    async def test_a_receipt_writes_no_decision_or_ledger_row(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        self.ticket(m1)
        d = self.tasks.db
        tables = ("decisions", "approvals", "autonomy_shadow")
        counts = {}
        for t in tables:
            try:
                counts[t] = d.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except Exception:
                counts[t] = None
        self.append(self.line(c0, m1))
        await self.run_pass()
        for t in tables:
            if counts[t] is not None:
                self.assertEqual(d.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], counts[t], t)


class C3Rollbacks(Env):
    async def test_failed_dirty_bad_and_backward_lines_give_no_receipts_and_keep_earlier_ones(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        m2 = self.commit("m2")
        side = self.commit("side", parent=c0)
        ks = [self.ticket(s) for s in (m1, m2)]
        self.append(self.line(c0, m1))
        await self.run_pass()
        first = self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE kind='pipeline.live_release'").fetchall()
        bad = [
            self.line(m1, m2, result="failed"),
            self.line(m1, m2, result="healthy", web=f"20261211T031509Z-{m2[:7]}-dirty"),
            self.line(m1, m2, web="nonsense"),
            self.line(m1, m2, at="Dec 11"),
            '{"at": "2026-12-11T03:18:00Z", "from"\n',
            "not json\n",
            self.line(m2, m1),                      # backward
            self.line(m1, side),                    # divergent
            self.line("", m2),                      # no from
            self.line(m1, "--upload-pack=x" + "0" * 25),     # not 40-hex: refused before any git call
        ]
        with mock.patch.object(receipts.subprocess, "run", wraps=receipts.subprocess.run) as run:
            self.append(*bad)
            await self.run_pass()
            for c in run.call_args_list:
                self.assertNotIn("--upload-pack", " ".join(c.args[0]))
        self.assertEqual(self.receipts_of(ks[1]), [])
        self.assertEqual(self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE "
                                               "kind='pipeline.live_release'").fetchall(), first)

    async def test_failed_restart_with_green_samples_is_not_credited(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1, result="failed", check="daemon", samples=9))
        await self.run_pass()
        self.assertEqual(self.receipts_of(k), [])

    async def test_rollback_run_credits_nothing_and_the_next_healthy_build_credits_both_merges(self):
        a = self.commit("a")
        b = self.commit("b")
        kb = self.ticket(b)
        c = self.commit("c")
        kc = self.ticket(c)
        self.append(self.line(a, a))
        await self.run_pass()
        self.append(self.line(b, c, result="failed"), self.line(c, b))   # failed C, then rollback C->B
        await self.run_pass()
        self.assertEqual((self.receipts_of(kb), self.receipts_of(kc)), ([], []))
        d = self.commit("d", parent=c)
        self.append(self.line(b, d))
        await self.run_pass()
        want = f"20261211T031504Z-{d[:7]}"
        self.assertEqual([self.receipts_of(kb)[0]["build"], self.receipts_of(kc)[0]["build"]], [want, want])

    async def test_a_healthy_retry_of_a_failed_install_is_credited(self):
        a = self.commit("a")
        c = self.commit("c")
        kc = self.ticket(c)
        self.append(self.line(a, c, result="failed"), self.line(c, c))
        await self.run_pass()
        self.assertEqual(len(self.receipts_of(kc)), 1)

    async def test_a_forward_revert_keeps_the_earlier_receipt_and_gets_its_own(self):
        a = self.commit("a")
        m1 = self.commit("m1")
        k1 = self.ticket(m1)
        self.append(self.line(a, m1))
        await self.run_pass()
        rev = self.commit("revert m1")
        k2 = self.ticket(rev)
        self.append(self.line(m1, rev))
        await self.run_pass()
        self.assertEqual(len(self.receipts_of(k1)), 1)
        self.assertEqual(self.receipts_of(k2)[0]["sha"], rev)

    async def test_a_merge_is_credited_to_an_earlier_counted_build_even_after_a_manual_rollback(self):
        p = self.commit("p")
        m = self.commit("m")
        a = self.commit("a")
        self.append(self.line(p, a))                     # A has M
        d = self.commit("d", parent=p)                   # P -> D without M
        self.append(self.line(p, d))
        await self.run_pass()
        k = self.ticket(m)
        await self.run_pass()
        self.assertEqual(self.receipts_of(k)[0]["build"], f"20261211T031501Z-{a[:7]}")

    async def test_attribute_or_git_failing_leaves_the_loop_running_writes_nothing_and_keeps_the_mark(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        with mock.patch.object(receipts, "compute", side_effect=RuntimeError("git down")):
            with self.assertLogs("ccd", "WARNING"):
                await self.daemon.git_receipts_safe()
        self.assertEqual(self.events(), 0)
        await self.run_pass()               # the mark did not advance: this pass still works
        self.assertEqual(len(self.receipts_of(k)), 1)

    async def test_an_unreadable_healthy_line_stops_crediting_until_it_is_readable_then_the_first_line_wins(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        c3 = self.commit("c3")
        k = self.ticket(m1)
        l2_to = "a" * 40                       # a healthy line whose commit this clone does not have yet
        self.append(self.line(c0, c0), self.line(c0, l2_to), self.line(c0, c3))
        with self.assertLogs("ccd", "WARNING") as lg:
            await self.run_pass()
            await self.run_pass()              # retried, but the same note is not logged again
        self.assertEqual(self.receipts_of(k), [])
        self.assertEqual(len([m for m in lg.output if "line 2" in m]), 1)
        # the commit arrives: rewrite line 2 to name a real commit that contains m1
        self.log.write_text(self.line(c0, c0) + self.line(c0, c3) + self.line(c0, c3))
        await self.run_pass()
        self.assertEqual(self.receipts_of(k)[0]["build"], f"20261211T031505Z-{c3[:7]}")

    async def test_merge_base_exit_128_gives_no_credit_and_asks_again(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        real = receipts.subprocess.run

        def broken(cmd, *a, **kw):
            if "merge-base" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal")
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", broken):
            res = receipts.compute(self.log, self.repo, [(k, m1)])
        self.assertEqual((res.credits, res.retry), ([], True))
        self.assertIn("line 1", res.diag)

    async def test_a_git_timeout_is_not_a_missing_commit_and_the_dry_run_exits_non_zero_on_retry(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        real = receipts.subprocess.run

        def slow(cmd, *a, **kw):
            if "cat-file" in cmd and f"{m1}^{{commit}}" in cmd:
                raise subprocess.TimeoutExpired(cmd, 1)
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", slow):
            self.assertIsNone(receipts.Git(self.repo).has(m1))
            res = receipts.compute(self.log, self.repo, [(k, m1)])
        self.assertEqual((res.credits, res.retry), ([], True))
        import sqlite3
        db = self.tmp / "t.db"
        disk = sqlite3.connect(db)
        self.tasks.db.backup(disk)
        disk.close()
        with mock.patch.object(receipts.subprocess, "run", slow):
            self.assertEqual(receipts.main(["--db", str(db), "--log", str(self.log), "--repo", str(self.repo),
                                            "--out", str(self.tmp / "o.json")]), 1)


class LiveNow(Env):
    def serve(self, name):
        rel = self.share / "web" / "releases"
        rel.mkdir(parents=True, exist_ok=True)
        (rel / name).mkdir(exist_ok=True)
        cur = self.share / "web" / "current"
        if cur.is_symlink():
            cur.unlink()
        cur.symlink_to(rel / name)

    async def test_liveNow_is_true_in_the_pass_that_wrote_it_and_false_after_a_runbook_rollback(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        self.serve(f"20261211T031500Z-{m1[:7]}")
        await self.run_pass()
        r = self.receipts_of(k)
        self.assertIs(r[0]["liveNow"], True)
        self.assertEqual(self.daemon.task_work(k)["liveBuild"], f"20261211T031500Z-{m1[:7]}")
        self.serve(f"20261211T040000Z-{c0[:7]}")         # runbook rollback: no log line
        before = self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE kind='pipeline.live_release'").fetchall()
        await self.run_pass()
        w = self.daemon.task_work(k)
        self.assertIs(w["liveReleases"][0]["liveNow"], False)
        self.assertEqual(w["liveBuild"], f"20261211T040000Z-{c0[:7]}")
        self.assertEqual(self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE "
                                               "kind='pipeline.live_release'").fetchall(), before)

    async def test_a_link_that_names_no_commit_gives_liveNow_none(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        self.serve("manual-build")
        await self.run_pass()
        self.assertIsNone(self.receipts_of(k)[0]["liveNow"])


class DryRun(Env):
    async def test_dry_run_lists_what_the_pass_writes_and_changes_neither_db_nor_log(self):
        c0 = self.commit("c0")
        m1 = self.commit("m1")
        k = self.ticket(m1)
        self.append(self.line(c0, m1))
        db = self.tmp / "t.db"
        import sqlite3
        disk = sqlite3.connect(db)
        self.tasks.db.backup(disk)
        disk.close()
        digest = (db.read_bytes(), self.log.read_bytes())
        out = self.tmp / "out.json"
        self.assertEqual(receipts.main(["--db", str(db), "--log", str(self.log), "--repo", str(self.repo),
                                        "--out", str(out)]), 0)
        self.assertEqual((db.read_bytes(), self.log.read_bytes()), digest)
        got = json.loads(out.read_text())["credits"]
        await self.run_pass()
        r = self.receipts_of(k)[0]
        self.assertEqual([(c["key"], c["sha"], c["build"], c["at"]) for c in got],
                         [(k, r["sha"], r["build"], r["releasedAt"])])


class DevCcd(unittest.TestCase):
    def test_the_dev_ccd_config_has_release_receipts_off(self):
        """CC-140: the preview daemon must never open the real releases.jsonl or write receipts into its fixture DB."""
        import ast
        src = (Path(__file__).resolve().parents[2] / "scripts" / "dev-ccd.py").read_text()
        kws = {}
        for n in ast.walk(ast.parse(src)):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "update"
                    and isinstance(n.func.value, ast.Name) and n.func.value.id == "cfg"):
                kws.update({k.arg: k.value.value for k in n.keywords if isinstance(k.value, ast.Constant)})
        self.assertIs(kws.get("release_receipts"), False)
        self.assertIs(kws.get("worktree_cleanup"), False)


class Gate(Env):
    """c4: the one-time backfill. c0 < m1 < m2 are lines 1..2 (N=2); m3 and d (the build that adds receipts.py, the
    deploy sha) are what line 3 will credit."""
    ROOT_HAS_RECEIPTS = False

    def setUp(self):
        super().setUp()
        self.c0 = self.commit("c0")
        self.m1 = self.commit("m1")
        self.m2 = self.commit("m2")
        self.k1, self.k2 = self.ticket(self.m1), self.ticket(self.m2)
        self.L1, self.L2 = self.line(self.c0, self.m1), self.line(self.m1, self.m2)
        self.append(self.L1, self.L2)
        self.m3 = self.commit("m3")
        self.k3 = self.ticket(self.m3)
        self.d = self.add_receipts_src("d adds receipts.py")
        self.k4 = self.ticket(self.d)
        self.L3 = self.line(self.m2, self.d)
        self.exp_path = self.log.parent / "receipts-expected.json"
        self.rows = [{"key": self.k1, "sha": self.m1, "line": 1, "web": json.loads(self.L1)["web"], "at": AT},
                     {"key": self.k2, "sha": self.m2, "line": 2, "web": json.loads(self.L2)["web"], "at": AT}]
        self.pred = [{"key": self.k3, "sha": self.m3}, {"key": self.k4, "sha": self.d}]

    def expected(self, **over):
        d = {"version": 1, "project": "commandcenter", "deploySha": self.d, "lines": 2,
             "diagnostics": {"rejectedLines": 0, "unreadableShas": 0}, "receipts": self.rows, "predicted": self.pred}
        d.update(over)
        self.exp_path.write_text(json.dumps(d))

    def snapshot(self):
        q = self.tasks.db.execute
        return (q("SELECT * FROM ticket_events ORDER BY id").fetchall(), q("SELECT * FROM audit_events ORDER BY id").fetchall(),
                q("SELECT key, updated_at FROM tickets ORDER BY id").fetchall())

    def dry(self, *extra, db=None):
        import sqlite3
        n = len(list(self.tmp.glob("dry*.json")))
        path = db or self.tmp / "dry.db"
        if db is None:
            disk = sqlite3.connect(path)
            self.tasks.db.backup(disk)
            disk.close()
        return receipts.main(["--dry-run", "--expect", "--db", str(path), "--log", str(self.log), "--repo", str(self.repo),
                              "--out", str(self.tmp / f"dry{n}.json"), *extra])


class Expect(Gate):
    def test_expect_exact_match_exits_0(self):
        self.expected()
        self.assertEqual(self.dry(), 0)

    def test_expect_extra_receipt_exits_3(self):
        self.expected(receipts=self.rows[:1])       # the computed set has a row the file does not list
        self.assertEqual(self.dry(), 3)

    def test_expect_missing_receipt_exits_3(self):
        self.expected(receipts=self.rows + [{"key": "CC-998", "sha": "b" * 40, "line": 1, "web": "w", "at": AT}])
        self.assertEqual(self.dry(), 3)

    def test_expect_different_web_or_at_exits_3(self):
        self.expected(receipts=[dict(self.rows[0], web="20200101T000000Z-" + self.m1[:7]), self.rows[1]])
        self.assertEqual(self.dry(), 3)
        self.expected(receipts=[dict(self.rows[0], at="2020-01-01T00:00:00Z"), self.rows[1]])
        self.assertEqual(self.dry(), 3)

    def test_expect_unlisted_diagnostic_exits_3(self):
        self.ticket("a" * 40)                       # a merge whose commit git cannot read: unreadableShas 1, file says 0
        self.expected()
        self.assertEqual(self.dry(), 3)

    def test_expect_receipt_line_beyond_n_exits_3(self):
        self.expected(receipts=self.rows + [{"key": self.k3, "sha": self.m3, "line": 3, "web": "w", "at": AT}],
                      predicted=self.pred[1:])
        self.assertEqual(self.dry(), 3)

    def test_expect_unreadable_or_malformed_file_exits_2(self):
        self.assertEqual(self.dry(), 2)             # no file
        self.exp_path.write_text("{not json")
        self.assertEqual(self.dry(), 2)
        self.expected(extra=1)
        self.assertEqual(self.dry(), 2)             # an extra key is malformed
        self.expected(deploySha="xyz")
        self.assertEqual(self.dry(), 2)
        self.expected(receipts=[dict(self.rows[0], sha="nothex")])
        self.assertEqual(self.dry(), 2)

    def test_expect_duplicate_rows_exits_2(self):
        self.expected(receipts=self.rows + [self.rows[0]])
        self.assertEqual(self.dry(), 2)
        self.expected(predicted=self.pred + [self.pred[0]])
        self.assertEqual(self.dry(), 2)

    def test_expect_predicted_overlapping_receipt_exits_2(self):
        self.expected(predicted=self.pred + [{"key": self.k1, "sha": self.m1}])
        self.assertEqual(self.dry(), 2)

    def test_expect_predicted_sha_not_in_target_exits_2(self):
        self.commit("side", parent=self.c0)
        side = git(self.repo, "rev-parse", "HEAD")      # not an ancestor of the deploy sha
        git(self.repo, "checkout", "-q", "--detach", self.d)
        self.expected(predicted=[{"key": "CC-997", "sha": side}])
        self.assertEqual(self.dry(), 2)
        self.expected(predicted=[{"key": "CC-997", "sha": self.m1}])    # already inside line N's build
        self.assertEqual(self.dry(), 2)

    def test_expect_predicted_rows_not_compared_pre_deploy(self):
        self.expected(predicted=[{"key": self.k3, "sha": self.m3}])     # line 3 does not exist yet: nothing to compare
        self.assertEqual(self.dry(), 0)

    def test_dry_run_unreadable_db_log_or_repo_exits_2(self):
        self.expected()
        self.assertEqual(self.dry(db=self.tmp / "nope.db"), 2)
        junk = self.tmp / "junk.db"
        junk.write_bytes(b"not a database" * 100)
        self.assertEqual(self.dry(db=junk), 2)
        self.log.rename(self.tmp / "log.moved")
        self.log.mkdir()
        self.assertEqual(self.dry(), 2)
        self.log.rmdir()
        (self.tmp / "log.moved").rename(self.log)
        self.repo.rename(self.tmp / "repo.moved")
        self.assertEqual(self.dry(), 2)

    def test_post_deploy_expect_line_n1_equals_predicted(self):
        self.append(self.L3)
        self.expected()
        self.assertEqual(self.dry(), 0)
        self.expected(predicted=self.pred[:1])      # the build credits a merge nobody predicted
        self.assertEqual(self.dry(), 3)

    def test_expect_version_must_be_the_integer_1(self):
        for v in (True, 1.0, "1"):
            self.expected(version=v)
            self.assertEqual(self.dry(), 2, v)
        self.expected()
        self.assertEqual(self.dry(), 0)

    def test_expect_missing_log_exits_2_not_3(self):
        self.expected()
        self.log.unlink()
        self.assertEqual(self.dry(), 2)

    def test_expect_exits_2_when_the_boundary_cannot_be_judged_like_the_gate_holds(self):
        self.append(self.L3)
        self.expected()
        real = receipts.subprocess.run

        def broken(cmd, *a, **kw):
            if "cat-file" in cmd and any(str(c).endswith(":server/ccd/receipts.py") for c in cmd):
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: bad object")
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", broken):
            self.assertEqual(self.dry(), 2)

    def test_expect_exits_3_when_line_n1_is_not_the_first_build_with_receipts(self):
        """The gate refuses (class `lines`) when M != N+1, so --expect must not say 0."""
        m4 = self.commit("m4", parent=self.d)
        k5 = self.ticket(m4)
        self.log.write_text(self.L1 + self.line(self.m1, self.d) + self.line(self.d, m4))
        l2 = json.loads(self.log.read_text().splitlines()[1])
        rows = [self.rows[0]] + [{"key": k, "sha": s_, "line": 2, "web": l2["web"], "at": AT}
                                 for k, s_ in ((self.k2, self.m2), (self.k3, self.m3), (self.k4, self.d))]
        self.expected(receipts=rows, deploySha=m4, predicted=[{"key": k5, "sha": m4}])
        self.assertEqual(self.dry(), 3)

    def test_expect_exits_3_when_m_is_not_after_n_even_before_line_n1_exists(self):
        """M == N with matching rows: the next accepted build cannot be M = N+1, so the gate will refuse the backfill
        later; --expect must say so now instead of discarding n1-absent and exiting 0."""
        m4 = self.commit("m4", parent=self.d)
        k5 = self.ticket(m4)
        self.log.write_text(self.L1 + self.line(self.m1, self.d))
        l2 = json.loads(self.log.read_text().splitlines()[1])
        rows = [self.rows[0]] + [{"key": k, "sha": s_, "line": 2, "web": l2["web"], "at": AT}
                                 for k, s_ in ((self.k2, self.m2), (self.k3, self.m3), (self.k4, self.d))]
        self.expected(receipts=rows, deploySha=m4, predicted=[{"key": k5, "sha": m4}])
        self.assertEqual(self.dry(), 3)

    def test_expect_deeply_nested_file_exits_2(self):
        self.exp_path.write_text("[" * 200000)
        self.assertEqual(self.dry(), 2)

    def test_dry_run_output_never_lists_credits_while_expect_refuses(self):
        """One verdict per dry run: a second git question that fails must not make the file say two things."""
        self.append(self.L3)
        self.expected()
        real, seen = receipts.subprocess.run, set()

        def flaky(cmd, *a, **kw):
            if "merge-base" in cmd and self.m3 in cmd:
                if tuple(cmd) in seen:
                    return subprocess.CompletedProcess(cmd, 128, "", "fatal")
                seen.add(tuple(cmd))
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", flaky):
            code = self.dry()
        body = json.loads((self.tmp / "dry0.json").read_text())
        self.assertEqual((code == 0, bool(body["credits"])), (body["expect"]["exit"] == 0, body["expect"]["exit"] == 0))

    async def test_post_deploy_expect_after_pass_wrote_exits_0(self):
        self.append(self.L3)
        self.expected()
        await self.run_pass()
        self.assertEqual(self.events(), 4)
        self.assertEqual(self.dry(), 0)

    async def test_dry_run_readonly_with_open_wal_writer(self):
        import sqlite3
        db = self.tmp / "wal.db"
        w = sqlite3.connect(db)
        self.tasks.db.backup(w)
        w.execute("PRAGMA journal_mode=WAL")
        w.execute("CREATE TABLE IF NOT EXISTS x(a)")
        w.execute("INSERT INTO x VALUES (1)")
        w.commit()
        self.addCleanup(w.close)
        self.expected()
        # the -shm index is shared memory that any reader updates; the database and its WAL must not change
        # the -shm index is shared memory that any reader updates; the database and its WAL must not change
        before = [p.read_bytes() for p in sorted(self.tmp.glob("wal.db*")) if not p.name.endswith("-shm")]
        self.assertEqual(self.dry(db=db), 0)
        self.assertEqual([p.read_bytes() for p in sorted(self.tmp.glob("wal.db*")) if not p.name.endswith("-shm")], before)


class PassGate(Gate):
    def logged(self):
        return self.assertLogs("ccd", "WARNING")

    async def test_pass_without_expected_file_writes_nothing(self):
        self.append(self.L3)
        before = self.snapshot()
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("expected-missing", "".join(lg.output))

    async def test_pass_with_mismatched_expected_file_writes_nothing(self):
        self.append(self.L3)
        self.expected(receipts=self.rows[:1])
        before = self.snapshot()
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("mismatch", "".join(lg.output))

    async def test_pass_writes_exactly_expected_and_predicted(self):
        self.append(self.L3)
        self.expected()
        await self.run_pass()
        got = {(k, r["sha"], r["build"]) for k in (self.k1, self.k2, self.k3, self.k4) for r in self.receipts_of(k)}
        self.assertEqual(self.events(), 4)
        self.assertEqual({(k, s) for k, s, _b in got}, {(self.k1, self.m1), (self.k2, self.m2), (self.k3, self.m3), (self.k4, self.d)})

    async def test_pass_refuses_line_n1_row_outside_predicted(self):
        self.append(self.L3)
        self.expected(predicted=self.pred[:1])      # d's ticket is not predicted
        before = self.snapshot()
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.snapshot(), before)
        self.assertIn("n1-outside-predicted", "".join(lg.output))

    async def test_pass_after_line_n1_writes_normally(self):
        self.append(self.L3)
        self.expected()
        await self.run_pass()
        self.exp_path.unlink()                      # later lines never need the file
        m5 = self.commit("m5")
        k5 = self.ticket(m5)
        self.append(self.line(self.d, m5))
        await self.run_pass()
        self.assertEqual([r["sha"] for r in self.receipts_of(k5)], [m5])

    async def test_pass_no_log_no_expected_file_writes_nothing_and_holds_nothing(self):
        self.log.unlink()
        before = self.snapshot()
        with self.assertLogs("ccd", "WARNING") as lg:
            await self.run_pass()
        self.assertEqual([m for m in lg.output if "held" in m], [])     # the missing baseline is noted, nothing is held
        self.assertEqual(self.snapshot(), before)

    async def test_pass_held_backfill_still_writes_later_lines(self):
        self.append(self.L3)
        m5 = self.commit("m5")
        k5 = self.ticket(m5)
        self.append(self.line(self.d, m5))
        with self.logged():
            await self.run_pass()
        self.assertEqual(self.events(), 1)
        self.assertEqual([r["sha"] for r in self.receipts_of(k5)], [m5])

    async def test_pass_n1_absent_holds_then_writes_when_line_appended(self):
        self.expected()
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.events(), 0)
        self.assertIn("n1-absent", "".join(lg.output))
        self.append(self.L3)
        await self.run_pass()
        self.assertEqual(self.events(), 4)

    async def test_pass_n1_to_not_deploy_sha_writes_nothing(self):
        self.append(self.L3)
        self.expected(deploySha=self.m3, predicted=[{"key": self.k3, "sha": self.m3}])
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.events(), 0)
        self.assertIn("deploy-sha", "".join(lg.output))

    async def test_pass_n1_failed_holds_backfill(self):
        self.append(self.line(self.m2, self.d, result="failed"))
        self.expected()
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.events(), 0)
        self.assertIn("n1-not-accepted", "".join(lg.output))

    async def test_pass_diagnostics_count_difference_writes_nothing(self):
        self.append(self.L3)
        self.expected(diagnostics={"rejectedLines": 1, "unreadableShas": 0})
        with self.logged():
            await self.run_pass()
        self.assertEqual(self.events(), 0)

    async def test_pass_late_backfill_row_after_write_refused_later_lines_written(self):
        self.append(self.L3)
        self.expected()
        await self.run_pass()
        late = self.ticket(self.m1)                 # metadata that arrives after the backfill, inside line 1
        m5 = self.commit("m5")
        k5 = self.ticket(m5)
        self.append(self.line(self.d, m5))
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.receipts_of(late), [])
        self.assertEqual(len(self.receipts_of(k5)), 1)
        self.assertIn("mismatch", "".join(lg.output))

    async def test_pass_expected_file_change_reruns_pass(self):
        self.append(self.L3)
        self.expected(receipts=self.rows[:1])
        with self.logged():
            await self.run_pass()
        self.assertEqual(self.events(), 0)
        self.expected()
        await self.run_pass()                       # same ccd, same log: the file's stat changed the mark
        self.assertEqual(self.events(), 4)

    async def test_pass_hold_log_has_classes_and_counts_only(self):
        self.append(self.L3)
        self.expected(receipts=self.rows[:1])
        with self.logged() as lg:
            await self.run_pass()
        text = "".join(lg.output)
        held = json.loads(text.split(":", 2)[2])
        self.assertEqual(held["classes"], {"mismatch": {"extra": 1, "missing": 0, "different": 0, "diagnostics": 0}})
        for secret in (self.k1, self.k2, self.m1[:7], "t" + self.m1[:6]):
            self.assertNotIn(secret, text)

    async def test_pass_crash_midway_backfill_resumes_remaining_rows(self):
        self.append(self.L3)
        self.expected()
        self.daemon.pipeline.live_release(self.k1, self.m1, self.rows[0]["web"], AT, self.m1)
        self.daemon.pipeline.live_release(self.k2, self.m2, self.rows[1]["web"], AT, self.m2)
        self.daemon = self.new_daemon()
        with self.assertNoLogs("ccd", "WARNING"):
            await self.run_pass()
        self.assertEqual(self.events(), 4)
        # The two seeded receipts were written with no audit row (the crash gap); the restart audits only the two it
        # wrote itself, and every merge still has exactly one receipt.
        self.assertEqual(self.audit_rows(), 2)
        for k in (self.k1, self.k2, self.k3, self.k4):
            self.assertEqual(len(self.receipts_of(k)), 1)

    async def test_pass_after_full_backfill_matches_and_logs_nothing(self):
        self.append(self.L3)
        self.expected()
        await self.run_pass()
        before = self.snapshot()
        self.daemon = self.new_daemon()
        with self.assertNoLogs("ccd", "WARNING"):
            await self.run_pass()
        self.assertEqual(self.snapshot(), before)

    async def test_pass_second_git_look_failing_never_turns_the_gate_off(self):
        """One judgment per pass: compute() and gate() share it, so a git failure on a repeated question cannot read
        as a fresh install and write everything without the expected file."""
        self.append(self.L3)
        real, seen = receipts.subprocess.run, set()

        def flaky(cmd, *a, **kw):
            if "merge-base" in cmd:
                if tuple(cmd) in seen:
                    return subprocess.CompletedProcess(cmd, 128, "", "fatal")
                seen.add(tuple(cmd))
            return real(cmd, *a, **kw)
        before = self.snapshot()
        with mock.patch.object(receipts.subprocess, "run", flaky), self.logged():
            await self.run_pass()
        self.assertEqual(self.snapshot(), before)

    async def test_pass_unjudgeable_boundary_holds_then_retries_without_a_file_change(self):
        self.append(self.L3)
        self.expected()
        real, state = receipts.subprocess.run, {"fail": True}

        def once(cmd, *a, **kw):
            if state["fail"] and "cat-file" in cmd and any(str(c).endswith(":server/ccd/receipts.py") for c in cmd):
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: bad object")
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", once), self.logged():
            await self.run_pass()
        self.assertEqual(self.events(), 0)
        state["fail"] = False
        await self.run_pass()                       # nothing changed on disk: the failed pass must not have set the mark
        self.assertEqual(self.events(), 4)

    async def test_pass_one_timeout_reading_a_merge_commit_is_retried_not_a_mismatch(self):
        self.append(self.L3)
        side = self.commit("side merge not in any build", parent=self.m1)
        git(self.repo, "checkout", "-q", "--detach", self.d)
        self.ticket(side)                           # not a line endpoint and not predicted: only the merge read sees it
        self.expected()
        real, state = receipts.subprocess.run, {"fail": True}

        def once(cmd, *a, **kw):
            if state["fail"] and "cat-file" in cmd and f"{side}^{{commit}}" in cmd:
                raise subprocess.TimeoutExpired(cmd, 1)
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", once), self.logged():
            await self.run_pass()
        self.assertEqual(self.events(), 0)
        state["fail"] = False
        await self.run_pass()                       # nothing changed on disk: the unclear answer must not set the mark
        self.assertEqual(self.events(), 4)

    async def test_pass_unclear_git_exit_on_a_merge_commit_is_unknown_not_missing(self):
        self.assertIsNone(self.git_has_with(128, "fatal: unable to read something"))
        self.assertIs(self.git_has_with(128, "fatal: Not a valid object name x"), False)

    def git_has_with(self, code, err):
        real = receipts.subprocess.run

        def fake(cmd, *a, **kw):
            if "cat-file" in cmd:
                return subprocess.CompletedProcess(cmd, code, "", err)
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", fake):
            return receipts.Git(self.repo).has(self.m3)

    def test_git_runs_with_the_c_locale(self):
        seen = []
        real = receipts.subprocess.run

        def spy(cmd, *a, **kw):
            seen.append(kw.get("env"))
            return real(cmd, *a, **kw)
        with mock.patch.object(receipts.subprocess, "run", spy):
            receipts.Git(self.repo).has(self.m1)
        self.assertEqual(seen[0]["LC_ALL"], "C")

    async def test_pass_expected_file_deleted_after_a_partial_backfill_holds_the_rest(self):
        self.append(self.L3)
        self.expected()
        self.daemon.pipeline.live_release(self.k1, self.m1, self.rows[0]["web"], AT, self.m1)
        self.exp_path.unlink()
        self.daemon = self.new_daemon()
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.events(), 1)
        self.assertIn("expected-missing", "".join(lg.output))

    async def test_pass_a_deeply_nested_expected_file_is_invalid_not_a_crash(self):
        self.append(self.L3)
        self.exp_path.write_text("[" * 200000)
        with self.logged() as lg:
            await self.run_pass()
        self.assertEqual(self.events(), 0)
        self.assertIn("expected-invalid", "".join(lg.output))

    async def test_pass_fresh_install_writes_without_expected_file(self):
        self.setUp_fresh = True
        fresh = self.commit("fresh", parent=self.d)         # a log whose every build already has receipts.py
        k = self.ticket(fresh)
        self.log.write_text(self.line(self.d, fresh))
        with self.assertNoLogs("ccd", "WARNING"):
            await self.run_pass()
        self.assertEqual([r["sha"] for r in self.receipts_of(k)], [fresh])

    def test_gate_is_the_only_path_and_returns_rows_and_classes(self):
        self.append(self.L3)
        res = receipts.compute(self.log, self.repo, receipts.merge_candidates(self.tasks.db), ())
        self.assertEqual(receipts.gate(res.lines, res.credits, self.exp_path, self.repo), ([], {"expected-missing": 1}))
        self.expected()
        allowed, classes = receipts.gate(res.lines, res.credits, self.exp_path, self.repo)
        self.assertEqual((len(allowed), classes), (4, {}))


if __name__ == "__main__":
    unittest.main()
