"""CC-140: release receipts. Which Command Center ticket first shipped in which healthy Go Live build.

releases.jsonl (written by release_check.py after go-live restarts ccd) is the only source of what was released; git
says what each build contained. This module reads both and decides, with no write of its own, which (ticket, merge
sha) pairs are owed a receipt. Writing is pipeline.live_release; it never changes releases.jsonl, go-live.sh or the
checker, and never touches a ticket's deploy state (which resets on replan/rework and means "deploy in progress").

Rules (plan r2, D1-D4):
  * Baseline B0 is the `from` of the first complete line whose `from` is a readable commit. Merges B0 contains are
    older than the log and are never credited (a backfill, not a cutover, so the log head is the origin).
  * A line is ACCEPTED on its own facts plus git: complete JSON, result healthy, 40-hex readable from/to, a web name
    `<stamp>-<prefix of to>` (no -dirty), a UTC `at`, and a forward install (from is an ancestor of to, or equal).
    A rollback (backward or divergent), a failed run and a partial line are never accepted, so they credit nothing.
  * A merge gets the EARLIEST accepted line (file order) whose `to` contains it, recomputed every pass, so late
    merge metadata still gets the first build and a rollback needs no baseline reset.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field

HEX40 = re.compile(r"^[0-9a-f]{40}$")
WEB = re.compile(r"^\d{8}T\d{6}Z-([0-9a-f]{7,40})$")
UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
GIT_TIMEOUT = 30


@dataclass
class Credit:
    key: str
    sha: str
    build: str
    at: str
    to: str


@dataclass
class Result:
    credits: list = field(default_factory=list)
    diag: str = ""
    retry: bool = False     # a commit was unreadable: ask again on a later pass instead of marking this one done


class Git:
    """The few read-only git questions asked, cached for one pass. Only validated 40-hex shas reach git, so a log
    line can never smuggle an option into a command."""

    def __init__(self, repo):
        self.repo = str(repo)
        self._has, self._set = {}, {}

    def _run(self, *args):
        """The finished process, or None when git could not answer (timeout, cannot start)."""
        try:
            return subprocess.run(["git", "-C", self.repo, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            return None

    def has(self, sha):
        """True/False, or None when git could not answer: a timeout is not "commit missing" (CC-140 CTO finding)."""
        if sha not in self._has:
            if HEX40.match(sha or "") is None:
                self._has[sha] = False
            else:
                p = self._run("cat-file", "-e", f"{sha}^{{commit}}")
                self._has[sha] = None if p is None else p.returncode == 0
        return self._has[sha]

    def ancestor(self, a, b):
        """True/False, or None (unknown) for any exit other than 0 or 1: merge-base exits 128 on a broken repo, which
        is not the answer "no"."""
        if a == b:
            return True
        p = self._run("merge-base", "--is-ancestor", a, b)
        return None if p is None or p.returncode not in (0, 1) else p.returncode == 0

    def contained(self, sha):
        """The set of every commit reachable from sha."""
        if sha not in self._set:
            p = self._run("rev-list", sha)
            if p is None or p.returncode != 0:
                raise RuntimeError("rev-list failed")
            self._set[sha] = set(p.stdout.split())
        return self._set[sha]

    def resolve(self, prefix):
        p = self._run("rev-parse", "--verify", "--quiet", f"{prefix}^{{commit}}")
        if p is None:
            return None
        out = p.stdout.strip()
        return out if p.returncode == 0 and HEX40.match(out) else None


def read_lines(path):
    """The log's complete lines as dicts (None for a line that is not a JSON object). Only bytes up to the last
    newline are read: a line still being written is not a line yet."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return []           # no log yet; any other OSError (stat works, read does not) reaches the caller: retry
    data = data[: data.rfind(b"\n") + 1]
    out = []
    for raw in data.split(b"\n")[:-1]:
        try:
            d = json.loads(raw)
        except ValueError:
            d = None
        out.append(d if isinstance(d, dict) else None)
    return out


def _readable(git, sha):
    return isinstance(sha, str) and git.has(sha)


def accept(line, git):
    """True when this line, alone, is a healthy forward release. None when it cannot be told yet (a commit git does
    not know), False for any other reason."""
    if not isinstance(line, dict) or line.get("result") != "healthy":
        return False
    frm, to, web, at = line.get("from"), line.get("to"), line.get("web"), line.get("at")
    # Shape first, before any git call: nothing but a 40-hex string reaches a command.
    if not (isinstance(frm, str) and HEX40.match(frm) and isinstance(to, str) and HEX40.match(to)):
        return False
    m = WEB.match(web) if isinstance(web, str) else None
    if not m or not to.startswith(m.group(1)) or not (isinstance(at, str) and UTC.match(at)):
        return False
    if not (git.has(frm) is True and git.has(to) is True):
        return None
    return git.ancestor(frm, to)       # True, False, or None when git could not answer


