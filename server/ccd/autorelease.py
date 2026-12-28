"""Automatic release, slice 1: the dry run (CC-081; docs/adr/0011-automatic-release.md, proposed).

At each weekly release window it RECORDS, for GYST and Command Center only, what an automatic release would ship (the
emailed manifest of CC-078) and whether it would be eligible and why not. It records no deploy outcome: that is
slice 2. That is all it does. It checks no commit: the release target (a sha captured with the digest) and the check
that the shipped range carries only manifest tickets come with slice 2, once the digest carries a sha (question 255). It deploys, restarts, approves, rolls back and changes no gate or status, ever: the
release stays Jay's Go Live press (README "No dangerous endpoints", ADR 0006). The real release is slices 2-3, each
Jay's own decision (question 230).

Switch (c8): config.json `auto_release`, read once at start. Only the exact string "dry_run" turns it on; unset,
"off", "on", true and anything else read as off and write nothing. While the stop file
<CCD_STATE_DIR>/auto-release.stop exists, or cannot be checked, it writes nothing either.

Ledger: ccd.db kv `auto_release:<project>` = {rows: newest first, hold}. A row is the one `decision` of one
window. Rows and the `release.dry_run` ticket events hold ticket keys, fixed reason phrases and timestamps only:
never a commit subject, a ticket title or who deployed (GYST holds health data). A failed-release hold has no clear in this slice: Jay's clear comes with slice 3.

All of a tick's work (files and both databases) runs in one worker thread on its own SQLite connections, with a
busy timeout, and the loop waits for it at most TICK_DEADLINE: a locked database or a stuck read never stalls ccd
(Codex review of CC-081, finding 8).
"""
import asyncio
import calendar
import datetime
import json
import logging
import math
import os
import re
import sqlite3
import stat
import time
import zoneinfo
from pathlib import Path

from . import registry
from . import release as release_mod
from .config import LEGACY, STATE_DIR

log = logging.getLogger("ccd")

# c1: the only projects the dry run looks at. SamVision and MFE keep their client-impact and migration checks
# (policy/projects/*.toml release_window), so they never get a row, whatever the facts.
ALLOWED = ("gyst", "commandcenter")

OFF, DRY_RUN = "off", "dry_run"
STOP_FILE = Path(os.environ.get("CCD_AUTO_RELEASE_STOP", STATE_DIR / "auto-release.stop"))
# Where CC-063's release log and the slice-2 rehearsal log live: <dir>/<project>/{releases,rehearsals}.jsonl.
DEPLOYS_DIR = Path(os.environ.get("CCD_DEPLOYS_DIR", LEGACY / "deploys"))

KIND = "release.dry_run"        # deliberately not pipeline.*: nothing that counts pipeline steps may read it as one
LEDGER_MAX = 12                 # 12 windows, one decision each
DB_TIMEOUT = 2.0                # s a worker statement waits for another writer before the tick gives up
TICK_DEADLINE = 30.0            # s the event loop waits for one tick's worker
LOG_MAX = 256 * 1024            # bytes read from the end of a jsonl log
ROW_MAX = 1024 * 1024           # CC-146: most a newest row longer than LOG_MAX may be read back (probe byte included)
WINDOW_S = release_mod.WINDOW_HOURS * 3600

HELD = "last release failed: held until Jay clears it"


def mode_of(cfg):
    """`dry_run` only for exactly that string (security review condition 1); everything else is off and logged."""
    v = (cfg or {}).get("auto_release", OFF)
    if type(v) is str and v == DRY_RUN:
        return DRY_RUN
    if not (type(v) is str and v == OFF):
        log.warning(json.dumps({"msg": "config auto_release is not \"off\" or \"dry_run\"; read as off",
                                "type": type(v).__name__}))
    return OFF


def same_release(a, b):
    """Two window starts belong to one release when they are less than a window apart: a window Jay moves within
    the release is the same release (the CC-078 digest dedup uses the same rule), one moved to another day is not."""
    return abs(a - b) < WINDOW_S


def older_than_newest(rows, window):
    """True when a decision already recorded is for a later release than `window`. Judged by the window the decision
    is for, never by when it was written (`at`): a replayed or restarted tick writes a new `at` for an old window.
    The newest row survives the 12-row retention, so a window that was evicted is still refused (CC-081 round 5)."""
    return any(r.get("phase") == "decision" and isinstance(r.get("window"), (int, float))
               and r["window"] > window and not same_release(r["window"], window)
               for r in rows if isinstance(r, dict))


