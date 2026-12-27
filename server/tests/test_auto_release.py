"""Automatic release, slice 1: the dry run (CC-081, ccd/autorelease.py). It records what a release window would ship
and what happened; it never deploys, restarts, approves, rolls back or changes a gate. Synthetic tickets, shas and
logs only, and nothing here opens a socket or runs git."""
import ast
import asyncio
import datetime
import http.client
import json
import math
import os
import smtplib
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import types
import unittest
import urllib.request
import zoneinfo
from pathlib import Path
from unittest import mock

from ccd import autorelease, chat, config, flow, herdr, notify
from ccd.autorelease import ALLOWED, HELD, AutoRelease, eligibility
from ccd.pipeline import Pipeline
from ccd.release import Release
from ccd.store import Store
from ccd.tasks import TaskStore

from .test_api import HOST, ApiBase

WPG = zoneinfo.ZoneInfo("America/Winnipeg")
PROJECTS = [{"key": k, "name": k, "prefix": p} for k, p in
            (("gyst", "GYST"), ("commandcenter", "CC"), ("samvision", "SV"), ("mfe", "MFE"))]


def at(d, hh=0, mm=0):
    return datetime.datetime(2026, 11, d, hh, mm, tzinfo=WPG).timestamp()


W = at(18, 22)          # Wed 2026-11-18 22:00, the default window
DUE = at(17, 22)        # the digest went out 24 h before
SENT = DUE + 5          # ... and was delivered here
MERGED = at(18, 9)      # before the noon cutoff: this window's
GOOD_CAPS = {"health_checks": True, "auto_rollback": True}
TITLE = "Synthetic title words that must never be stored"


class FakePolicy:
    def __init__(self):
        self.caps = {k: dict(GOOD_CAPS) for k in ("gyst", "commandcenter", "samvision", "mfe")}

    def profile(self, key):
        return {"capabilities": self.caps[key]}


class Base(unittest.TestCase):
    MODE = "dry_run"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ccd-autorel-")
        self.store = Store(os.path.join(self.tmp, "ccd.db"))
        self.addCleanup(self.store.close)
        self.ts = TaskStore(os.path.join(self.tmp, "tasks.db"), PROJECTS)
        self.addCleanup(self.ts.close)
        self.pipe = Pipeline(self.ts)
        self.rel = Release(os.path.join(self.tmp, "release.json"))
        self.pipe.releases = self.rel
        for p in ("gyst", "commandcenter", "samvision"):
            self.rel.set_live(p, True)
        self.policy = FakePolicy()
        self.deploys = Path(self.tmp) / "deploys"
        self.stop = Path(self.tmp) / "auto-release.stop"
        self.pulled = set()
        self.ar = self.make()

    def make(self, mode=None):
        return AutoRelease(self.store, self.pipe, self.rel, self.policy, mode=mode or self.MODE, stop_file=self.stop,
                           deploys_dir=self.deploys,
                           pulls=lambda project, window: set(self.pulled))

    def log_line(self, project, name, row):
        d = self.deploys / project
        d.mkdir(parents=True, exist_ok=True)
        with open(d / name, "a") as f:
            f.write((row if isinstance(row, str) else json.dumps(row)) + "\n")

    def rehearse(self, project="commandcenter", result="pass"):
        self.log_line(project, "rehearsals.jsonl", {"at": "2026-11-10T00:00:00Z", "result": result})

    def healthy(self, project="commandcenter", when="2026-11-01T00:00:00Z"):
        self.log_line(project, "releases.jsonl", {"at": when, "result": "healthy"})

    def ticket(self, project="commandcenter", status="VERIFYING", deploy=True, verified=True, merged=MERGED):
        t, _ = self.ts.create(project, TITLE)
        d = {"env": "live", "requestedAt": merged, "approvedAt": None, "result": None} if deploy else None
        self.ts.db.execute("UPDATE tickets SET status=? WHERE key=?", (status, t["key"]))
        self.ts.db.execute("INSERT INTO ticket_work(ticket_id, merge, deploy, verification, updated_at) "
                           "VALUES (?,?,?,?,0)",
                           (t["id"], json.dumps({"at": merged}), json.dumps(d) if d else None,
                            json.dumps({"result": "pass"}) if verified else None))
        return t["key"]

    def set_deploy(self, key, **kw):
        tid = self.ts._id_of(key)
        d = json.loads(self.ts.db.execute("SELECT deploy FROM ticket_work WHERE ticket_id=?", (tid,)).fetchone()[0])
        d.update(kw)
        self.ts.db.execute("UPDATE ticket_work SET deploy=? WHERE ticket_id=?", (json.dumps(d), tid))

    def digest(self, keys, project="commandcenter", window=W, state="delivered", uncertain=False, sent=SENT):
        self.store.put(f"release_mail:{project}", [{
            "window": window, "due": window - 86400, "state": state, "uncertain": uncertain, "attempts": 1,
            "at": window - 86400, "sentAt": sent if state == "delivered" else None,
            "listed": {"scheduled": list(keys), "verified": [], "held": []}}])

    def ready(self, project="commandcenter", n=1):
        """n tickets that would release: their digest delivered, a rehearsal and a healthy release on record."""
        keys = [self.ticket(project) for _ in range(n)]
        self.digest(keys, project)
        self.rehearse(project)
        self.healthy(project)
        return keys

    def tick(self, when, ar=None):
        (ar or self.ar).run(ALLOWED, when)

    def through(self):
        self.tick(W + 60)

    def led(self, project="commandcenter"):
        return self.store.get(f"auto_release:{project}", None)[0]

    def rows(self, project="commandcenter", phase=None):
        led = self.led(project) or {"rows": []}
        return [r for r in led["rows"] if phase is None or r["phase"] == phase]

    def decision(self, project="commandcenter"):
        rows = self.rows(project, "decision")
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def events(self, key=None):
        q = "SELECT t.key, e.actor, e.kind, e.trigger, e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id " \
            "WHERE e.kind='release.dry_run'"
        return [r for r in self.ts.db.execute(q + " ORDER BY e.id") if key is None or r[0] == key]


