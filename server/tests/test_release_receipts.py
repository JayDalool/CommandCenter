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
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="receipts-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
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
        await self.daemon.release_receipts_once()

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
        await self.run_pass()
        after = self.tasks.db.execute("SELECT id, data FROM ticket_events WHERE kind='pipeline.live_release' "
                                      "ORDER BY id").fetchall()
        self.assertEqual(after[0], before[0])
        self.assertEqual(len(after), 2)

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


if __name__ == "__main__":
    unittest.main()