def stopped(path):
    """The stop path holds anything, or its state cannot be told. Only "no such file" counts as absent: Path.exists
    swallows permission and I/O errors as False, which would fail open (Codex finding 2). lstat, not stat: a symlink
    is itself an entry, so a dangling one still stops the dry run (CC-081 round 5, c8). The one check every caller uses."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


# ----- reading files (worker thread; never raise) -----

def _tail_rows(path):
    """The JSON object rows of a jsonl file (its last LOG_MAX bytes), in file order; a line that is not one is {}.
    Missing, or not a regular file, = []. Opened non-blocking and checked before reading, so a FIFO or device put
    there cannot hang the worker.
    CC-146: rows split on "\\n" only. str.splitlines also splits on U+2028, U+2029, U+0085, CR, VT, FF and the
    FS/GS/RS controls, which cut a healthy row holding one of them into two {} rows (read as failed). The first line
    is dropped only when the window really starts inside it (the byte before it is not "\\n"); if that cut line is
    the newest row (longer than the window), it is read back to its start, at most ROW_MAX bytes in all, else []."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        start = max(0, st.st_size - LOG_MAX)
        # The probe byte counts toward the ROW_MAX cap.
        cut = start > 0 and os.pread(fd, 1, start - 1) != b"\n"
        os.lseek(fd, start, os.SEEK_SET)
        chunks, left = [], LOG_MAX
        while left > 0:
            b = os.read(fd, min(65536, left))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        parts = b"".join(chunks).split(b"\n")
        if cut:
            if any(p.strip() for p in parts[1:]):
                parts = parts[1:]       # the first line was cut; newer rows follow
            else:
                head, pos, budget = b"", start, ROW_MAX - 1
                while True:
                    if pos == 0:
                        break           # the row starts at the file start
                    if budget <= 0:
                        return []       # longer than ROW_MAX: no rows, as before
                    n = min(65536, pos, budget)
                    b = os.pread(fd, n, pos - n)
                    if len(b) != n:
                        return []       # file shrank under us: never loop on a short read
                    budget -= n
                    pos -= n
                    i = b.rfind(b"\n")
                    if i >= 0:
                        head = b[i + 1:] + head
                        break
                    head = b + head
                parts = [head + parts[0]] + parts[1:]
    except OSError:
        return []
    finally:
        os.close(fd)
    out = []
    for line in parts:
        line = line.decode("utf-8", "replace")
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = {}
        out.append(row if isinstance(row, dict) else {})
    return out


TIME_MIN = 1704067200.0        # 2024-01-01Z: before CC-063's first release log, so earlier is not a real release time
TIME_SKEW = 300.0              # a clock a few minutes ahead is still "now"; more is a forged or broken time
TIME_TEXT = "%Y-%m-%dT%H:%M:%SZ"


def read_time(x, now=None):
    """THE one check for every time that reaches the dry run: a log row's `at`, a ticket's deployedAt, a saved hold.
    Unix seconds, or None when x is not a real time: expected types only (a number or CC-063's text, never a bool,
    list or other), finite, not before TIME_MIN, not more than TIME_SKEW ahead of now. json.loads turns 1e999 into
    infinity, a pre-1970 text time is negative seconds, and a far-future one outranks every real failure: each is
    unreadable, and the callers fail closed on unreadable (a failure counts as now, a healthy time is ignored), so an
    unreadable value can never hide a failure or show health (CC-081 reviews: 1e999 in the hold broke GET
    /api/release; a year-9999 healthy row hid every failure)."""
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        try:
            x = float(x)
        except OverflowError:       # an int too big for a float
            return None
    elif isinstance(x, str):
        try:
            x = float(calendar.timegm(time.strptime(x, TIME_TEXT)))
        except (ValueError, OverflowError):
            return None
    else:
        return None
    now = time.time() if now is None else now
    return x if math.isfinite(x) and TIME_MIN <= x <= now + TIME_SKEW else None


def _when(row):
    """A row's time as unix seconds (see read_time); None when it has none that is readable."""
    return read_time(row.get("at"))