class _nolog:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Flag(Base):
    def test_default_is_off(self):
        self.assertEqual(config.DEFAULTS["auto_release"], "off")
        self.assertEqual(autorelease.mode_of(config.DEFAULTS), "off")

    def test_only_the_exact_string_dry_run_turns_it_on(self):
        for v in ("off", "on", True, 1, "DRY_RUN", " dry_run", "dry_run ", "junk", None, ["dry_run"], {"x": 1}):
            with self.subTest(v=v), self.assertLogs("ccd", "WARNING") if v != "off" else _nolog():
                self.assertEqual(autorelease.mode_of({"auto_release": v}), "off")
        self.assertEqual(autorelease.mode_of({}), "off")
        self.assertEqual(autorelease.mode_of({"auto_release": "dry_run"}), "dry_run")

    def test_off_on_and_junk_write_no_row_and_no_event(self):
        keys = self.ready()
        for v in (None, "off", "on", True, "DRY_RUN", "junk"):
            with self.subTest(v=v):
                with self.assertLogs("ccd", "WARNING") if v not in (None, "off") else _nolog():
                    mode = autorelease.mode_of({} if v is None else {"auto_release": v})
                ar = self.make(mode)
                self.tick(W + 60, ar)
                self.tick(W + 3 * 3600, ar)
                run_async(ar.tick(ALLOWED, W + 60))
                self.assertIsNone(self.led())
                self.assertEqual(self.events(), [])
        self.through()
        self.assertEqual(self.decision()["items"][0]["key"], keys[0])

    def test_a_stop_file_writes_nothing(self):
        self.ready()
        self.stop.write_text("")
        self.through()
        self.tick(W + 3 * 3600)
        self.assertEqual((self.led(), self.events()), (None, []))
        self.assertTrue(self.ar.public(["commandcenter"])["stopped"])

    def test_a_stop_file_that_cannot_be_checked_counts_as_present(self):
        """Real filesystem errors, not a mock: Path.exists() says False for both, which would fail open."""
        self.ready()
        plain = Path(self.tmp) / "plain"
        plain.write_text("")
        loop = Path(self.tmp) / "loop"
        os.symlink(loop, loop)
        for path in (plain / "auto-release.stop", loop):        # ENOTDIR, ELOOP
            with self.subTest(str(path)):
                self.assertFalse(path.exists())
                self.ar.stop_file = path
                self.through()
                self.assertEqual((self.led(), self.events()), (None, []))
                self.assertTrue(self.ar.stopped)
        self.ar.stop_file = self.stop
        self.through()
        self.assertFalse(self.ar.stopped)
        self.decision()

    def test_a_stop_path_of_any_kind_counts_as_present(self):
        """CC-081 round 5, c8: the path itself is checked, not what a symlink points at. A dangling link used to read
        as absent, and an unreadable parent must stop the tick too."""
        self.ready()
        target = Path(self.tmp) / "target"
        target.write_text("")
        dangling, to_file, a_dir = (Path(self.tmp) / n for n in ("dangling", "to-file", "a-dir"))
        os.symlink(Path(self.tmp) / "nowhere", dangling)
        os.symlink(target, to_file)
        a_dir.mkdir()
        locked = Path(self.tmp) / "locked"
        locked.mkdir()
        (locked / "auto-release.stop").write_text("")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        for path in (dangling, to_file, a_dir, locked / "auto-release.stop"):
            with self.subTest(path.name):
                self.ar.stop_file = path
                self.through()
                self.assertEqual((self.led(), self.events()), (None, []))
                self.assertTrue(self.ar.stopped)


class AllowList(Base):
    def test_the_allow_list_is_exactly_gyst_and_commandcenter(self):
        self.assertEqual(ALLOWED, ("gyst", "commandcenter"))

    def test_other_projects_are_never_eligible_whatever_the_facts(self):
        good = {"capabilities": GOOD_CAPS, "rehearsal": "pass", "health": True, "held": False}
        f = {"K-1": {"status": "VERIFYING", "env": "live", "requested": True, "result": None, "urgent": False,
                     "verified": True, "heldUntil": None}}
        for p in ("samvision", "mfe", "gauzemate"):
            r = eligibility(p, ["K-1"], f, good)
            self.assertEqual((r["eligible"], r["blockers"]), (False, ["not on the automatic release list"]))
        for p in ALLOWED:
            self.assertTrue(eligibility(p, ["K-1"], f, good)["eligible"])

    def test_samvision_live_with_a_digest_gets_no_row(self):
        key = self.ticket("samvision")
        self.digest([key], "samvision")
        self.through()
        self.assertIsNone(self.led("samvision"))
        self.assertEqual(self.events(), [])

    def test_a_project_that_is_not_live_gets_no_row(self):
        self.ready("gyst")
        self.rel.set_live("gyst", False)
        self.through()
        self.assertIsNone(self.led("gyst"))


class Manifest(Base):
    def test_no_digest_a_failed_or_an_uncertain_one_means_no_manifest_emailed(self):
        key = self.ticket()
        self.rehearse()
        self.healthy()
        for name, setup in (("none", lambda: None),
                            ("failed", lambda: self.digest([key], state="failed")),
                            ("uncertain", lambda: self.digest([key], state="failed", uncertain=True))):
            with self.subTest(name):
                self.store.put("auto_release:commandcenter", {"rows": []})
                self.store.put("release_mail:commandcenter", [])
                setup()
                self.through()
                d = self.decision()
                self.assertIn("no manifest emailed", d["blockers"])
                self.assertEqual((d["eligible"], d["items"]), (False, []))
        self.assertEqual(self.events(), [])

    def test_only_digest_items_are_judged(self):
        listed = self.ready()[0]
        other = self.ticket()       # merged and waiting, but not on the emailed manifest
        self.through()
        d = self.decision()
        self.assertEqual([i["key"] for i in d["items"]], [listed])
        self.assertEqual(self.events(other), [])

    def test_a_pulled_item_is_held_alone(self):
        keys = self.ready(n=2)
        self.pulled = {keys[1]}
        self.through()
        d = self.decision()
        self.assertEqual([(i["key"], i["reasons"]) for i in d["items"]],
                         [(keys[0], []), (keys[1], ["pulled from the release"])])
        self.assertEqual([i["would"] for i in d["items"]], ["release", "hold"])

    def test_keys_outside_the_project_are_never_stored_or_written_to(self):
        sv = self.ticket("samvision")
        cc = self.ready()[0]
        self.digest([cc, sv, "GYST-001", "not a key", "CC-999"])
        self.through()
        d = self.decision()
        self.assertEqual([i["key"] for i in d["items"]], [cc, "CC-999"])
        self.assertIn("manifest names a ticket outside the project", d["blockers"])
        self.assertEqual(d["items"][1]["reasons"], ["ticket not found"])
        stored = json.dumps(self.led())
        self.assertNotIn(sv, stored)
        self.assertNotIn("not a key", stored)
        self.assertEqual(self.events(sv), [])
        self.assertEqual([e[0] for e in self.events()], [cc])
        db = sqlite3.connect(self.ts.path, isolation_level=None)
        self.addCleanup(db.close)
        self.assertFalse(Pipeline.release_dry_run(db, "commandcenter", sv, "x", {"window": W, "phase": "decision"}))
        self.assertEqual(self.events(sv), [])


class Readiness(Base):
    def test_capabilities_rehearsal_and_health_are_each_a_blocker(self):
        self.ready()
        self.policy.caps["commandcenter"] = {"health_checks": False, "auto_rollback": False}
        (self.deploys / "commandcenter" / "rehearsals.jsonl").unlink()
        (self.deploys / "commandcenter" / "releases.jsonl").unlink()
        self.through()
        d = self.decision()
        self.assertEqual(d["blockers"], ["health checks not configured", "rollback not configured",
                                         "no rehearsal recorded", "no health check recorded"])
        self.assertEqual((d["eligible"], d["items"][0]["would"]), (False, "hold"))

    def test_a_missing_release_log_alone_blocks_the_recorded_decision(self):
        self.ready()
        (self.deploys / "commandcenter" / "releases.jsonl").unlink()
        self.through()
        d = self.decision()
        self.assertEqual((d["eligible"], d["blockers"]), (False, ["no health check recorded"]))

    def test_a_failed_rehearsal_blocks(self):
        self.ready()
        self.rehearse(result="fail")
        self.through()
        self.assertEqual(self.decision()["blockers"], ["last rehearsal failed"])

    def test_a_forged_rehearsal_pass_with_capabilities_false_is_not_eligible(self):
        self.ready()
        self.policy.caps["commandcenter"] = {"health_checks": False, "auto_rollback": True}
        self.through()
        d = self.decision()
        self.assertEqual((d["eligible"], d["blockers"]), (False, ["health checks not configured"]))

    def test_all_present_is_eligible(self):
        key = self.ready()[0]
        self.through()
        d = self.decision()
        self.assertEqual((d["eligible"], d["blockers"], d["items"]),
                         (True, [], [{"key": key, "would": "release", "reasons": []}]))
        ev = self.events(key)
        self.assertEqual([(e[1], e[2]) for e in ev], [("system:auto-release", "release.dry_run")])
        self.assertTrue(ev[0][3].startswith("manifest ticket eligible to release in Wed 2026-11-18 22:00 "), ev[0][3])