def compute(log_path, repo, merges, have=()):
    """The receipts owed now. merges: [(ticket key, merge sha)]; have: {(key, sha)} already written."""
    res = Result()
    git = Git(repo)
    try:
        lines = read_lines(log_path)
        _credit(res, git, lines, merges, have)
    except (OSError, RuntimeError) as e:
        # A log that cannot be read, or a git failure partway: what is settled stays, the rest is asked again.
        res.retry = True
        res.diag = res.diag or f"release receipts pass failed ({type(e).__name__}); asking again later"
    return res


def _credit(res, git, lines, merges, have):
    base = None
    for n, line in enumerate(lines, 1):
        frm = line.get("from") if line else None
        if isinstance(frm, str) and HEX40.match(frm):
            # The FIRST line's from is the origin. If git cannot read it yet, do not move on to a later baseline:
            # that would pick a different, later origin and drop merges the first one would have credited.
            if git.has(frm) is not True:
                res.retry = True
                res.diag = f"release log line {n}: the baseline commit cannot be read yet"
                return
            base = frm
            break
    if base is None:
        res.diag = "no readable baseline in the release log"
        return
    pre = git.contained(base)
    todo = [(k, s) for k, s in merges if (k, s) not in have and s not in pre]
    if not todo:
        return
    for n, line in enumerate(lines, 1):
        ok = accept(line, git)
        if ok is None:
            # A healthy line that cannot be judged yet: crediting a LATER line would give a merge that line 'n'
            # contains a later build, and receipts are append-only, so stop here and ask again on a later pass.
            res.retry = True
            res.diag = f"release log line {n} cannot be judged yet; crediting stopped before it"
            return
        if not ok:
            continue
        inside = git.contained(line["to"])
        for k, s in list(todo):
            if s in inside:
                res.credits.append(Credit(k, s, line["web"], line["at"], line["to"]))
                todo.remove((k, s))
        if not todo:
            return


def merge_candidates(db):
    """[(key, sha)] for every recorded Command Center merge (ordinary and pinned), in event order."""
    out, seen = [], set()
    for key, data in db.execute("SELECT t.key, e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                                "WHERE e.kind='pipeline.merged' AND t.project='commandcenter' ORDER BY e.id"):
        try:
            sha = (json.loads(data or "{}") or {}).get("sha")
        except ValueError:
            continue
        sha = sha.lower() if isinstance(sha, str) else None
        if sha and HEX40.match(sha) and (key, sha) not in seen:
            seen.add((key, sha))
            out.append((key, sha))
    return out


def existing(db):
    """{(key, sha)} that already have a receipt event."""
    out = set()
    for key, data in db.execute("SELECT t.key, e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                                "WHERE e.kind='pipeline.live_release'"):
        try:
            out.add((key, (json.loads(data or "{}") or {}).get("sha")))
        except ValueError:
            continue
    return out


def build_short(name):
    """The short commit in a web build name (`<stamp>-<sha>[-dirty]`), or None when the name carries none."""
    if not name:
        return None
    if name.endswith("-dirty"):
        name = name[: -len("-dirty")]
    stamp, _, sha = name.rpartition("-")
    return sha if stamp and re.match(r"^[0-9a-f]{7,40}$", sha or "") else None


def live_state(build_name, build_prefix, repo, shas):
    """({sha: bool}, ok) for what web/current serves now. build_prefix is the short commit in the build name, or None
    when the link names no commit: then nothing is known and every answer is None (never a guess)."""
    if not build_prefix:
        return {s: None for s in shas}
    git = Git(repo)
    full = git.resolve(build_prefix)
    if not full:
        return {s: None for s in shas}
    inside = git.contained(full)
    return {s: s in inside for s in shas}


def main(argv=None):
    """Dry run: print what a pass would write, from a database, a log and a repo, changing none of them."""
    p = argparse.ArgumentParser(prog="ccd.receipts", description=main.__doc__)
    p.add_argument("--db", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--out", required=True)
    a = p.parse_args(argv)
    if os.path.lexists(a.out):
        print(f"refusing to overwrite {a.out}", file=sys.stderr)
        return 2
    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    try:
        res = compute(a.log, a.repo, merge_candidates(db), existing(db))
    finally:
        db.close()
    body = {"credits": [c.__dict__ for c in res.credits], "diag": res.diag, "retry": res.retry}
    with open(a.out, "x") as f:         # never overwrites: the evidence file of an earlier run stays as it was
        json.dump(body, f, indent=1)
    # Non-zero for an unreadable log, a missing baseline, a retry or any diag: a dry run before Go Live must not read as clean.
    return 1 if res.retry or res.diag else 0


if __name__ == "__main__":
    sys.exit(main())