def release_log(project, base=None):
    """(last healthy, last failed or inconclusive) from CC-063's releases.jsonl, as unix times or None. No healthy
    row (the file absent included) is "no health check recorded", a blocker, never healthy. A failed row with no
    readable time counts as failing now (fail closed)."""
    good = bad = None
    for row in _tail_rows(Path(base or DEPLOYS_DIR) / project / "releases.jsonl"):
        at = _when(row)
        if row.get("result") == "healthy" and at is not None:
            good = at if good is None else max(good, at)
        elif row.get("result") != "healthy":
            at = time.time() if at is None else at
            bad = at if bad is None else max(bad, at)
    return good, bad


def rehearsal(project, base=None):
    """The newest rehearsal row's result ("pass", anything else), or None when none is recorded (c3: absent is a
    blocker, never assumed)."""
    rows = _tail_rows(Path(base or DEPLOYS_DIR) / project / "rehearsals.jsonl")
    if not rows:
        return None
    return "pass" if rows[-1].get("result") == "pass" else "fail"


# ----- deciding (pure) -----

def item_reasons(f, pulled):
    """Why one manifest ticket would not release in the window that is open now ([] = it would). Release facts
    only: no merge readiness (c4)."""
    if pulled:
        return ["pulled from the release"]
    if f is None:
        return ["ticket not found"]
    if f["status"] != "VERIFYING":
        return ["not merged and verifying"]
    if f["env"] != "live" or not f["requested"]:
        return ["no live deploy requested"]
    if f["result"]:
        return ["already deployed"]
    out = []
    if f["urgent"]:
        out.append("urgent deploy has no window")
    if not f["verified"]:
        out.append("verification has not passed")
    if f["heldUntil"]:
        out.append("waits for a later window")
    return out


def eligibility(project, manifest, facts, p):
    """{eligible, blockers, items: [{key, would, reasons}]} for one window. `manifest` is the digest's scheduled keys
    (None: no manifest emailed); `facts` Pipeline.release_facts items; `p` the project facts: capabilities,
    rehearsal, health (a healthy release recorded), held, invalid (manifest keys outside the project) and pulled
    keys."""
    blockers = []
    if project not in ALLOWED:
        blockers.append("not on the automatic release list")
    if manifest is None:
        blockers.append("no manifest emailed")
    elif not manifest:
        blockers.append("nothing scheduled")
    if p.get("invalid"):
        blockers.append("manifest names a ticket outside the project")
    caps = p.get("capabilities") or {}
    if caps.get("health_checks") is not True:
        blockers.append("health checks not configured")
    if caps.get("auto_rollback") is not True:
        blockers.append("rollback not configured")
    if p.get("rehearsal") is None:
        blockers.append("no rehearsal recorded")
    elif p["rehearsal"] != "pass":
        blockers.append("last rehearsal failed")
    if not p.get("health"):
        blockers.append("no health check recorded")
    if p.get("held"):
        blockers.append(HELD)
    pulled = set(p.get("pulled") or ())
    reasons = {}
    for key in manifest or ():
        r = item_reasons(facts.get(key), key in pulled)
        reasons[key] = r
    blockers = list(dict.fromkeys(blockers))
    items = [{"key": k, "would": "hold" if r or blockers else "release", "reasons": r} for k, r in reasons.items()]
    return {"eligible": not blockers and any(i["would"] == "release" for i in items), "blockers": blockers,
            "items": items}


def _note(row, item):
    """The fixed text of one ticket's note, rebuilt the same way on every delivery attempt. It speaks of this manifest
    ticket only: other changes riding along in main are unchecked in this slice (Codex finding 5)."""
    if item["would"] == "release":
        return f"manifest ticket eligible to release in {row['local']}; other changes in main are unchecked"
    return f"manifest ticket would hold: {'; '.join(item['reasons'] + row['blockers'])}"


# ----- the dry run -----

def _connect(path):
    db = sqlite3.connect(str(path), timeout=DB_TIMEOUT, isolation_level=None, check_same_thread=False)
    db.execute(f"PRAGMA busy_timeout={int(DB_TIMEOUT * 1000)}")
    return db