class SeparateFromMerge(Base):
    def test_autorelease_does_not_import_merge_policy_or_anything_that_acts(self):
        src = Path(autorelease.__file__).read_text()
        names = set()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[-1] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names |= {a.name for a in node.names} | {(node.module or "").split(".")[-1]}
        for bad in ("merge_policy", "broker", "herdr", "chat", "leadchat", "notify", "urllib", "http", "socket",
                    "smtplib", "releasemail", "store"):
            self.assertNotIn(bad, names)
        for word in ("go-live", "systemctl", "deploy-web"):
            self.assertNotIn(word, src)

    def test_a_merge_ready_ticket_without_verification_is_held(self):
        self.ready()
        key = self.ticket(verified=False)
        self.digest([key])
        self.through()
        self.assertEqual(self.decision()["items"],
                         [{"key": key, "would": "hold", "reasons": ["verification has not passed"]}])

    def test_an_eligible_item_needs_no_merge_readiness_facts(self):
        key = self.ready()[0]
        facts = self.pipe.release_facts("commandcenter", [key], W + 60)["items"][key]
        self.assertFalse({"review", "ci", "gate", "merge", "mergeable"} & set(facts))
        self.assertEqual(autorelease.item_reasons(facts, False), [])


class NoCommit(Base):
    def test_a_dry_run_checks_no_commit(self):
        """Question 255: the pinned sha and range check are slice 2; no row, answer or source claims a commit check."""
        self.ready()
        self.through()
        d = self.decision()
        self.assertEqual(set(d), {"eligible", "blockers", "items", "phase", "window", "at", "manifest", "local",
                                  "delivered"})
        self.assertNotIn("outcome", set(self.ar.public(["commandcenter"])["projects"]["commandcenter"]))
        self.assertEqual(self.rows(phase="outcome"), [])
        wr = self.ar.public(["commandcenter"])["projects"]["commandcenter"]["wouldRelease"]
        self.assertEqual(set(wr), {"window", "at", "eligible", "blockers", "items"})
        src = Path(autorelease.__file__).read_text()
        for word in ("subprocess", "reflog", "rev-parse", "origin/main"):
            self.assertNotIn(word, src)


class StopUnderLock(Base):
    """c8 (Codex round 2): the stop file appearing while a write waits for tasks.db or ccd.db's lock must still stop it."""

    def test_a_stop_file_created_while_the_ticket_write_waits_for_its_lock_writes_nothing(self):
        keys = self.ready()
        locker = sqlite3.connect(self.ts.path, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute("BEGIN IMMEDIATE")           # another writer holds tasks.db
        worker = threading.Thread(target=self.tick, args=(W + 60,))
        with mock.patch.object(autorelease, "DB_TIMEOUT", 5.0):
            worker.start()
            for _ in range(200):                    # the decision row is committed, the note is now waiting for the lock
                if self.rows(phase="decision"):
                    break
                time.sleep(0.01)
            self.assertTrue(self.rows(phase="decision"))
            time.sleep(0.2)
            self.stop.write_text("")
            locker.execute("ROLLBACK")
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.events(), [])
        self.assertFalse(self.decision()["delivered"])
        self.stop.unlink()                          # once the file is gone the same row is finished, once
        self.tick(W + 120)
        self.assertEqual([e[0] for e in self.events()], keys)

    def test_the_ledger_write_checks_the_stop_file_once_it_holds_the_lock(self):
        self.ready()
        self.tick(W + 60)
        before = self.led()
        self.stop.write_text("")
        db = sqlite3.connect(self.store.path, isolation_level=None)
        self.addCleanup(db.close)
        led = self.ar.ledger("commandcenter")
        led["rows"] = []
        self.assertFalse(self.ar._save(db, "commandcenter", led))
        self.assertEqual(self.led(), before)
        self.stop.unlink()
        self.assertTrue(self.ar._save(db, "commandcenter", led))
        self.assertEqual(self.led()["rows"], [])


class _Spy:
    """A connection whose INSERT into `table` first runs `hook` (creating the stop file inside the write)."""

    def __init__(self, db, table, hook):
        self.db, self.table, self.hook = db, table, hook

    def execute(self, sql, *args):
        if sql.lstrip().startswith("INSERT INTO " + self.table):
            self.hook()
        return self.db.execute(sql, *args)


class StopDuringWrite(Base):
    """CC-081 round 3, finding 1: a stop file created during the write must not leave the row saved."""

    def test_a_stop_file_created_during_the_ledger_write_leaves_no_row(self):
        self.ready()
        db = sqlite3.connect(self.store.path, isolation_level=None)
        self.addCleanup(db.close)
        led = self.ar.ledger("commandcenter")
        led["rows"] = [{"phase": "decision", "window": W, "items": []}]
        spy = _Spy(db, "kv", lambda: self.stop.write_text(""))
        self.assertFalse(self.ar._save(spy, "commandcenter", led))
        self.assertIsNone(self.led())

    def test_a_stop_file_created_during_the_ticket_write_leaves_no_event(self):
        key = self.ready()[0]
        db = sqlite3.connect(self.ts.path, isolation_level=None)
        self.addCleanup(db.close)
        spy = _Spy(db, "ticket_events", lambda: self.stop.write_text(""))
        r = Pipeline.release_dry_run(spy, "commandcenter", key, "x", {"window": W, "phase": "decision"},
                                     guard=self.ar.on)
        self.assertIsNone(r)
        self.assertEqual(self.events(), [])

    def test_a_refused_decision_save_does_not_deliver_anything(self):
        self.ready()
        calls = []

        def refuse(db, project, led, window=None):
            calls.append(window)
            return False
        self.ar._save = refuse
        self.tick(W + 60)
        self.assertEqual(self.events(), [])
        self.assertTrue(calls)              # refused each time; nothing downstream saved or delivered


