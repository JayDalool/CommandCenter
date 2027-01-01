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
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from dataclasses import dataclass, field

# CC-232: every HEX40 and WEB check uses fullmatch: $ matches before a final newline, so match let "<sha>\n" through.
HEX40 = re.compile(r"^[0-9a-f]{40}$")
WEB = re.compile(r"^\d{8}T\d{6}Z-([0-9a-f]{7,40})$")
UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)
GIT_TIMEOUT = 30
EXPECTED_NAME = "receipts-expected.json"        # in $CCD_DEPLOY_DIR, built by the verifier seat, never in the repo
RECEIPTS_SRC = "server/ccd/receipts.py"         # the first build whose tree has it ends the one-time backfill range
EXPECTED_MAX = 4_000_000


@dataclass
class Credit:
    key: str
    sha: str
    build: str
    at: str
    to: str
    line: int = 0           # 1-based log line that earned it (c4: the expected file lists it)


@dataclass
class Result:
    credits: list = field(default_factory=list)
    diag: str = ""
    retry: bool = False     # a commit was unreadable: ask again on a later pass instead of marking this one done
    lines: list = field(default_factory=list)   # the log's complete lines, for receipts.gate()
    unreadable: int = 0     # distinct (ticket, sha) merges git cannot read: part of the c4 comparison
    git: object = None
    judgment: object = None     # judged ONCE per pass; compute(), gate() and --expect all read this one answer