class AutoRelease:
    """Owned by the daemon. `tick(known)` is awaited from its periodic loop and runs `run()` in a worker thread;
    `public()` serves GET /api/release from the kv ledger alone (no file IO)."""

    def __init__(self, store, pipeline, releases, policy, *, mode=OFF, stop_file=None, deploys_dir=None, pulls=None):
        self.store, self.pipeline, self.releases, self.policy = store, pipeline, releases, policy
        self.mode = mode
        self.stop_file = Path(stop_file or STOP_FILE)
        self.deploys_dir = Path(deploys_dir or DEPLOYS_DIR)
        # CC-088 (sent corrections and pulls) has no source yet: until it lands nothing is pulled.
        self.pulls = pulls or (lambda project, window: set())
        self.stopped = None         # the stop file as the last tick saw it (GET reports it without a stat)
        self._busy = False

    def on(self):
        """Whether the dry run may write now: exactly dry_run and no stop file. Checked before every write."""
        self.stopped = stopped(self.stop_file)
        return self.mode == DRY_RUN and not self.stopped

    async def tick(self, known=ALLOWED, now=None):
        """One tick, off the event loop. A worker still running from an earlier tick (past the deadline) means this
        one is skipped, never a second worker."""
        if self.mode != DRY_RUN or self._busy:
            return
        self._busy = True
        fut = asyncio.ensure_future(asyncio.to_thread(self.run, list(known), now))
        fut.add_done_callback(self._done)
        try:
            await asyncio.wait_for(asyncio.shield(fut), TICK_DEADLINE)
        except TimeoutError:
            log.warning(json.dumps({"msg": "auto-release tick past its deadline; it finishes in the background"}))

    def _done(self, fut):
        self._busy = False
        if not fut.cancelled() and fut.exception() is not None:
            log.warning(json.dumps({"msg": "auto-release tick failed", "error": type(fut.exception()).__name__}))

    def run(self, known=ALLOWED, now=None):
        """The whole tick, blocking: meant for a worker thread. Its own connections, closed at the end."""
        if not self.on():
            return
        now = time.time() if now is None else now
        kv, tdb = _connect(self.store.path), _connect(self.pipeline.ts.path)
        try:
            for p in ALLOWED:
                if p not in known or registry.paused(p) or not self.releases.live(p):
                    continue            # a paused or not-live project gets no row
                try:
                    self._project(kv, tdb, p, now)
                except Exception as e:  # noqa: BLE001 — one project's failure must not stop the other, or ccd
                    log.warning(json.dumps({"msg": "auto-release dry run failed", "project": p,
                                            "error": type(e).__name__}))
        finally:
            kv.close()
            tdb.close()

    # ----- ledger -----

    @staticmethod
    def _kv(db, key, default=None):
        row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        try:
            return json.loads(row[0]) if row else default
        except (ValueError, TypeError):     # a saved value that is not JSON reads as absent, never raises
            return default

    @staticmethod
    def _clean(v):
        """(v with every non-finite number replaced by None, whether any was). The whole stored structure, at any
        depth, so a NaN or infinity in a row's at, items or blockers cannot reach the JSON encoder (CC-081 review)."""
        if isinstance(v, float):
            return (v, False) if math.isfinite(v) else (None, True)
        if isinstance(v, dict):
            pairs = {k: AutoRelease._clean(x) for k, x in v.items()}
            return {k: a for k, (a, _) in pairs.items()}, any(c for _, c in pairs.values())
        if isinstance(v, list):
            items = [AutoRelease._clean(x) for x in v]
            return [a for a, _ in items], any(c for _, c in items)
        return v, False

    def ledger(self, project, db=None):
        """The saved ledger with every value checked on the way out, and never raising (GET /api/release always
        answers). A ledger that cannot be read (not JSON, not an object, rows or hold of the wrong shape) is not
        "nothing held": it reads as held with unknown times and `unreadable` True, so a healthy log line cannot
        replace a hold that was saved (CC-081 review). A decision row needs a readable window to count."""
        row = (db or self.store.db).execute("SELECT value FROM kv WHERE key=?", (f"auto_release:{project}",)).fetchone()
        bad = False
        try:
            led = json.loads(row[0]) if row else {}
        except (ValueError, TypeError):
            led, bad = {}, True
        if not isinstance(led, dict):
            led, bad = {}, True
        rows = led.get("rows")
        if rows is None:
            rows = []
        elif not isinstance(rows, list):
            rows, bad = [], True
        kept = [r for r in rows if isinstance(r, dict) and isinstance(r.get("phase"), str)
                and (r["phase"] != "decision" or read_time(r.get("window"), now=float("inf")) is not None)]
        if len(kept) != len(rows):      # a stored row the filter drops is unreadable, not absent: never write over it
            bad = True
        rows = kept
        rows, cleaned = self._clean(rows)
        bad = bad or cleaned
        hold = led.get("hold")
        if hold is not None:        # any saved hold stays a hold, carrying only readable times
            if not isinstance(hold, dict):
                hold, bad = {}, True
            hold = {"since": read_time(hold.get("since")), "at": read_time(hold.get("at"))}
        if bad:     # held, and says why: an object, never null with a flag on the side
            hold = {**(hold or {"since": None, "at": None}), "unreadable": True, "reason": "unreadable"}
        return {"rows": rows, "hold": hold, "unreadable": bad}

    def _save(self, db, project, led, window=None):
        """True when written. The stop file is checked once the write lock is held, immediately before the write, and
        again right after it: a file that appears during the write undoes the row instead of leaving it saved
        (Codex round 2, c8; round 3 finding 1). With `window`, the stored ledger is read inside the same transaction
        and the save is refused when it already holds a decision for that release: one decision per project and
        window, whatever an older replay or a restart did before (finding 4)."""
        led["rows"] = led["rows"][:LEDGER_MAX]
        db.execute("BEGIN IMMEDIATE")
        try:
            if not self.on():
                db.execute("ROLLBACK")
                return False
            if window is not None:
                row = db.execute("SELECT value FROM kv WHERE key=?", (f"auto_release:{project}",)).fetchone()
                stored = json.loads(row[0]) if row else {}
                srows = stored.get("rows") or []
                if older_than_newest(srows, window) or any(
                        r.get("phase") == "decision" and same_release(r["window"], window)
                        for r in srows if isinstance(r, dict)):
                    db.execute("ROLLBACK")
                    return False
            db.execute("INSERT INTO kv(key, value, at) VALUES (?,?,?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value, at=excluded.at",
                       (f"auto_release:{project}", json.dumps({"rows": led["rows"], "hold": led["hold"]}), time.time()))
            if not self.on():
                db.execute("ROLLBACK")
                return False
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return True

    # ----- one project -----

    def _project(self, kv, tdb, p, now):
        led = self.ledger(p, kv)
        if led["unreadable"]:
            return          # never write over a ledger that cannot be read: it stays held and unreadable
        facts = self.pipeline.release_facts(p, [], now, db=tdb)
        good, bad = release_log(p, self.deploys_dir)
        # A refused save (the stop file appeared) ends the project's tick: nothing downstream may act on a row that
        # was not committed (Codex round 3, finding 1).
        if self._hold(kv, p, led, good, bad, facts, now) is False or self._decide(kv, tdb, p, led, good, now) is False:
            return
        self._deliver(kv, tdb, p, led)

    def _hold(self, kv, p, led, good, bad, facts, now):
        """c6: a failed or inconclusive release (CC-063's log, or a ticket's live deploy recorded fail) newer than the
        last pass holds the project. Sticky: deleting the log or appending a healthy line (both agent-writable)
        changes nothing. No clear in this slice: Jay's clear is slice 3 (Codex finding 1)."""
        if led["hold"]:
            return
        # facts come from ticket_work JSON, which can hold the same bad numbers as the log: an unreadable pass is
        # ignored, an unreadable fail counts as failing now (release_facts already does that; this keeps the rule
        # in one place for anything else that reaches here)
        last_good = max([t for t in map(read_time, (good, facts["lastPass"])) if t is not None], default=None)
        last_bad = max([t for t in ((bad if bad is None else read_time(bad) or time.time()),
                                    (facts["lastFail"] if facts["lastFail"] is None
                                     else read_time(facts["lastFail"]) or time.time())) if t is not None],
                       default=None)
        if last_bad is None or (last_good is not None and last_good >= last_bad) or not self.on():
            return
        led["hold"] = {"since": last_bad, "at": now}
        return self._save(kv, p, led)   # False: a stop file appeared meanwhile; the next tick starts over

    def _manifest(self, kv, p, window):
        """(keys, invalid count) of the delivered digest for this release, or (None, 0, None): no manifest
        emailed (no row, a failed send, or one that may not have gone out). Keys are this project's own shape only;
        anything else is counted, never stored (Codex finding 6)."""
        rows = self._kv(kv, f"release_mail:{p}", [])
        row = next((r for r in rows if isinstance(r, dict) and isinstance(r.get("window"), (int, float))
                    and same_release(r["window"], window)), None) if isinstance(rows, list) else None
        if not row or row.get("state") != "delivered" or row.get("uncertain"):
            return None, 0
        shape = re.compile(rf"^{re.escape(registry.prefix_of(p))}-[0-9]{{1,6}}$")
        listed = (row.get("listed") or {}).get("scheduled") or []
        keys = list(dict.fromkeys(k for k in listed if isinstance(k, str) and shape.match(k)))
        return keys, sum(1 for k in listed if not (isinstance(k, str) and shape.match(k)))

    def _decide(self, kv, tdb, p, led, good, now):
        start, _cut = release_mod.next_window(self.releases.window, now)
        if any(r["phase"] == "decision" and same_release(r["window"], start) for r in led["rows"]):
            return              # c7: once per release, across restarts, replays and a window moved within the release
        if older_than_newest(led["rows"], start):
            return              # a replay of a window older than the newest recorded: nothing recorded
        if not (start <= now < start + WINDOW_S):
            return
        manifest, invalid = self._manifest(kv, p, start)
        facts = self.pipeline.release_facts(p, manifest or [], now, db=tdb)
        prof = self.policy.profile(p) if self.policy is not None else None
        result = eligibility(p, manifest, facts["items"], {
            "capabilities": (prof or {}).get("capabilities") or {}, "rehearsal": rehearsal(p, self.deploys_dir),
            "health": good is not None, "held": bool(led["hold"]), "invalid": invalid,
            "pulled": self.pulls(p, start)})
        if not self.on():
            return
        led["rows"].insert(0, dict(result, phase="decision", window=start, at=now, manifest=manifest is not None,
                                   local=self._local(start), delivered=False))
        return self._save(kv, p, led, window=start)

    def _deliver(self, kv, tdb, p, led):
        """The ticket notes of every row not yet marked delivered. The row is committed first and each note is
        written at most once (Pipeline.release_dry_run checks), so a crash or a failed insert anywhere is finished
        by a later tick, never duplicated (Codex finding 9)."""
        for row in led["rows"]:
            if row.get("delivered") or row["phase"] != "decision":
                continue
            for it in row["items"]:
                if not self.on():
                    return
                if self.pipeline.release_dry_run(
                        tdb, p, it["key"], _note(row, it),
                        {"window": row["window"], "phase": "decision", "would": it["would"]},
                        guard=self.on) is None:
                    return              # the stop file appeared while the write lock was awaited: nothing written
            row["delivered"] = True
            if not self._save(kv, p, led):
                return

    def _local(self, ts):
        tz = zoneinfo.ZoneInfo(self.releases.window.get("tz") or release_mod.DEFAULT_WINDOW["tz"])
        return datetime.datetime.fromtimestamp(ts, tz).strftime("%a %Y-%m-%d %H:%M %Z")

    # ----- reading -----

    def public(self, projects):
        """GET /api/release autoRelease: the newest decision as `wouldRelease` (a dry-run record, never a go) and the
        hold, from the kv ledger only."""
        out = {"mode": self.mode, "stopped": self.stopped, "projects": {}}
        for p in ALLOWED:
            if p not in projects:
                continue
            try:
                led = self.ledger(p)
                dec = next((r for r in led["rows"] if r["phase"] == "decision"), None)
                body = {"wouldRelease": {k: dec.get(k) for k in ("window", "at", "eligible", "blockers", "items")}
                        if dec and not led["unreadable"] else None,
                        "held": led["hold"], "unreadable": led["unreadable"]}
                json.dumps(body, allow_nan=False)   # a NaN in a stored row falls to the except, not to a 500
                out["projects"][p] = body
            except Exception as e:  # noqa: BLE001 — a bad saved value must not 500 the whole release page
                log.warning(json.dumps({"msg": "auto-release ledger unreadable", "project": p,
                                        "error": type(e).__name__}))
                # "can't confirm", never "nothing held": held with unknown times, unreadable True
                out["projects"][p] = {"wouldRelease": None, "unreadable": True,
                                      "held": {"since": None, "at": None, "unreadable": True, "reason": "unreadable"}}
        return out