class Hold(Base):
    def test_a_failed_or_inconclusive_release_since_the_last_pass_holds_the_project(self):
        for result in ("failed", "inconclusive"):
            with self.subTest(result):
                self.setUp()
                self.ready()
                self.log_line("commandcenter", "releases.jsonl", {"at": "2026-11-11T00:00:00Z", "result": result})
                self.through()
                self.assertIn(HELD, self.decision()["blockers"])

    def test_a_ticket_deployed_fail_holds_the_project(self):
        self.ready()
        old = self.ticket()
        self.set_deploy(old, result="fail", deployedAt=at(11, 23), deployedBy="jay")
        self.through()
        self.assertIn(HELD, self.decision()["blockers"])

    def test_a_pass_after_the_failure_before_it_was_seen_is_not_held(self):
        self.ready()
        self.log_line("commandcenter", "releases.jsonl", {"at": "2026-11-10T00:00:00Z", "result": "failed"})
        self.healthy(when="2026-11-11T00:00:00Z")
        self.through()
        self.assertNotIn(HELD, self.decision()["blockers"])

    def test_the_hold_is_sticky_and_this_slice_has_no_clear(self):
        self.ready()
        self.log_line("commandcenter", "releases.jsonl", {"at": "2026-11-11T00:00:00Z", "result": "failed"})
        self.tick(DUE + 60)
        self.assertTrue(self.led()["hold"])
        (self.deploys / "commandcenter" / "releases.jsonl").unlink()     # deleting the log clears nothing
        self.healthy(when="2026-11-12T00:00:00Z")                         # nor does a forged healthy line
        self.tick(W + 60)
        self.assertIn(HELD, self.decision()["blockers"])
        self.assertIsNotNone(self.ar.public(["commandcenter"])["projects"]["commandcenter"]["held"])
        self.assertFalse(hasattr(autorelease, "clear_hold"))
        self.assertFalse(hasattr(autorelease, "main"))

    def test_a_non_finite_or_overflowing_log_time_is_unreadable_never_saved(self):
        for bad in ("1e999", "-1e999", "NaN", "Infinity", "1e300", "-5"):
            with self.subTest(bad):
                self.setUp()
                self.ready()
                self.log_line("commandcenter", "releases.jsonl", '{"at": %s, "result": "failed"}' % bad)
                good, last_bad = autorelease.release_log("commandcenter", self.deploys)
                self.assertEqual(good, autorelease._when({"at": "2026-11-01T00:00:00Z"}))   # only ready()'s own line
                self.assertTrue(math.isfinite(last_bad))       # undated failure: fails closed at now
                self.tick(DUE + 60)
                self.assertTrue(self.led()["hold"])
                json.dumps(self.led()["hold"], allow_nan=False)
                json.dumps(self.ar.public(["commandcenter"]), allow_nan=False)

    def test_an_overflowing_healthy_time_is_no_proof_of_health(self):
        self.log_line("commandcenter", "releases.jsonl", '{"at": 1e999, "result": "healthy"}')
        self.log_line("commandcenter", "releases.jsonl", '{"at": 1e300, "result": "healthy"}')
        self.log_line("commandcenter", "releases.jsonl", {"at": "2026-11-11T00:00:00Z", "result": "failed"})
        good, bad = autorelease.release_log("commandcenter", self.deploys)
        self.assertIsNone(good)
        self.assertIsNotNone(bad)

    def test_a_non_finite_ticket_deploy_time_counts_as_failing_now_so_it_holds(self):
        """Was "ignored" in e51887c; an unreadable failure time must not hide the failure (CC-081 plan, step 2)."""
        self.ready()
        key = self.ticket()
        self.set_deploy(key, result="fail", deployedAt=float("inf"))
        self.tick(DUE + 60)
        self.assertTrue(self.led()["hold"])

    def test_the_release_response_stays_serializable_after_off_whatever_is_stored(self):
        for hold in ({"since": float("inf"), "at": float("nan")}, {"since": 1e300, "at": "x"}, "junk"):
            with self.subTest(hold):
                self.setUp()
                self.store.db.execute("INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,0)",
                                      ("auto_release:commandcenter", json.dumps({"rows": [], "hold": hold})))
                for mode in (self.MODE, "off"):
                    out = self.make(mode).public(["commandcenter"])
                    json.dumps(out, allow_nan=False)
                    self.assertIsNotNone(out["projects"]["commandcenter"]["held"])   # still held; bad times are None

    BAD_TIMES = ["1e999", "-1e999", "NaN", "Infinity", "-Infinity", "1e300", "-5", "0", "true", "null", "[1]", '{"a":1}',
                 '"x"', '"9999-12-31T23:59:59Z"', '"0001-01-01T00:00:00Z"', '"1969-12-31T23:59:59Z"',
                 '"2023-12-31T23:59:59Z"', "253402300799", "2.5e11", "99999999999999999999999"]

    def test_every_bad_time_is_unreadable_and_never_hides_a_failure_or_shows_health(self):
        """The findings of every review round, one table: read_time, the log, the hold, the ticket facts, the page."""
        for bad in self.BAD_TIMES:
            with self.subTest(bad):
                self.setUp()
                self.assertIsNone(autorelease.read_time(json.loads(bad)))
                # as a failed row: fails closed (counts as now) and holds
                self.ready()
                self.log_line("commandcenter", "releases.jsonl", '{"at": %s, "result": "failed"}' % bad)
                good, last_bad = autorelease.release_log("commandcenter", self.deploys)
                self.assertAlmostEqual(last_bad, time.time(), delta=30)
                self.tick(DUE + 60)
                self.assertTrue(self.led()["hold"])
                json.dumps(self.ar.public(["commandcenter"]), allow_nan=False)
                # as a healthy row after a real failure: ignored, so the failure still holds
                self.setUp()
                self.log_line("commandcenter", "releases.jsonl", {"at": "2026-11-11T00:00:00Z", "result": "failed"})
                self.log_line("commandcenter", "releases.jsonl", '{"at": %s, "result": "healthy"}' % bad)
                self.assertIsNone(autorelease.release_log("commandcenter", self.deploys)[0])
                self.ready()
                self.tick(DUE + 60)
                self.assertTrue(self.led()["hold"])
                # as a ticket's deployedAt: a bad fail holds, a bad pass shows no health
                self.setUp()
                self.ready()
                key = self.ticket()
                self.set_deploy(key, result="fail", deployedAt=json.loads(bad))
                self.assertAlmostEqual(self.pipe.release_facts("commandcenter", [], 0)["lastFail"], time.time(), delta=30)
                self.set_deploy(key, result="pass")
                self.assertIsNone(self.pipe.release_facts("commandcenter", [], 0)["lastPass"])
                # as a saved hold or decision window: the page still answers
                self.store.db.execute("INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,0)",
                                      ("auto_release:commandcenter", '{"rows": [{"phase": "decision", "window": %s}], '
                                       '"hold": {"since": %s, "at": %s}}' % (bad, bad, bad)))
                for mode in (self.MODE, "off"):
                    out = self.make(mode).public(["commandcenter"])
                    json.dumps(out, allow_nan=False)
                    self.assertTrue(out["projects"]["commandcenter"]["held"])
                # inside a stored row's at / items: cleaned out, the page answers, held says unreadable
                self.store.db.execute("INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,0)",
                                      ("auto_release:commandcenter", '{"rows": [{"phase": "decision", "window": %s, '
                                       '"at": %s, "items": [{"x": %s}]}], "hold": null}' % (W, bad, bad)))
                body = self.ar.public(["commandcenter"])["projects"]["commandcenter"]
                json.dumps(body, allow_nan=False)
                if "NaN" in bad or "Infinity" in bad or "1e999" in bad:
                    self.assertEqual(body["held"]["reason"], "unreadable")     # cleaned, and says so

    def test_a_bad_saved_ledger_never_breaks_the_page(self):
        for raw in ("not json", "[1]", '{"rows": 5, "hold": 7}', '{"rows": [1, null, {"x": 1}, {"phase": 3}]}',
                    '{"rows": [{"phase": "decision"}]}'):
            with self.subTest(raw):
                self.setUp()
                self.store.db.execute("INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,0)",
                                      ("auto_release:commandcenter", raw))
                json.dumps(self.ar.public(["commandcenter"]), allow_nan=False)
                self.tick(DUE + 60)         # and the worker does not raise

    def test_an_unreadable_ledger_keeps_the_hold_and_says_unreadable(self):
        """CC-081 review: bad saved JSON read as 'nothing held', so a healthy log line after a failure showed no hold."""
        for raw in ("not json", "[1]", '{"rows": 5}', '{"rows": [], "hold": 7}', '{"hold": false}'):
            with self.subTest(raw):
                self.setUp()
                self.ready()
                self.log_line("commandcenter", "releases.jsonl", {"at": "2026-11-11T00:00:00Z", "result": "failed"})
                self.healthy(when="2026-11-12T00:00:00Z")
                self.store.db.execute("INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,0)",
                                      ("auto_release:commandcenter", raw))
                self.tick(DUE + 60)
                out = self.ar.public(["commandcenter"])["projects"]["commandcenter"]
                self.assertEqual((out["held"]["unreadable"], out["held"]["reason"]), (True, "unreadable"))
                self.assertTrue(out["unreadable"])
                self.assertIsNone(out["wouldRelease"])
                self.assertEqual(self.store.db.execute("SELECT value FROM kv WHERE key=?",
                                                       ("auto_release:commandcenter",)).fetchone()[0], raw)  # not overwritten

    def test_a_stored_row_the_reader_drops_makes_the_ledger_unreadable_and_is_never_written_over(self):
        """A decision row with an infinite window, or a row that is not an object, is dropped by the row filter; that
        must read as unreadable, not as an empty ledger that the next tick records over."""
        good = '{"phase": "decision", "window": %s, "at": 1, "eligible": true, "blockers": [], "items": []}' % W
        for name, raw in (("infinite window", '{"rows": [{"phase": "decision", "window": Infinity}], "hold": null}'),
                          ("non-object row", '{"rows": [42, %s], "hold": null}' % good)):
            with self.subTest(name):
                self.setUp()
                self.ready()
                self.store.db.execute("INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,0)",
                                      ("auto_release:commandcenter", raw))
                self.assertTrue(self.ar.ledger("commandcenter")["unreadable"])
                self.tick(DUE + 60)
                out = self.ar.public(["commandcenter"])["projects"]["commandcenter"]
                self.assertTrue(out["unreadable"])
                self.assertIsNone(out["wouldRelease"])
                self.assertEqual(self.store.db.execute("SELECT value FROM kv WHERE key=?",
                                                       ("auto_release:commandcenter",)).fetchone()[0], raw)

    def test_a_readable_ledger_says_not_unreadable(self):
        self.ready()
        self.tick(DUE + 60)
        self.assertIs(self.ar.public(["commandcenter"])["projects"]["commandcenter"]["unreadable"], False)

    def test_a_nan_inside_a_stored_row_answers_unreadable_not_a_500(self):
        raw = ('{"rows": [{"phase": "decision", "window": %s, "at": NaN, "eligible": true, "blockers": [], '
               '"items": [{"x": Infinity}]}], "hold": null}' % W)
        self.store.db.execute("INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,0)",
                              ("auto_release:commandcenter", raw))
        out = self.ar.public(["commandcenter"])
        json.dumps(out, allow_nan=False)
        self.assertTrue(out["projects"]["commandcenter"]["unreadable"])
        self.assertEqual(out["projects"]["commandcenter"]["held"]["reason"], "unreadable")
        self.assertIsNone(out["projects"]["commandcenter"]["wouldRelease"])

    def test_an_absent_or_unreadable_release_log(self):
        self.assertEqual(autorelease.release_log("commandcenter", self.deploys), (None, None))
        self.log_line("commandcenter", "releases.jsonl", "not json")
        good, bad = autorelease.release_log("commandcenter", self.deploys)
        self.assertIsNone(good)
        self.assertIsNotNone(bad)