class Git:
    """The few read-only git questions asked, cached for one pass. Only validated 40-hex shas reach git, so a log
    line can never smuggle an option into a command."""

    def __init__(self, repo):
        self.repo = str(repo)
        self._has, self._set = {}, {}

    def _run(self, *args):
        """The finished process, or None when git could not answer (timeout, cannot start)."""
        try:
            # LC_ALL=C: the "no such file" and "missing object" answers are read from git's English message.
            return subprocess.run(["git", "-C", self.repo, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT,
                                  env={**os.environ, "LC_ALL": "C"})
        except (subprocess.TimeoutExpired, OSError):
            return None

    def has(self, sha):
        """True/False, or None when git could not answer: a timeout is not "commit missing" (CC-140 CTO finding)."""
        if sha not in self._has:
            # CC-232: fullmatch, not match: "<sha>\n" must not reach a git command.
            if HEX40.fullmatch(sha or "") is None:
                self._has[sha] = False
            else:
                p = self._run("cat-file", "-e", f"{sha}^{{commit}}")
                # Only success and git's clear "missing object" are answers; a timeout or any other failure is unknown.
                if p is None:
                    self._has[sha] = None
                elif p.returncode == 0:
                    self._has[sha] = True
                else:
                    err = p.stderr or ""
                    self._has[sha] = False if p.returncode == 1 or "Not a valid object name" in err else None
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

    def has_file(self, sha, path):
        """True/False: does the tree of `sha` hold `path`; None when git could not answer. sha is 40-hex here."""
        key = (sha, path)
        if key not in self._has:
            p = self._run("cat-file", "-e", f"{sha}:{path}")
            if p is None:
                self._has[key] = None
            elif p.returncode == 0:
                self._has[key] = True
            else:       # exit 1, or 128 "path ... does not exist in" / "exists on disk, but not in", is "no such file"
                err = p.stderr or ""
                self._has[key] = False if p.returncode == 1 or "does not exist" in err or "but not in" in err else None
        return self._has[key]

    def resolve(self, prefix):
        p = self._run("rev-parse", "--verify", "--quiet", f"{prefix}^{{commit}}")
        if p is None:
            return None
        out = p.stdout.strip()
        # CC-232: fullmatch, not match (git output is stripped, so this is safe).
        return out if p.returncode == 0 and HEX40.fullmatch(out) else None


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


def _utc(at):
    """True for a real UTC instant. The shape alone let `2026-02-30T25:61:00Z` through, and a bad line that is
    otherwise healthy would claim the merge before the next valid release (CC-140 review p3)."""
    if not (isinstance(at, str) and UTC.fullmatch(at)):
        return False
    try:
        datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _readable(git, sha):
    return isinstance(sha, str) and git.has(sha)


def accept(line, git):
    """True when this line, alone, is a healthy forward release. None when it cannot be told yet (a commit git does
    not know), False for any other reason."""
    if not isinstance(line, dict) or line.get("result") != "healthy":
        return False
    frm, to, web, at = line.get("from"), line.get("to"), line.get("web"), line.get("at")
    # Shape first, before any git call: nothing but a 40-hex string reaches a command.
    # CC-232: fullmatch for HEX40 and WEB: $ matches before a final newline, which must not reach a git command.
    if not (isinstance(frm, str) and HEX40.fullmatch(frm) and isinstance(to, str) and HEX40.fullmatch(to)):
        return False
    m = WEB.fullmatch(web) if isinstance(web, str) else None
    if not m or not to.startswith(m.group(1)) or not (_utc(at)):
        return False
    if not (git.has(frm) is True and git.has(to) is True):
        return None
    return git.ancestor(frm, to)       # True, False, or None when git could not answer


def compute(log_path, repo, merges, have=()):
    """The receipts owed now. merges: [(ticket key, merge sha)]; have: {(key, sha)} already written."""
    res = Result()
    git = res.git = Git(repo)
    try:
        lines = res.lines = read_lines(log_path)
        res.judgment = judge(lines, git)
        _credit(res, git, lines, merges, have, res.judgment.judged)
        res.unreadable = len({(k, s) for k, s in merges if git.has(s) is not True})
        if any(git.has(s) is None for _k, s in merges):
            # An unclear git answer on a merge commit is not a mismatch: ask again, with nothing changed on disk.
            res.retry = True
            res.diag = res.diag or "a merge commit cannot be read yet; asking again later"
    except (OSError, RuntimeError) as e:
        # A log that cannot be read, or a git failure partway: what is settled stays, the rest is asked again.
        res.retry = True
        res.diag = res.diag or f"release receipts pass failed ({type(e).__name__}); asking again later"
    return res


def _credit(res, git, lines, merges, have, judged):
    base = None
    for n, line in enumerate(lines, 1):
        frm = line.get("from") if line else None
        if isinstance(frm, str) and HEX40.fullmatch(frm):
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
        ok = judged[n - 1]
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
                res.credits.append(Credit(k, s, line["web"], line["at"], line["to"], n))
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
        if sha and HEX40.fullmatch(sha) and (key, sha) not in seen:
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
    # CC-232: fullmatch, not match: $ matches before a final newline.
    return sha if stamp and re.fullmatch(r"^[0-9a-f]{7,40}$", sha or "") else None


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


# ---------- c4: the one-time backfill gate ----------
#
# The irreversible write is done by ccd's own pass after go-live restarts it, so a check before the deploy alone cannot
# stop a different set being written minutes later. gate() is the only path from computed rows to writes. It holds the
# BACKFILL RANGE (log lines 1..M, M = the first accepted line whose build already has this module) until the verifier's
# expected file matches exactly. Fresh installs and tests have no accepted line before M, so the gate is off there.

DIAG_KEYS = ("rejectedLines", "unreadableShas")


def expected_path():
    """The fixed place of the verifier's file: next to releases.jsonl, never in the repo."""
    return Path(os.environ.get("CCD_DEPLOY_DIR") or Path.home() / "command-center" / "deploys" / "commandcenter") / EXPECTED_NAME


def _rows(items, keys):
    """A validated list of rows, each exactly `keys`, or None."""
    if not isinstance(items, list):
        return None
    out = []
    for it in items:
        if not (isinstance(it, dict) and set(it) == set(keys)):
            return None
        if not (isinstance(it["key"], str) and it["key"] and isinstance(it["sha"], str) and HEX40.fullmatch(it["sha"])):
            return None
        out.append(it)
    return out


def load_expected(path):
    """(expected dict, None), or (None, class): `expected-missing` (no file) or `expected-invalid` (anything that is not
    exactly the documented shape, a duplicate row, or a (key, sha) in both parts: class `overlap`)."""
    try:
        with open(path, "rb") as f:
            raw = f.read(EXPECTED_MAX + 1)
    except FileNotFoundError:
        return None, "expected-missing"
    except OSError:
        return None, "expected-invalid"
    try:
        d = json.loads(raw) if len(raw) <= EXPECTED_MAX else None
    except (ValueError, RecursionError):     # deeply nested JSON is an invalid file, not a crash
        d = None
    top = {"version", "project", "deploySha", "lines", "diagnostics", "receipts", "predicted"}
    if not (isinstance(d, dict) and set(d) == top and type(d["version"]) is int and d["version"] == 1 and d["project"] == "commandcenter"
            and isinstance(d["deploySha"], str) and HEX40.fullmatch(d["deploySha"])
            and type(d["lines"]) is int and d["lines"] >= 1
            and isinstance(d["diagnostics"], dict) and set(d["diagnostics"]) == set(DIAG_KEYS)
            and all(type(d["diagnostics"][k]) is int and d["diagnostics"][k] >= 0 for k in DIAG_KEYS)):
        return None, "expected-invalid"
    rec = _rows(d["receipts"], ("key", "sha", "line", "web", "at"))
    pred = _rows(d["predicted"], ("key", "sha"))
    if rec is None or pred is None or not all(type(r["line"]) is int and r["line"] >= 1 and isinstance(r["web"], str)
                                               and isinstance(r["at"], str) for r in rec):
        return None, "expected-invalid"
    kr, kp = [(r["key"], r["sha"]) for r in rec], [(r["key"], r["sha"]) for r in pred]
    if len(set(kr)) != len(kr) or len(set(kp)) != len(kp):
        return None, "expected-invalid"
    if set(kr) & set(kp):
        return None, "overlap"
    return d, None


@dataclass
class Judgment:
    judged: list            # per line: True accepted, False not, None git could not tell
    m: object               # 1-based first accepted line whose build already holds this module, or None
    before: int             # accepted lines before it
    unknown: bool           # git could not answer for a line or a tree: nothing may be assumed


def judge(lines, git):
    """The one set of release judgments for a pass (CC-140 p7): every later decision reads it, so a git failure on a
    repeated question cannot flip the answer between compute() and the gate."""
    judged = [accept(line, git) for line in lines]
    m, before, unknown = _backfill_end(lines, judged, git)
    return Judgment(judged, m, before, unknown)


def _backfill_end(lines, judged, git):
    """(M, accepted lines before M, unknown). M is the 1-based first accepted line whose `to` tree has this module,
    None when there is none yet; unknown when git could not judge a line or a tree before M was found."""
    before = 0
    for i, ok in enumerate(judged, 1):
        if ok is None:
            return None, before, True
        if ok:
            h = git.has_file(lines[i - 1]["to"], RECEIPTS_SRC)
            if h is None:
                return None, before + 1, True
            if h:
                return i, before, False
            before += 1
    return None, before, False


def _predicted_outside(exp, lines, git):
    """How many predicted shas are not in the gap this deploy adds: unreadable, not an ancestor of deploySha, or already
    inside line N's `to`. None when git cannot answer (unreadable input, never "no")."""
    n = exp["lines"]
    prev = lines[n - 1].get("to") if len(lines) >= n and isinstance(lines[n - 1], dict) else None
    bad = 0
    for p in exp["predicted"]:
        sha = p["sha"]
        have = git.has(sha)
        under = git.ancestor(sha, exp["deploySha"]) if have else False
        if have is None or under is None:
            return None
        if not under:
            bad += 1
        elif isinstance(prev, str) and HEX40.fullmatch(prev):
            inside = git.ancestor(sha, prev)
            if inside is None:
                return None
            bad += int(inside)
    return bad


def _compare(lines, judged, rows, exp, unreadable):
    """Counts of the c4 mismatch against the expected file for lines 1..N."""
    n = exp["lines"]
    want = {(r["key"], r["sha"]): r for r in exp["receipts"]}
    got = {(r.key, r.sha): r for r in rows if r.line <= n}
    both = set(want) & set(got)
    different = sum(1 for k in both if (want[k]["line"], want[k]["web"], want[k]["at"]) != (got[k].line, got[k].build, got[k].at))
    rejected = sum(1 for ok in judged[:n] if ok is not True)
    diagnostics = int(rejected != exp["diagnostics"]["rejectedLines"]) + int(unreadable != exp["diagnostics"]["unreadableShas"])
    # Fewer complete lines than N means lines the verifier saw are gone: counted as missing.
    return {"extra": len(set(got) - set(want)), "missing": len(set(want) - set(got)) + max(0, n - len(lines)),
            "different": different, "diagnostics": diagnostics}


INVALID = {"expected-missing", "expected-invalid", "overlap", "unreadable-input", "predicted-outside"}


def _verdict(lines, j, rows, exp_path, repo, git, unreadable, retry):
    """(classes, exp). Read-only; the one verdict the gate and --expect share. Empty classes = the file matches and
    line N+1 is the deploy build. `n1-absent` (the deploy has not happened yet) is a class here; --expect alone
    treats it as fine."""
    exp, bad = load_expected(exp_path)
    if exp is None:
        return {bad: 1}, None
    classes = {}
    if retry or j.unknown:
        classes["unreadable-input"] = 1
    out = _predicted_outside(exp, lines, git)
    if out is None:
        classes["unreadable-input"] = 1
    elif out:
        classes["predicted-outside"] = out
    cmp = _compare(lines, j.judged, rows, exp, unreadable)
    if any(cmp.values()):
        classes["mismatch"] = cmp
    if "unreadable-input" in classes or "predicted-outside" in classes:
        return classes, exp
    n = exp["lines"]
    if len(lines) <= n:
        classes["n1-absent"] = 1
        # M <= N: the module is already in a build up to line N, so the next accepted build can never be M = N+1 and
        # the write gate will refuse this backfill whatever line N+1 is. --expect must not say 0 for it (CC-140 p3).
        if j.m is not None and j.m <= n:
            classes["lines"] = 1
    elif j.judged[n] is not True:
        classes["n1-not-accepted"] = 1
    elif j.m != n + 1:
        classes["lines"] = 1
    elif lines[n]["to"] != exp["deploySha"]:
        classes["deploy-sha"] = 1
    else:
        pred = {(p["key"], p["sha"]) for p in exp["predicted"]}
        outside = sum(1 for r in rows if r.line == n + 1 and (r.key, r.sha) not in pred)
        if outside:
            classes["n1-outside-predicted"] = outside
    return classes, exp


def gate(lines, rows, expected_path, repo, *, have=(), unreadable=0, retry=False, git=None, judgment=None, verdict=None):
    """(allowed_rows, classes): the only path from computed rows to writes.

    rows are the FULL computed set (every merge, nothing subtracted); the comparison with the expected file uses all of
    them, and only then are rows already written dropped, so a backfill stopped halfway resumes. Lines after M are
    written normally. classes names why backfill rows were held (class names and counts only, never a title). The
    class `unreadable-input` means git could not answer: the caller must ask again on a later pass, not mark it done."""
    git = git or Git(repo)
    j = judgment or judge(lines, git)
    have = set(have)
    todo = [r for r in rows if (r.key, r.sha) not in have]
    if j.unknown:
        return [], {"unreadable-input": 1}      # before the fresh-install exemption: an unjudged line is not "no log"
    if j.before == 0:
        return todo, {}                         # fresh install, tests, no log: nothing predates this module
    held = [r for r in todo if j.m is None or r.line <= j.m]
    free = [r for r in todo if r not in held]
    classes, _exp = verdict or _verdict(lines, j, rows, expected_path, repo, git, unreadable, retry)
    if not classes:
        return todo, {}
    return free, (classes if held or "unreadable-input" in classes else {})


def _expect_exit(lines, j, rows, exp_path, repo, git, unreadable, retry, verdict=None):
    """The dry run's verdict for --expect: (exit code, classes). 0 match; 3 mismatch; 2 unreadable or invalid input.
    The same verdict as the gate; the only exception is `n1-absent` (before the deploy, line N+1 does not exist)."""
    classes, exp = verdict or _verdict(lines, j, rows, exp_path, repo, git, unreadable, retry)
    classes = dict(classes)         # a shared verdict is not edited here
    if exp is None or classes.keys() & INVALID:
        return 2, classes
    classes.pop("n1-absent", None)
    n = exp["lines"]
    if len(lines) > n:
        pred = {(p["key"], p["sha"]) for p in exp["predicted"]}
        r1 = {(r.key, r.sha) for r in rows if r.line == n + 1}
        beyond = len({(r.key, r.sha) for r in rows if r.line > n + 1})
        if r1 != pred or beyond:      # after the deploy the row set of line N+1 must equal the prediction
            cmp = classes.setdefault("mismatch", {"extra": 0, "missing": 0, "different": 0, "diagnostics": 0})
            cmp.update(n1=len(r1 ^ pred), extra=cmp["extra"] + beyond)
    return (3, classes) if classes else (0, {})


def main(argv=None):
    """Dry run: print what a pass would write, from a database, a log and a repo, changing none of them. With
    --expect, also compare lines 1..N with the verifier's expected file (exit 0 match, 3 mismatch, 2 unreadable or
    invalid input)."""
    p = argparse.ArgumentParser(prog="ccd.receipts", description=main.__doc__)
    p.add_argument("--db", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--out", help="write the result here (never overwrites); without it, print it")
    p.add_argument("--dry-run", action="store_true", help="the only mode: nothing is ever written to the database or log")
    p.add_argument("--expect", action="store_true", help="compare with $CCD_DEPLOY_DIR/receipts-expected.json")
    a = p.parse_args(argv)
    if a.out and os.path.lexists(a.out):
        print(f"refusing to overwrite {a.out}", file=sys.stderr)
        return 2
    try:
        db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
        try:
            merges, have = merge_candidates(db), existing(db)
        finally:
            db.close()
    except sqlite3.Error:
        print("the database cannot be read", file=sys.stderr)
        return 2
    if a.expect and not os.path.exists(a.log):
        print("the release log does not exist", file=sys.stderr)     # unreadable input (2), not "all rows missing" (3)
        return 2
    res = compute(a.log, a.repo, merges, ())
    j = res.judgment or judge(res.lines, res.git)
    # One verdict per dry run: the credits and the --expect exit both come from it, so the evidence cannot disagree.
    v = _verdict(res.lines, j, res.credits, expected_path(), a.repo, res.git, res.unreadable, res.retry)
    allowed, held = gate(res.lines, res.credits, expected_path(), a.repo, have=have, unreadable=res.unreadable,
                         retry=res.retry, git=res.git, judgment=j, verdict=v)
    body = {"credits": [c.__dict__ for c in allowed], "diag": res.diag, "retry": res.retry, "held": held}
    code = 1 if res.retry or res.diag else 0
    if a.expect:
        code, classes = _expect_exit(res.lines, j, res.credits, expected_path(), a.repo, res.git, res.unreadable,
                                     res.retry, verdict=v)
        body["expect"] = {"exit": code, "classes": classes}
    if a.out:
        with open(a.out, "x") as f:     # never overwrites: the evidence file of an earlier run stays as it was
            json.dump(body, f, indent=1)
    else:
        print(json.dumps(body, indent=1))
    # Non-zero for an unreadable log, a missing baseline, a retry or any diag: a dry run before Go Live must not read as clean.
    return code


if __name__ == "__main__":
    sys.exit(main())