class Dedup(Base):
    def test_a_restart_mid_window_writes_no_second_decision(self):
        key = self.ready()[0]
        self.through()
        self.ar = self.make()       # a restart: a new AutoRelease on the same databases
        self.tick(W + 120)
        self.tick(W + 600)
        self.decision()
        self.assertEqual(len(self.events(key)), 1)

    def test_replaying_an_older_window_after_a_newer_decision_writes_no_second_decision(self):
        """Finding 4: the check looks at every retained decision, not only the newest, and again under the save lock."""
        self.ready()
        self.through()
        self.rel.set_window(4, "22:00")
        self.tick(at(19, 22, 1))
        self.rel.set_window(3, "22:00")
        self.ar = self.make()           # a restart, then the clock replays the older window
        self.tick(W + 120)
        self.assertEqual(sorted(r["window"] for r in self.rows(phase="decision")), sorted([W, at(19, 22)]))

    def test_replaying_a_window_older_than_the_newest_recorded_is_refused_even_past_the_retention(self):
        """Round 5: 13 weekly decisions evict the first from the 12-row ledger; replaying it must not be recorded
        again, evict a newer row or push the newest out of wouldRelease."""
        base = datetime.datetime(2026, 11, 18, 22, tzinfo=WPG)
        weeks = [(base + datetime.timedelta(days=7 * k)).timestamp() for k in range(13)]
        for w in weeks:
            self.tick(w + 60)
        before = (self.led(), self.events())
        self.assertEqual(len(self.rows(phase="decision")), 12)
        self.assertEqual(self.rows(phase="decision")[0]["window"], weeks[12])
        self.assertNotIn(weeks[0], [r["window"] for r in self.rows(phase="decision")])
        # Without this spy the test also passes when only _decide's older-window check is removed, because _save
        # still refuses the write. The replay must be stopped in _decide, before any decision save is attempted.
        real_save = AutoRelease._save
        decision_saves = []

        def spy(me, db, project, led, window=None):
            if window is not None:
                decision_saves.append(window)
            return real_save(me, db, project, led, window=window)
        with mock.patch.object(AutoRelease, "_save", spy):
            self.tick(weeks[0] + 60)
        self.assertEqual(decision_saves, [])
        self.assertEqual((self.led(), self.events()), before)
        self.assertEqual(self.ar.public(["commandcenter"])["projects"]["commandcenter"]["wouldRelease"]["window"],
                         weeks[12])
        # equal to the newest: today's dedup, nothing changes
        self.tick(weeks[12] + 120)
        self.assertEqual((self.led(), self.events()), before)

    def test_the_save_refuses_a_decision_older_than_the_newest_stored(self):
        self.ready()
        self.through()
        newer = at(25, 22)
        self.rel.set_window(3, "22:00")
        self.tick(newer + 60)
        db = sqlite3.connect(self.store.path, isolation_level=None)
        self.addCleanup(db.close)
        old = {"rows": [{"phase": "decision", "window": at(11, 22), "items": []}], "hold": None}
        self.assertFalse(self.ar._save(db, "commandcenter", old, window=at(11, 22)))
        self.assertEqual([r["window"] for r in self.rows(phase="decision")], [newer, W])

    def test_the_save_itself_refuses_a_second_decision_for_one_window(self):
        self.ready()
        self.through()
        db = sqlite3.connect(self.store.path, isolation_level=None)
        self.addCleanup(db.close)
        stale = {"rows": [], "hold": None}      # a reader that had not seen the stored decision
        stale["rows"].insert(0, {"phase": "decision", "window": W, "items": []})
        self.assertFalse(self.ar._save(db, "commandcenter", stale, window=W))
        self.assertEqual(len(self.rows(phase="decision")), 1)

    def test_a_window_moved_within_the_release_writes_nothing_more(self):
        self.ready()
        self.through()
        self.rel.set_window(3, "23:00")
        self.tick(W + 3600 + 60)
        self.decision()

    def test_a_window_moved_to_another_day_gets_its_own_decision(self):
        self.ready()
        self.through()
        self.rel.set_window(4, "22:00")          # Thursday
        self.tick(at(19, 22, 1))
        self.assertEqual([r["window"] for r in self.rows(phase="decision")], [at(19, 22), W])

    def test_a_failed_digest_gives_one_no_manifest_row_and_no_retry_duplicate(self):
        key = self.ticket()
        self.digest([key], state="failed")
        self.through()
        self.tick(W + 120)
        self.digest([key], state="failed")
        self.tick(W + 180)
        self.assertIn("no manifest emailed", self.decision()["blockers"])

    def test_a_partial_event_write_is_finished_after_a_restart_never_duplicated(self):
        keys = self.ready(n=3)
        real = Pipeline.release_dry_run
        calls = []

        def flaky(db, project, key, text, data, guard=None):
            calls.append(key)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return real(db, project, key, text, data, guard)
        with mock.patch.object(Pipeline, "release_dry_run", staticmethod(flaky)), self.assertLogs("ccd", "WARNING"):
            self.through()
        self.assertEqual([e[0] for e in self.events()], keys[:1])
        self.assertFalse(self.decision()["delivered"])
        self.ar = self.make()       # a restart
        self.tick(W + 120)
        self.tick(W + 180)
        self.assertEqual(sorted(e[0] for e in self.events()), sorted(keys))
        self.assertTrue(self.decision()["delivered"])


class Responsive(Base):
    def test_a_locked_database_and_a_fifo_log_never_stall_the_loop(self):
        keys = self.ready()
        log = self.deploys / "commandcenter" / "releases.jsonl"
        log.unlink()
        os.mkfifo(log)                  # opening this for a blocking read would hang until a writer comes
        locker = sqlite3.connect(self.ts.path, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute("BEGIN IMMEDIATE")           # another writer holds tasks.db
        gaps = []

        async def main():
            last = time.monotonic()

            async def beat():
                nonlocal last
                while True:
                    await asyncio.sleep(0.01)
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now
            b = asyncio.create_task(beat())
            t0 = time.monotonic()
            await self.ar.tick(ALLOWED, W + 60)
            took = time.monotonic() - t0
            b.cancel()
            return took
        with mock.patch.object(autorelease, "DB_TIMEOUT", 0.5), self.assertLogs("ccd", "WARNING"):
            took = asyncio.run(main())
        self.assertLess(took, 5)
        self.assertLess(max(gaps), 0.25, "the event loop stalled")
        self.assertIn("no health check recorded", self.decision()["blockers"])
        self.assertEqual(self.events(), [])
        locker.execute("ROLLBACK")
        self.tick(W + 120)                          # the lock is gone: the notes are finished
        self.assertEqual([e[0] for e in self.events()], keys)

    def test_a_tick_past_its_deadline_returns_and_the_next_is_skipped(self):
        gate = threading.Event()
        runs = []

        def slow(*a):
            runs.append(a)
            gate.wait(5)
        self.ar.run = slow

        async def main():
            t0 = time.monotonic()
            await self.ar.tick(ALLOWED, W + 60)
            took, busy = time.monotonic() - t0, self.ar._busy
            await self.ar.tick(ALLOWED, W + 60)
            gate.set()
            for _ in range(100):
                if not self.ar._busy:
                    break
                await asyncio.sleep(0.01)
            return took, busy
        with mock.patch.object(autorelease, "TICK_DEADLINE", 0.2), self.assertLogs("ccd", "WARNING"):
            took, busy = asyncio.run(main())
        self.assertLess(took, 1)
        self.assertTrue(busy)
        self.assertEqual(len(runs), 1)
        self.assertFalse(self.ar._busy)


def run_async(coro):
    return asyncio.run(coro)


class Tripwire:
    def __init__(self, hits, name):
        self._hits, self._name = hits, name

    def __getattr__(self, attr):
        self._hits.append(f"{self._name}.{attr}")
        raise AssertionError(f"the dry run touched {self._name}.{attr}")


class WithDaemon(Base):
    def daemon(self, **over):
        from ccd.daemon import Daemon
        from .helpers import cfg
        store = Store(os.path.join(self.tmp, "real.db"))
        self.addCleanup(store.close)
        return Daemon(cfg(meter={"enabled": False}, release_path=os.path.join(self.tmp, "release.json"),
                          work_mode_path=os.path.join(self.tmp, "wm.json"), **over), store, None, tasks=self.ts)


class Safety(WithDaemon):
    def test_the_daemon_tick_never_reaches_anything_that_acts_even_when_it_fails(self):
        from ccd.daemon import Daemon
        keys = self.ready(n=2)
        d = self.daemon(auto_release="dry_run")
        ar = d.auto_release
        ar.stop_file, ar.deploys_dir = self.stop, self.deploys
        ar.policy = self.policy
        d.store.put("release_mail:commandcenter", self.store.get("release_mail:commandcenter")[0])
        hits = []
        d.herdr = Tripwire(hits, "herdr")
        d.notifier = Tripwire(hits, "notifier")

        def boom(name):
            def f(*a, **k):
                hits.append(name)
                raise AssertionError(f"the dry run called {name}")
            return f
        wires = [(herdr.Herdr, "_open"), (herdr.Herdr, "call"), (chat.Chat, "add"), (notify.SlackWeb, "post"),
                 (notify.Notifier, "post"), (notify.Notifier, "push"), (smtplib, "SMTP"), (smtplib, "SMTP_SSL"),
                 (urllib.request, "urlopen"), (http.client.HTTPConnection, "request"),
                 (socket, "create_connection"), (subprocess, "Popen"), (subprocess, "run"), (Daemon, "_event"), (Store, "append"),
                 (Pipeline, "_tx"), (Pipeline, "confirm"), (Pipeline, "deploy_request"), (Pipeline, "deployed"),
                 (Pipeline, "deploy_go"), (Pipeline, "deploy_plan"), (Pipeline, "verify"), (TaskStore, "_apply"),
                 (TaskStore, "_touch")]
        before_events = d.store.last_seq()

        def snap():
            return (self.ts.db.execute("SELECT key, status, updated_at FROM tickets ORDER BY id").fetchall(),
                    self.ts.db.execute("SELECT * FROM ticket_work ORDER BY ticket_id").fetchall(),
                    [flow.idle_since(self.pipe._events(self.ts._id_of(k))) for k in keys])
        before = snap()
        patches = [mock.patch.object(obj, name, boom(f"{getattr(obj, '__name__', obj)}.{name}")) for obj, name in wires]
        for p in patches:
            p.start()
        try:
            run_async(d.auto_release_tick(W + 60))
            run_async(d.auto_release_tick(W + 3 * 3600))
            with mock.patch.object(Pipeline, "release_facts", side_effect=RuntimeError("boom")), \
                    self.assertLogs("ccd", "WARNING"):
                run_async(d.auto_release_tick(W + 7 * 86400 + 60))
        finally:
            for p in patches:
                p.stop()
            d.herdr = d.notifier = None
        self.assertEqual(hits, [])
        led = d.store.get("auto_release:commandcenter")[0]
        self.assertTrue([r for r in led["rows"] if r["phase"] == "decision"][-1]["eligible"])
        self.assertEqual(len(self.events()), 2)    # one decision note per manifest ticket
        self.assertEqual(d.store.last_seq(), before_events)        # no daemon event, so nothing for Slack to post
        self.assertEqual(snap(), before)
        self.assertTrue(all(not e[2].startswith("pipeline.") for e in self.events()))
        fake = types.SimpleNamespace(d=types.SimpleNamespace(tasks=self.ts))
        self.assertEqual(notify.Notifier._day_events(fake, 0), {})
        brief = d.briefing(now=time.time() + 1)        # the notes are stamped with the real clock: count them
        cc = next(p for p in brief["projects"] if p["key"] == "commandcenter")
        self.assertEqual((cc["merged"], cc["done"], cc["deploys"], cc["highlights"]), (0, 0, 0, []))
        self.assertFalse(any(m.get("idleSince") for m in self.pipe.compact([self.ts._id_of(k) for k in keys]).values()))

    def test_rows_and_events_hold_no_ticket_title(self):
        self.ready("commandcenter")
        self.ready("gyst")
        self.through()
        self.tick(W + 3 * 3600)
        stored = json.dumps([self.led("commandcenter"), self.led("gyst")])
        stored += json.dumps([list(e) for e in self.events()])
        self.assertNotIn(TITLE, stored)
        self.assertNotIn("Synthetic", stored)


class Api(WithDaemon):
    def test_release_state_reads_only_the_ledger_and_shows_gyst_and_commandcenter(self):
        d = self.daemon(auto_release="dry_run")
        d.store.put("auto_release:commandcenter", {"rows": [
            {"phase": "decision", "window": W, "at": W + 60, "eligible": False, "blockers": ["no manifest emailed"],
             "items": []}], "hold": None})

        def boom(*a, **k):
            raise AssertionError("GET /api/release must read the ledger only")
        with mock.patch.object(subprocess, "run", boom), mock.patch("os.readlink", boom), \
                mock.patch("os.stat", boom), mock.patch("os.open", boom), mock.patch("builtins.open", boom):
            r = d.release_state(now=W)
        a = r["autoRelease"]
        self.assertEqual((a["mode"], sorted(a["projects"])), ("dry_run", ["commandcenter", "gyst"]))
        self.assertEqual(a["projects"]["commandcenter"]["wouldRelease"]["blockers"], ["no manifest emailed"])
        self.assertIsNone(a["projects"]["gyst"]["wouldRelease"])

    def test_auto_release_is_off_in_a_daemon_by_default(self):
        d = self.daemon()
        self.assertEqual(d.release_state(now=W)["autoRelease"]["mode"], "off")


class HttpGet(ApiBase):
    """The real authenticated GET /api/release (Codex round 2): the route handler must keep its existing fields and add
    autoRelease, which a direct Daemon.release_state call cannot show."""

    def test_get_release_returns_the_existing_fields_and_autorelease_and_needs_the_token(self):
        self.daemon.store.put("auto_release:commandcenter", {"rows": [
            {"phase": "decision", "window": W, "at": W + 60, "eligible": False, "blockers": ["no manifest emailed"],
             "items": [{"key": "CC-1", "would": "hold", "reasons": []}], "manifest": False, "local": "x",
             "delivered": True}], "hold": None})
        self.assertEqual(self.client.get("/api/release", headers=HOST).status_code, 401)
        r = self.get("/api/release")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(set(body), {"window", "cutoff", "projects", "autoRelease"})
        self.assertEqual(set(body["window"]), {"weekday", "time", "tz", "next", "hours"})
        self.assertEqual(body["window"]["weekday"], 3)
        # CC-128 adds autoDeploy to commandcenter alone; the other projects keep just "live".
        self.assertTrue(all(set(v) - {"autoDeploy"} == {"live"} for v in body["projects"].values()))
        a = body["autoRelease"]
        self.assertEqual((a["mode"], a["stopped"], sorted(a["projects"])), ("off", None, ["commandcenter", "gyst"]))
        cc = a["projects"]["commandcenter"]
        self.assertEqual(cc["wouldRelease"]["blockers"], ["no manifest emailed"])
        self.assertEqual(set(cc), {"wouldRelease", "held", "unreadable"})
        self.assertIsNone(a["projects"]["gyst"]["wouldRelease"])


def _frozen_tail_rows(path):
    """CC-146: today's _tail_rows, frozen as the oracle for logs under LOG_MAX (c3)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not autorelease.stat.S_ISREG(st.st_mode):
            return []
        os.lseek(fd, max(0, st.st_size - autorelease.LOG_MAX), os.SEEK_SET)
        chunks, left = [], autorelease.LOG_MAX
        while left > 0:
            b = os.read(fd, min(65536, left))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
    except OSError:
        return []
    finally:
        os.close(fd)
    lines = b"".join(chunks).decode("utf-8", "replace").splitlines()
    if st.st_size > autorelease.LOG_MAX:
        lines = lines[1:]
    out = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = {}
        out.append(row if isinstance(row, dict) else {})
    return out


class TailRows(Base):
    """CC-146: the log reader splits on newline only and keeps a newest row longer than the 256 KB window."""

    def path(self, name="releases.jsonl", project="commandcenter"):
        return self.deploys / project / name

    def write(self, data, name="releases.jsonl", project="commandcenter"):
        p = self.path(name, project)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return p

    @staticmethod
    def line(row, **kw):
        return json.dumps(row, **kw) + "\n"

    def test_a_big_log_of_small_rows_keeps_its_newest_row(self):
        rows = "".join(self.line({"at": "2026-11-01T00:00:00Z", "result": "healthy", "n": i, "pad": "x" * 200})
                       for i in range(2500))
        self.write(rows + self.line({"at": "2026-11-05T00:00:00Z", "result": "healthy", "n": "last"}))
        self.assertGreater(self.path().stat().st_size, autorelease.LOG_MAX)
        good, bad = autorelease.release_log("commandcenter", self.deploys)
        self.assertEqual(good, autorelease.read_time("2026-11-05T00:00:00Z"))
        self.assertIsNone(bad)

    def test_a_newest_row_longer_than_the_window_is_read_whole(self):
        self.write(self.line({"at": "2026-11-01T00:00:00Z", "result": "failed"})
                   + self.line({"at": "2026-11-02T00:00:00Z", "result": "failed"})
                   + self.line({"at": "2026-11-03T00:00:00Z", "result": "healthy", "note": "n" * 300_000}))
        rows = autorelease._tail_rows(self.path())
        # Only the newest row is read back (bounded); older rows beyond the window stay unread, as today.
        self.assertEqual([r["at"] for r in rows], ["2026-11-03T00:00:00Z"])
        good, bad = autorelease.release_log("commandcenter", self.deploys)
        self.assertEqual((good, bad), (autorelease.read_time("2026-11-03T00:00:00Z"), None))

    def test_a_window_that_starts_on_a_line_start_keeps_that_line(self):
        lines = []
        for i in range(1030):
            row = {"at": "2026-11-01T00:00:00Z", "result": "healthy", "n": i, "pad": ""}
            row["pad"] = "x" * (255 - len(json.dumps(row)))
            lines.append(self.line(row))
        self.assertTrue(all(len(x) == 256 for x in lines))
        self.write("".join(lines))
        rows = autorelease._tail_rows(self.path())
        self.assertEqual(len(rows), 1024)
        self.assertEqual([r["n"] for r in rows], list(range(6, 1030)))

    def test_a_newest_row_over_the_cap_reads_as_no_rows_within_the_byte_bound(self):
        self.write(self.line({"at": "2026-11-01T00:00:00Z", "result": "failed"})
                   + self.line({"at": "x", "pad": "p" * (autorelease.LOG_MAX + autorelease.ROW_MAX)}))
        total = [0]
        real_read, real_pread = os.read, os.pread

        def read(fd, n):
            b = real_read(fd, n)
            total[0] += len(b)
            return b

        def pread(fd, n, off):
            b = real_pread(fd, n, off)
            total[0] += len(b)
            return b

        with mock.patch.object(os, "read", read), mock.patch.object(os, "pread", pread):
            self.assertEqual(autorelease._tail_rows(self.path()), [])
        self.assertLessEqual(total[0], autorelease.LOG_MAX + autorelease.ROW_MAX)

    def _sized_row_log(self, size, ending=b"\n"):
        """An older row, then a newest row of exactly `size` bytes including its line ending."""
        row = b'{"p":"' + b"x" * (size - 6 - 2 - len(ending)) + b'"}' + ending
        self.assertEqual(len(row), size)
        return self.write(b'{"o":1}\n' + row)

    def _bytes_read(self, path):
        total = [0]
        real_read, real_pread = os.read, os.pread

        def read(fd, n):
            b = real_read(fd, n)
            total[0] += len(b)
            return b

        def pread(fd, n, off):
            b = real_pread(fd, n, off)
            total[0] += len(b)
            return b

        with mock.patch.object(os, "read", read), mock.patch.object(os, "pread", pread):
            rows = autorelease._tail_rows(path)
        return rows, total[0]

    def test_the_256_kb_window_edge_keeps_only_the_newest_row(self):
        # CC-146 option A: the window is LOG_MAX (262144). A newest row of LOG_MAX-1, LOG_MAX or LOG_MAX+1 bytes
        # is returned whole and the older row before it is not (a window cut inside it is dropped).
        self.assertEqual(autorelease.LOG_MAX, 262144)
        for size in (autorelease.LOG_MAX - 1, autorelease.LOG_MAX, autorelease.LOG_MAX + 1):
            with self.subTest(size=size):
                rows = autorelease._tail_rows(self._sized_row_log(size))
                self.assertEqual(len(rows), 1)
                self.assertIn("p", rows[0])

    def test_the_newest_row_limit_is_1310718_bytes_and_memory_stays_bounded(self):
        # CC-146 option A: the code reads a newest row back while the window plus ROW_MAX bytes allow it, so the
        # limit is LOG_MAX + ROW_MAX - 2 = 1,310,718 bytes with its newline; one byte more reads as no rows.
        limit = autorelease.LOG_MAX + autorelease.ROW_MAX - 2
        self.assertEqual(limit, 1310718)
        rows, total = self._bytes_read(self._sized_row_log(limit))
        self.assertEqual(len(rows), 1)
        self.assertIn("p", rows[0])
        self.assertLessEqual(total, autorelease.LOG_MAX + autorelease.ROW_MAX)
        rows, total = self._bytes_read(self._sized_row_log(limit + 1))
        self.assertEqual(rows, [])
        self.assertLessEqual(total, autorelease.LOG_MAX + autorelease.ROW_MAX)

    def test_the_only_row_limit_is_1310719_bytes_and_memory_stays_bounded(self):
        # CC-146 (found by review): when the newest row is the only row there is no older row for the probe byte
        # to land in, so the read-back runs to the file start and the cap is ROW_MAX - 1 bytes before the window:
        # a file of LOG_MAX + ROW_MAX - 1 = 1,310,719 bytes (the row with its newline, if any) is read whole; one
        # byte more reads as no rows.
        limit = autorelease.LOG_MAX + autorelease.ROW_MAX - 1
        self.assertEqual(limit, 1310719)
        for ending in (b"\n", b""):
            with self.subTest(ending=ending):
                row = b'{"p":"' + b"x" * (limit - 8 - len(ending)) + b'"}' + ending
                self.assertEqual(len(row), limit)
                rows, total = self._bytes_read(self.write(row))
                self.assertEqual(len(rows), 1)
                self.assertIn("p", rows[0])
                self.assertLessEqual(total, autorelease.LOG_MAX + autorelease.ROW_MAX)
                longer = b'{"p":"' + b"x" * (limit + 1 - 8 - len(ending)) + b'"}' + ending
                rows, total = self._bytes_read(self.write(longer))
                self.assertEqual(rows, [])
                self.assertLessEqual(total, autorelease.LOG_MAX + autorelease.ROW_MAX)

    def test_a_crlf_row_is_one_row_and_a_big_crlf_log_keeps_its_newest_row(self):
        # CRLF ends a row like a newline; json.loads takes the trailing CR. Also across the window start.
        old = b'{"at": "2026-11-01T00:00:00Z", "result": "failed"}\r\n'
        new = b'{"at": "2026-11-02T00:00:00Z", "result": "healthy"}\r\n'
        rows = autorelease._tail_rows(self.write(old + new))
        self.assertEqual([r["result"] for r in rows], ["failed", "healthy"])
        pad = b'{"at": "2026-11-01T00:00:00Z", "result": "failed", "p": "' + b"x" * 200 + b'"}\r\n'
        rows = autorelease._tail_rows(self.write(pad * 2500 + new))
        self.assertEqual(rows[-1]["at"], "2026-11-02T00:00:00Z")
        self.assertTrue(all(r.get("result") for r in rows))

    def test_a_row_with_a_unicode_line_separator_is_one_row(self):
        for ch in ("\u2028", "\u2029", "\u0085"):
            with self.subTest(sep=hex(ord(ch))):
                self.write(self.line({"at": "2026-11-10T00:00:00Z", "result": "pass", "note": "a" + ch + "b"},
                                     ensure_ascii=False), "rehearsals.jsonl")
                self.write(self.line({"at": "2026-11-10T00:00:00Z", "result": "healthy", "note": "a" + ch + "b"},
                                     ensure_ascii=False))
                self.assertEqual(len(autorelease._tail_rows(self.path("rehearsals.jsonl"))), 1)
                self.assertEqual(autorelease.rehearsal("commandcenter", self.deploys), "pass")
                self.assertEqual(autorelease.release_log("commandcenter", self.deploys),
                                 (autorelease.read_time("2026-11-10T00:00:00Z"), None))

    def test_a_healthy_row_with_a_separator_sets_no_hold(self):
        self.ready()
        with open(self.path(), "ab") as f:
            f.write(self.line({"at": "2026-11-02T00:00:00Z", "result": "healthy", "note": "a\u2028b"},
                              ensure_ascii=False).encode("utf-8"))
        self.through()
        self.assertNotIn(HELD, self.decision()["blockers"])

    def test_a_newest_row_across_the_window_start_with_multibyte_text_is_whole(self):
        for pad in (0, 1, 2):
            with self.subTest(pad=pad):
                self.write(self.line({"at": "2026-11-01T00:00:00Z", "result": "failed", "p": "p" * pad})
                           + self.line({"at": "2026-11-03T00:00:00Z", "result": "healthy", "note": "\u2028" * 150_000},
                                       ensure_ascii=False))
                rows = autorelease._tail_rows(self.path())
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[-1]["note"], "\u2028" * 150_000)

    def test_a_short_read_back_ends_with_no_rows(self):
        self.write(self.line({"at": "2026-11-01T00:00:00Z", "result": "failed"})
                   + self.line({"at": "2026-11-03T00:00:00Z", "result": "healthy", "note": "n" * 300_000}))
        real = os.pread
        calls = []

        def pread(fd, n, off):
            calls.append(n)
            return real(fd, n, off) if n == 1 else b""

        with mock.patch.object(os, "pread", pread):
            self.assertEqual(autorelease._tail_rows(self.path()), [])
        self.assertLessEqual(len(calls), 2)

    def test_a_cut_newest_row_with_no_newline_reads_as_failed(self):
        whole = json.dumps({"at": "2026-11-03T00:00:00Z", "result": "pass", "note": "n" * 300_000})
        self.write(self.line({"at": "2026-11-01T00:00:00Z", "result": "pass"}) + whole[:-2], "rehearsals.jsonl")
        self.write(self.line({"at": "2026-11-01T00:00:00Z", "result": "healthy"}) + whole[:-2])
        self.assertEqual(autorelease.rehearsal("commandcenter", self.deploys), "fail")
        good, bad = autorelease.release_log("commandcenter", self.deploys)
        self.assertIsNone(good)
        self.assertIsNotNone(bad)

    def test_logs_under_the_window_read_as_before(self):
        cases = {
            "normal": self.line({"at": "2026-11-01T00:00:00Z", "result": "healthy"}) * 3,
            "blank lines": "\n\n" + self.line({"at": "2026-11-01T00:00:00Z", "result": "healthy"}) + "   \n\n",
            "not json": "not json\n" + self.line({"at": "2026-11-01T00:00:00Z", "result": "healthy"}),
            "non object": "[1, 2]\n42\n" + self.line({"at": "2026-11-01T00:00:00Z", "result": "healthy"}),
            "crlf": '{"at": "2026-11-01T00:00:00Z", "result": "healthy"}\r\n{"result": "failed"}\r\n',
            "invalid utf8": b'{"at": "2026-11-01T00:00:00Z", "result": "healthy", "n": "\xff\xfe"}\n',
            "partial last line": self.line({"at": "2026-11-01T00:00:00Z", "result": "healthy"}) + '{"at": "2026',
        }
        for name, data in cases.items():
            with self.subTest(case=name):
                p = self.write(data)
                self.assertEqual(autorelease._tail_rows(p), _frozen_tail_rows(p))
                self.write(data, "rehearsals.jsonl")
                f = {"K-1": {"status": "VERIFYING", "env": "live", "requested": True, "result": None, "urgent": False,
                             "verified": True, "heldUntil": None}}

                def decide():
                    good, bad = autorelease.release_log("commandcenter", self.deploys)
                    facts = {"capabilities": GOOD_CAPS, "rehearsal": autorelease.rehearsal("commandcenter", self.deploys),
                             "health": good is not None, "held": bad is not None}
                    return good, bad, eligibility("commandcenter", ["K-1"], f, facts)

                # A failed row with no readable time counts as "now", so hold the clock still for the comparison.
                with mock.patch.object(autorelease.time, "time", return_value=1798000000.0):
                    new = decide()
                    with mock.patch.object(autorelease, "_tail_rows", _frozen_tail_rows):
                        self.assertEqual(new, decide())


if __name__ == "__main__":
    unittest.main()
