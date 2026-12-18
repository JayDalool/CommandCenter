"""CC-128: Jay's standing auto-deploy policy for CommandCenter (off by default).

It deploys nothing. With the switch on, after a Go Live Jay pressed, ccd turns the release check's single verdict
(ccd/release_check.py writes it to the release journal) into one `deployed` pass or fail record on each CommandCenter
ticket the release carried, as system:auto-deploy, so the verifier seat can verify without a per-ticket approval.
What it trusts, and how far, is in docs/SECURITY.md ("Auto-deploy policy"); the trust model is the same Unix user.

Two parts:
  Switch      the on/off state. Its only authority is signed `audit_events` rows (method SWITCH), each carrying an HMAC
              under developer.token made by DeveloperGate.sign inside ccd (F2, F4). The row is committed before the
              PUT answers; a bad, missing or out-of-order row, a broken chain, or no gate to check with reads as off.
  AutoDeploy  one decision per ccd process (F1): take the journal cursor and the running commit at startup, wait for
              the checker's budget, then prepare() (state checks, on the event loop), check_external() (git and GitHub
              reads, in a thread) and write_records() (recheck, then one transaction per ticket, no await between).
"""
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import calendar
import time

from . import ci_gate, launch_context, release_check, releasemail
from .tasks import TaskError

PROJECT = "commandcenter"
ACTOR = "system:auto-deploy"
POLICY_ID = "commandcenter-auto-deploy-v1"
READ_ERROR = "the stored record could not be read"
METHOD = "SWITCH"                  # a method ccd's routes never use; the HMAC in the row is what makes it count
SWITCH_PATH = "/api/release/projects/commandcenter/policy"
PRESS_PATH = "/api/jay/go-live"    # Jay's audited Go Live press (daemon.act_go_live, via the generic audit row)
SWITCH_RE = re.compile(r"auto-deploy (on|off) seq=([1-9][0-9]{0,8}) at=([0-9]{1,12}) prev=([0-9a-f]{64}) sig=([0-9a-f]{64})")
GENESIS = "0" * 64                 # the prev of the first row ever; every later row, Jay's re-sign after a rotation included, links to the newest row (CC-139)
SWITCH_ACTOR = "jay"
SHA_RE = re.compile(r"[0-9a-f]{40}")
WEB_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")
MAX_RANGE = 5000
MAX_KNOWN = 5000                   # merged-not-deployed tickets a press can record (CC-128)
MAX_JOURNAL_BYTES = 1_000_000
MAX_LINE_BYTES = 4000
PRESS_TIE_BEFORE_S, PRESS_TIE_AFTER_S = 60, 300   # the audit row of the press whose ID was stored: written just after it
PRESS_WINDOW_S = 3600              # CC-128 review: a press authorizes only a launch within this long after it
CONTEXT_SLACK_S = 900              # go-live writes the context just before the restart; older is not this release
MARGIN_S = 60
RUN_KEY = "autodeploy:run"
LAUNCH_KEY = "autodeploy:launch"   # the one-time launch ID of the newest accepted Go Live press (CC-128)
CONVERSATION = "commandcenter"


class SwitchError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


class Switch:
    """The on/off record. `signer(str) -> hex` is DeveloperGate.sign; None means ccd has no gate to check with."""

    def __init__(self, audit, signer, profile_hash=None):
        self.audit, self.signer, self.profile_hash = audit, signer, profile_hash

    @staticmethod
    def message(seq, on, actor, at, prev=GENESIS):
        # The signature covers every field the reader trusts (sequence, state, actor, time) and the link to the row
        # before it, so a row cannot be re-stamped or moved to another place in the record (L2).
        return f"auto-deploy|{seq}|{'on' if on else 'off'}|{actor}|{int(at)}|{prev}"

    def _link(self, row_id, summary):
        """What the next row's `prev=` must be: an HMAC (developer.token) of the row before it, by its audit id and its
        text, whatever it says. The id is what stops a replay of a whole stretch of old rows: a copy has a new id, so
        the row after it cannot carry the link its original carried. No parse of the old row is needed, so Jay's
        re-sign works after a stray row or a rotated token too."""
        return self.signer(f"auto-deploy-link|{int(row_id)}|{summary}")

    @staticmethod
    def next_seq(summary):
        """The number the row after `summary` must carry. The row format holds at most 9 digits, so past the limit it
        wraps to 1: a planted seq=999999999 row must not make Jay's next press unreadable (CC-128 review)."""
        n = Switch._seq_of(summary) + 1
        return n if n <= 999_999_999 else 1

    @staticmethod
    def _seq_of(summary):
        m = SWITCH_RE.fullmatch(summary or "")
        return int(m.group(2)) if m else 0

    def read(self, full=False):
        """{on, auditId, invalid, reason}. `reason` is "signature-mismatch" when the newest row passes every unkeyed check
        and its signature does not verify with the current developer.token (CC-139): a row left from before a rotation
        and a forged row look the same to ccd, so it only says what it saw; it is None for every other case. `full` walks the whole audit chain (startup and PUT) so an edit to a row that was
        valid before is caught; GET /api/release and the per-ticket read inside a write transaction walk only what is
        new.

        The state comes only from the NEWEST switch row, and only if it is Jay's, signed with the current token, written
        when it says, numbered exactly one after the row immediately before it, and linked to that row's HMAC. A copy of
        an old row inserted later carries its old number and link, so it cannot match (CC-128 L2, CTO delta on c615b11)."""
        def off(why, reason=None):
            return {"on": False, "auditId": None, "invalid": why, "reason": reason}
        try:
            rows = self.audit.db.execute("SELECT id, actor, verified, status, summary, at FROM audit_events "
                                         "WHERE method=? ORDER BY id DESC LIMIT 2", (METHOD,)).fetchall()
            if not rows:
                return {"on": False, "auditId": None, "invalid": None, "reason": None}
            if self.signer is None:
                return off("ccd has no developer token to check the signature with")
            if not self.audit.verify(full=full)["ok"]:
                return off("the audit chain is broken")
            rid, actor, verified, status, summary, row_at = rows[0]
            before = rows[1] if len(rows) > 1 else None
            m = SWITCH_RE.fullmatch(summary or "")
            if not m or actor != SWITCH_ACTOR or not verified or status != 200:
                return off(f"audit row {rid} is not a switch row Jay made")
            state, seq, at, row_prev, sig = m.group(1) == "on", int(m.group(2)), int(m.group(3)), m.group(4), m.group(5)
            want_seq, want_prev = (self.next_seq(before[4]), self._link(before[0], before[4])) if before else (1, GENESIS)
            if seq != want_seq:
                return off(f"audit row {rid} is out of order")
            # CC-139: the link is keyed with the current token, so after a rotation every old row fails it too. Checking
            # it before the signature made a record of two or more earlier-key rows read "out of order". A row whose
            # own signature verifies but whose link does not is a replay placed elsewhere: that stays definite.
            link_ok = hmac.compare_digest(row_prev, want_prev)
            sig_ok = hmac.compare_digest(sig, self.signer(self.message(seq, state, actor, at, row_prev)))
            timely = abs(float(row_at) - at) <= 5
            if not link_ok and (sig_ok or not timely):
                return off(f"audit row {rid} is out of order")
            if not timely:
                return off(f"audit row {rid} was not written when it says")
            if not sig_ok:
                return off(f"audit row {rid} has a wrong signature" + ("" if link_ok else " and link"), "signature-mismatch")
            return {"on": state, "auditId": rid if state else None, "invalid": None, "reason": None}
        except Exception:  # noqa: BLE001 — an unreadable record is off
            return off(READ_ERROR)

    def turn(self, on):
        """Jay's change. The audit row is committed (Audit.record owns its transaction) before this returns, and so
        before the API's 200; if it cannot be written the state is unchanged and the caller answers 500 (F2)."""
        if self.signer is None:
            raise SwitchError(503, "ccd has no developer token to sign the switch with")
        cur = self.read(full=True)
        if cur["invalid"]:
            if cur["invalid"] == READ_ERROR and not on:
                # CC-128 review: a read error is not "already off". Reporting success without a write would tell
                # Jay the switch is off when ccd could not read it, so say so.
                raise SwitchError(500, "The change is not confirmed. Nothing is recorded automatically while the record cannot be "
                                       "read. Try again, and do not press Go Live until Off shows.")
            if cur["invalid"] == "the audit chain is broken":
                if not on:
                    raise SwitchError(409, "The record counts as off now, but this Off press could not be saved: the audit chain is "
                                           "broken and a new row cannot fix that. Look at docs/runbooks/auto-deploy-policy.md")
                raise SwitchError(409, "the audit chain is broken; a new switch row cannot fix that. "
                                       "Look at docs/runbooks/auto-deploy-policy.md")
            # Jay's On or Off over a record that is not valid (a rotated developer.token, a stray row, rows from before
            # `prev=`) writes a normal signed row linked to the newest row. An Off must stick: a no-op here would let
            # the old On row read as On again once a stray row is removed or the old token comes back (CC-128 review).
        elif cur["on"] == on:
            return cur
        newest = self.audit.db.execute("SELECT id, summary FROM audit_events WHERE method=? ORDER BY id DESC LIMIT 1",
                                       (METHOD,)).fetchone()
        seq, prev = (self.next_seq(newest[1]), self._link(newest[0], newest[1])) if newest else (1, GENESIS)
        at = int(self.audit.clock())
        sig = self.signer(self.message(seq, on, SWITCH_ACTOR, at, prev))
        try:
            self.audit.record(actor=SWITCH_ACTOR, verified=True, via="developer", method=METHOD, path=SWITCH_PATH, status=200,
                              project=PROJECT, summary=f"auto-deploy {'on' if on else 'off'} seq={seq} at={at} prev={prev} sig={sig}",
                              profile_hash=self.profile_hash)
        except Exception:  # noqa: BLE001
            raise SwitchError(500, "the audit row could not be saved; the switch is unchanged")
        after = self.read(full=True)
        if after["on"] != on or after["invalid"]:
            # CC-128 review (P2): never acknowledge a state the record does not show.
            raise SwitchError(500, "the switch change could not be confirmed from the record")
        return after


def git_runner(repo):
    """git(args) -> stdout, raising on any failure. Read commands only; the callers pass them."""
    def run(args):
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=20, check=False)
        if done.returncode != 0:
            raise RuntimeError("git failed")
        return done.stdout.strip()
    return run


def head_commit(git):
    """The full commit this ccd process runs from, or None."""
    try:
        sha = git(["rev-parse", "--verify", "HEAD^{commit}"])
    except Exception:  # noqa: BLE001
        return None
    return sha if SHA_RE.fullmatch(sha or "") else None


def github_ci(sha, slug=ci_gate.SLUG):
    """ccd's own read of the go-live CI gate (ccd/ci_gate.py, read only): (ok, reason, run id, attempt)."""
    try:
        runs = ci_gate.gh_runs(slug, sha)
        ok, reason = ci_gate.decide(sha, runs, lambda rid, att: ci_gate.gh_jobs(slug, rid, att),
                                    recheck=lambda: ci_gate.gh_runs(slug, sha))
        latest = ci_gate.latest_push_main(sha, runs) or {}
    except ci_gate.GateError as e:
        return False, str(e), None, None
    return ok, reason, latest.get("id"), latest.get("run_attempt")


class AutoDeploy:
    def __init__(self, *, switch, store, pipeline, audit, chat, releases, event, on_result, git, journal_path,
                 context_path, web_link, ci=github_ci, clock=time.time, mono=time.monotonic, margin=MARGIN_S):
        self.switch, self.store, self.pipeline, self.audit, self.chat = switch, store, pipeline, audit, chat
        self.releases, self.event, self.on_result, self.git = releases, event, on_result, git
        self.journal_path, self.context_path, self.web_link = str(journal_path), str(context_path), str(web_link)
        self.ci, self.clock, self.mono, self.margin = ci, clock, mono, margin
        self.commit = self.prev_commit = self.prev_at = self.start_at = self.auth = self.cursor = self.ctx = None
        self.id_ok = False
        self.press_at = None             # when the press whose ID this launch carried stored it
        self.press_pulled = None         # tickets Jay had pulled in Slack at that press; None = the record has no list
        self.press_known = frozenset()   # (ticket key, merge sha) the board knew as merged at that press (a press covers a run, not a version)
        self.deadline = 0.0
        self.blockers = []
        self.done = True

    # ---- notices ----
    def _notice(self, text, severity="warn"):
        """One Messages note in the project's lead conversation (Jay and the lead read it; the verifier is not
        messaged) and one event. Keys, commit ids,
        web names and CI numbers only: no journal text, no reason from a file (F5 of the plan)."""
        try:
            self.event("auto_deploy.notice", text[:300], severity)
        except Exception:  # noqa: BLE001
            pass
        if self.chat is not None:
            try:
                self.chat.add(CONVERSATION, "lead", "ccd", text[:1500], via="cli")
            except Exception:  # noqa: BLE001 — a note that cannot be posted is still an event
                pass

    def _stop(self, why, notice=True):
        """The one decision ended with no record. `why` is a fixed phrase written here, never copied from a file."""
        self._run("finished", note=why[:120])
        if notice:
            self._notice(f"Automatic deploy records: nothing was recorded for release {self._rel()}: {why}. "
                         "Record its tickets by hand with `deployed`.")
        return {"done": True}

    @staticmethod
    def _sha(v):
        """CC-128 review (P2): only a full 40-hex commit is stored or shown; anything else (a path, part of a secret)
        reads as None, so it can never reach Messages."""
        return v if isinstance(v, str) and SHA_RE.fullmatch(v) else None

    def _rel(self):
        return (self._sha(self.commit) or "unknown")[:12]

    def _run(self, state, **more):
        try:
            self.store.put(RUN_KEY, {"state": state, "commit": self._sha(self.commit), "enable": (self.auth or {}).get("auditId"),
                                     **more})
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---- startup ----
    def begin(self, commit, prev, now):
        """At startup, before any journal line of this release exists: log the state, alert about an interrupted run,
        take the journal cursor and the deadline. `prev` is (commit, at) of the previous startup."""
        self.commit, (self.prev_commit, self.prev_at), self.start_at = commit, prev, now
        self.blockers = []
        # F1: a ccd that died or restarted while a run was waiting or recording left the record in that state. Its
        # verdict is never replayed: alert once and mark it.
        try:
            old = self.store.get(RUN_KEY)[0]
            if isinstance(old, dict) and old.get("state") in ("waiting", "recording"):
                self.blockers.append("interrupted")
                self.store.put(RUN_KEY, dict(old, state="interrupted"))
                self._notice(f"Automatic deploy records: ccd restarted while its step for release "
                             f"{(self._sha(old.get('commit')) or 'unknown')[:12]} was {old['state']}. Nothing was replayed; "
                             "record that release's tickets by hand with `deployed`.")
        except Exception:  # noqa: BLE001
            pass
        self.auth = self.switch.read(full=True)
        self.cursor = self._journal_stat()
        # Snapshot with the journal cursor (F1-F3, Codex review P3): the file is replaced by the next Go Live, so what
        # prepare() matches against the verdict is the context this process started under, not whatever is on disk later.
        self.ctx = launch_context.read(self.context_path)
        # CC-128 review (P1): the launch ID is spent at startup whatever follows, so one press covers one launch only.
        self.press_known = frozenset()
        self.press_pulled = None
        self.press_at = self._take_launch_id(self.ctx)
        self.id_ok = self.press_at is not None
        self.deadline = self.mono() + release_check.GRACE_S + release_check.WINDOW_S + release_check.SLACK_S + self.margin
        self.done = True
        if self.auth["invalid"]:
            self.blockers.append("invalid switch record")
            self._notice("Automatic deploy records are off: the stored switch record is not valid. Nothing is recorded "
                         "until Jay has looked at it (docs/runbooks/auto-deploy-policy.md).")
        elif self.auth["on"]:
            if not commit or not self.cursor["ok"]:
                self.blockers.append("no startup evidence")
                self._notice("Automatic deploy records: ccd could not take its startup evidence (its commit or the "
                             "release journal), so it records nothing for this start. Record tickets by hand.")
            else:
                self.done = False
                self._run("waiting")
        return self.auth

    def _journal_stat(self):
        try:
            st = os.stat(self.journal_path)
        except FileNotFoundError:
            return {"ok": True, "id": None, "offset": 0}     # the first release: every line it writes is new
        except OSError:
            return {"ok": False, "id": None, "offset": 0}
        clean = True
        if st.st_size > 0:
            # Is the byte before the cursor a newline? If not, the file ends in an unterminated fragment (CC-128 review).
            try:
                fd = os.open(self.journal_path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
                with os.fdopen(fd, "rb") as f:
                    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                        return {"ok": False, "id": None, "offset": 0}
                    f.seek(st.st_size - 1)
                    clean = f.read(1) == b"\n"
            except OSError:
                return {"ok": False, "id": None, "offset": 0}
        return {"ok": True, "id": (st.st_dev, st.st_ino), "offset": st.st_size, "clean": clean}

    # ---- step 1, on the event loop: what was written, and is it this release ----
    def _read_journal(self):
        """(lines, problems): complete JSON verdict lines appended after startup; problems name what was refused."""
        c, problems = self.cursor, []
        try:
            st = os.stat(self.journal_path)
        except FileNotFoundError:
            return [], (["the release journal is missing"] if c["id"] is not None else [])
        except OSError:
            return [], ["the release journal could not be read"]
        if c["id"] is not None and ((st.st_dev, st.st_ino) != c["id"] or st.st_size < c["offset"]):
            return [], ["the release journal was replaced or truncated"]
        if st.st_size - c["offset"] > MAX_JOURNAL_BYTES:
            return [], ["the release journal had too much appended"]
        try:
            # CC-128 review: a plain open() of a FIFO blocks the event loop until a writer appears. Open non-blocking
            # and read only a regular file; the bytes read from a regular file are unchanged.
            fd = os.open(self.journal_path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
            with os.fdopen(fd, "rb") as f:
                fst = os.fstat(f.fileno())
                if not stat.S_ISREG(fst.st_mode):
                    return [], ["the release journal could not be read"]
                if c["id"] is not None and (fst.st_dev, fst.st_ino) != c["id"]:
                    return [], ["the release journal was replaced or truncated"]
                f.seek(c["offset"])
                data = f.read(MAX_JOURNAL_BYTES + 1)
        except OSError:
            return [], ["the release journal could not be read"]
        if c["offset"] > 0 and not c.get("clean", False):
            # CC-128 review (P2): startup fell inside an unterminated line, so the first bytes read now finish that
            # old fragment; a healthy-looking suffix of it is not a verdict line.
            return [], ["the release journal began mid-line at startup"]
        lines = []
        chunks = data.split(b"\n")
        if chunks and chunks[-1] != b"":
            problems.append("a partial journal line")
        for raw in chunks[:-1]:
            try:
                d = json.loads(raw.decode("utf-8")) if 0 < len(raw) <= MAX_LINE_BYTES else None
            except (ValueError, UnicodeDecodeError):
                d = None
            ok = (isinstance(d, dict) and d.get("result") in ("healthy", "failed") and isinstance(d.get("to"), str)
                  and isinstance(d.get("from"), str) and isinstance(d.get("web"), str))
            if ok:
                lines.append({k: d[k] for k in ("result", "to", "from", "web")} | {"at": d.get("at")})
            else:
                problems.append("an invalid journal line")
        return lines, problems

    def issue_launch_id(self):
        """A fresh random launch ID for a Go Live press. It is only made here, not stored: the press stores it with
        store_launch_id once the coordinator has the text, so a press that fails cannot replace an earlier press's ID
        (CC-128 review, P1). The ID names no secret and grants no permission: Jay confirms the deploy in the pane."""
        return secrets.token_hex(16)

    def store_launch_id(self, lid):
        """Keep `lid` as the ID of the newest press; it replaces the older press's ID. Its time ties the ID to that
        press's audit row (_press). Returns the record it replaced (None if there was none), which the press keeps in
        memory so a failed delivery can put it back (abandon_launch_id). Raises when the store fails: the press is
        then refused before anything is delivered (CC-128 round 3, P1)."""
        try:
            prior = self.store.get(LAUNCH_KEY)[0]
        except Exception:  # noqa: BLE001 — an unreadable older record cannot be put back; it was no usable press anyway
            prior = None
        # CC-128 (security read M1): what Jay's press covers is what the board knew as merged NOW (ticket key and
        # merge sha), read from tasks.db, not from git (a local ref can be old). A release that carries more must not
        # record tickets merged after the press, or whose merge sha changed. A failure to read it raises: the press
        # is then refused (policy on) or goes out without an ID (policy off).
        known = self.known_merged()
        # A ticket Jay pulled in Slack is not approved by the press and must not get an automatic deploy record. The
        # pull list only knows the newest digest, so a later digest would hide this pull: keep it with the press.
        pulled = sorted(releasemail.pulled(self.store, PROJECT))
        self.store.put(LAUNCH_KEY, {"id": lid, "at": int(self.clock()), "used": False, "known": known,
                                    "pulled": pulled})
        return prior if isinstance(prior, dict) else None

    def known_merged(self):
        """[key, merge sha] of every CommandCenter ticket with a merge record that has no deploy result yet. Merge
        records are written only by ccd's GitHub poll (sha = GitHub's merge commit), never by an agent route."""
        out = []
        for key, merge, deploy in self.pipeline.db.execute(
                "SELECT t.key, w.merge, w.deploy FROM tickets t JOIN ticket_work w ON w.ticket_id=t.id "
                "WHERE t.project=? AND w.merge IS NOT NULL ORDER BY t.id", (PROJECT,)).fetchall():
            try:
                sha = (json.loads(merge) or {}).get("sha")
                if deploy and (json.loads(deploy) or {}).get("result"):
                    continue
            except (ValueError, AttributeError):
                continue
            if isinstance(sha, str) and SHA_RE.fullmatch(sha):
                out.append([key, sha])
        if len(out) > MAX_KNOWN:
            raise RuntimeError("too many merged tickets to record")
        return out

    def abandon_launch_id(self, lid, prior):
        """The delivery of the press that stored `lid` failed: put the older press's record back, so that press stays
        valid. Not when another press stored its own ID in the meantime (the newer one stays), and not when the older
        ID was already used (a spent ID must not come back to life)."""
        cur = self.store.get(LAUNCH_KEY)[0]
        if not isinstance(cur, dict) or cur.get("id") != lid:
            return
        if isinstance(prior, dict) and prior.get("used") is False:
            self.store.put(LAUNCH_KEY, prior)
        else:
            self.store.put(LAUNCH_KEY, dict(cur, used=True))       # nothing to restore: the undelivered ID matches nothing

    def _take_launch_id(self, ctx):
        """The time the press stored its ID, only for an exact, unused match of the launch context's ID with the
        stored press, made within PRESS_WINDOW_S before the launch; the ID is marked used either way it matches, so a second launch with it
        fails. No ID in the context (go-live run without it) records nothing; None is no match."""
        lid = ctx.get("launch") if ctx else None
        if not lid:
            return None
        try:
            rec = self.store.get(LAUNCH_KEY)[0]
            if (not isinstance(rec, dict) or rec.get("used") is not False or not isinstance(rec.get("id"), str)
                    or not isinstance(rec.get("at"), int) or isinstance(rec.get("at"), bool)
                    or not hmac.compare_digest(rec["id"].encode(), lid.encode())):
                return None
            self.store.put(LAUNCH_KEY, dict(rec, used=True))
            k = rec.get("known")
            self.press_known = frozenset(
                (e[0], e[1]) for e in (k if isinstance(k, list) else [])
                if isinstance(e, list) and len(e) == 2 and isinstance(e[0], str) and isinstance(e[1], str))
            pl = rec.get("pulled")
            # An older record without the list (written before this field), or one that is not a list of ticket keys,
            # is NOT "none pulled": None makes the run record nothing and say why.
            ok = (isinstance(pl, list) and all(isinstance(x, str) and releasemail.KEY_RE.fullmatch(x) for x in pl))
            self.press_pulled = frozenset(pl) if ok else None     # malformed counts as unreadable, like a missing list
            return rec["at"] if ctx["at"] - PRESS_WINDOW_S <= rec["at"] <= ctx["at"] else None
        except Exception:  # noqa: BLE001 — an unreadable record is no match
            return None

    def _press(self, launched):
        """Jay's audited Go Live press for this project, after the previous startup and before this one, and made for
        THIS launch (CC-128 review, P1): within PRESS_WINDOW_S before the launch context was written and not after it,
        and the launch carried the one-time ID of that press (id_ok, spent in begin), whose audit row is the one that counts
        (the one written just after the ID was stored; a failed later press stored nothing). An abandoned earlier press must
        not authorize a later, unrelated release."""
        if self.prev_at is None or not self.id_ok:
            return False
        # Count every successful press from just before the stored one up to this start: exactly one must be there. A later
        # successful press whose ID never got stored (its store failed, or ccd restarted) would otherwise leave this older
        # ID looking like the only press; two presses in range means the newest one has no ID on record, so nothing counts.
        rows = self.audit.db.execute(
            "SELECT at FROM audit_events WHERE method='POST' AND path=? AND project=? AND actor='jay' AND verified=1 "
            "AND status BETWEEN 200 AND 299 AND at >= ? AND at < ?",
            (PRESS_PATH, PROJECT, self.press_at - PRESS_TIE_BEFORE_S, self.start_at)).fetchall()
        if len(rows) != 1:
            return False
        at = rows[0][0]
        # CC-128 (security read L1): the look-back only widens the COUNT; the row that authorizes must be this press's
        # own, written after its ID was stored, never an earlier press's row.
        return (self.press_at <= at and self.prev_at < at <= self.press_at + PRESS_TIE_AFTER_S and launched - PRESS_WINDOW_S <= at <= launched)

    def prepare(self):
        """One decision per process. {done: True} when nothing is to be recorded (a note was posted if Jay should
        know), else the facts to check outside the loop."""
        if self.done:
            return {"done": True}
        self.done = True
        try:
            cur = self.switch.read()
            if not cur["on"] or cur["auditId"] != self.auth["auditId"]:
                return self._stop("the policy was switched off or switched again during the release check", notice=False)
            lines, problems = self._read_journal()
            if any(p.startswith("the release journal") for p in problems):
                return self._stop(problems[0])
            if not lines:
                return self._stop("no release check verdict was written (the check did not run, or ccd restarted)")
            idents = {(l["to"], l["from"], l["web"]) for l in lines}
            if len(idents) > 1:
                return self._stop("the journal holds more than one release")
            to, from_, web = next(iter(idents))
            failed = any(l["result"] == "failed" for l in lines)
            healthy = [l for l in lines if l["result"] == "healthy"]
            if not failed and (len(healthy) != 1 or problems):
                return self._stop("the verdict is not one clean healthy line")
            if to != self.commit:
                return self._stop("the verdict is not for the commit ccd is running")
            if not SHA_RE.fullmatch(from_ or "") or from_ != self.prev_commit or not WEB_RE.fullmatch(web or ""):
                return self._stop("the verdict's previous release does not match ccd's previous start")
            ctx = self.ctx
            if (ctx is None or ctx["branch"] != "main" or ctx["to"] != to or ctx["from"] != from_ or ctx["web"] != web
                    or not (self.start_at - CONTEXT_SLACK_S <= ctx["at"] <= self.start_at + 5)):
                return self._stop("it was not launched by a main Go Live (no matching launch context)")
            if not self._press(ctx["at"]):
                return self._stop("Jay's Go Live press is not on record for this release")
            at = next((l["at"] for l in lines if isinstance(l.get("at"), str)), None)
            try:
                released = calendar.timegm(time.strptime(at, "%Y-%m-%dT%H:%M:%SZ"))
            except (TypeError, ValueError):
                released = int(self.clock())
            return {"done": False, "result": "fail" if failed else "pass", "to": to, "from": from_, "web": web,
                    "releasedAt": released, "problems": bool(problems), "lines": lines}
        except Exception:  # noqa: BLE001
            return self._stop("the step failed while it checked the release")

    def _web_is(self, web):
        """CC-128 review (P1/P2): the live link resolves to the release directory `web` inside the `releases` folder
        beside it, which exists. scripts/deploy-web.sh makes web/current -> releases/<name>; a check for web/<name>
        refused every real release. A link or a release name that resolves outside `releases` is refused."""
        if not isinstance(web, str) or web in (".", "..") or not WEB_RE.fullmatch(web):
            return False
        releases = os.path.realpath(os.path.join(os.path.dirname(self.web_link), "releases"))
        # CC-128 review (P2): releases/A -> releases/B would make "A" resolve to B, which can be the live one; the
        # release folder itself must be a real directory.
        if os.path.islink(os.path.join(os.path.dirname(self.web_link), "releases", web)):
            return False
        want = os.path.realpath(os.path.join(releases, web))
        return (os.path.isdir(want) and os.path.dirname(want) == releases
                and os.path.realpath(self.web_link) == want)

    # ---- step 2, in a thread: git and GitHub only; nothing here touches tasks.db ----
    def check_external(self, p):
        f = {"ok": False, "why": "", "shas": [], "origin": None, "ci": None}
        try:
            to, from_ = p["to"], p["from"]
            self.git(["merge-base", "--is-ancestor", from_, to])
            shas = self.git(["rev-list", f"{from_}..{to}"]).split()
            if not shas or len(shas) > MAX_RANGE or not all(SHA_RE.fullmatch(s) for s in shas):
                f["why"] = "the release range is empty or too large"
                return f
            f["shas"] = shas
            if not self._web_is(p["web"]):
                f["why"] = "the live UI release is not the verdict's"
                return f
            f["origin"] = self.git(["rev-parse", "--verify", "refs/remotes/origin/main^{commit}"])
            if p["result"] == "pass" and f["origin"] == to:
                ok, _reason, run, attempt = self.ci(to)
                f["ci"] = {"ok": bool(ok), "run": run, "attempt": attempt}
            f["ok"] = True
        except Exception:  # noqa: BLE001
            f["ok"], f["why"] = False, f["why"] or "git or the live link could not be read"
        return f

    # ---- step 3, on the event loop, no await between recheck and writes ----
    def write_records(self, p, facts):
        to = p["to"]
        if not facts["ok"]:
            return self._stop(facts["why"])
        moved = facts["origin"] != to
        if p["result"] == "pass":
            if moved:
                return self._stop("main moved during the wait, so a pass is refused")
            if not (facts["ci"] or {}).get("ok"):
                return self._stop("main's CI is not a green backend and web pair on this commit")
        # Read everything again after the slow checks; any change refuses.
        try:
            cur = self.switch.read()
            if not cur["on"] or cur["auditId"] != self.auth["auditId"]:
                return self._stop("the policy was switched off or switched again during the checks", notice=False)
            # Jay's Q1 A: a written failure is recorded even when main moved; only a pass needs main unmoved.
            origin_now = self.git(["rev-parse", "--verify", "refs/remotes/origin/main^{commit}"])
            if p["result"] == "pass" and origin_now != facts["origin"]:
                return self._stop("main moved during the checks")
            moved = moved or origin_now != to          # checked again at the final read; a failure's note says so
            # Reread the journal before deciding (Q1 A): a failure line written during the slow checks turns a pass
            # into a refusal, and a failure must still be there to be recorded.
            lines, problems = self._read_journal()
            if any(x.startswith("the release journal") for x in problems):
                return self._stop(problems[0])
            if problems and (p["result"] == "pass" or not p["problems"]):
                # Any other problem (a malformed or partial line) that prepare did not see is new, ambiguous evidence.
                return self._stop("the journal changed during the checks")
            if lines != p["lines"]:
                # The exact lines prepare used, count included: a second identical healthy line is ambiguous evidence.
                return self._stop("the journal changed during the checks")
            if not self._web_is(p["web"]):
                return self._stop("the live UI release changed during the checks")
        except Exception:  # noqa: BLE001
            return self._stop("the final recheck could not be read")
        if not self._run("recording"):
            return self._stop("the run record could not be written")
        release = {"policy": POLICY_ID, "enableAuditId": self.auth["auditId"], "from": p["from"], "to": to,
                   "web": p["web"], "shas": set(facts["shas"]), "releasedAt": p["releasedAt"],
                   "ci": facts["ci"] and {"run": facts["ci"]["run"], "attempt": facts["ci"]["attempt"]},
                   "outsideWindow": bool(self.releases is not None and self.releases.hold(PROJECT, None, self.clock()))}
        recorded, skipped, stopped, errored, announce_failed = [], 0, False, None, 0
        cands = self._candidates(release["shas"])
        known_c = [k for k, sha in cands if (k, sha) in self.press_known]
        later = [k for k, _sha in cands if k not in known_c]
        covered, withheld, pulls_note = list(known_c), [], None
        try:
            now_pulled = releasemail.pulled(self.store, PROJECT)
        except Exception:  # noqa: BLE001
            now_pulled = None
        if self.press_pulled is None:
            covered, pulls_note = [], "The press record has no list of Slack pulls"
        elif now_pulled is None:
            covered, pulls_note = [], "The Slack pulls could not be read"
        else:
            withheld = [k for k in covered if k in self.press_pulled or k in now_pulled]
            covered = [k for k in covered if k not in withheld]
        for key in covered:
            try:
                # Read again right before each ticket: a pull made while the records are written still holds.
                if key in releasemail.pulled(self.store, PROJECT):
                    withheld.append(key)
                    continue
            except Exception:  # noqa: BLE001
                pulls_note = "The Slack pulls could not be read part-way"
                break
            try:
                t, changes, events = self.pipeline.auto_deployed(key, p["result"], release, audit=self._system_audit)
            except TaskError:
                skipped += 1
                now = self.switch.read()
                if not now["on"] or now["auditId"] != self.auth["auditId"]:
                    stopped = True                      # off between two tickets: the rest are not written
                    break
                continue
            except Exception:  # noqa: BLE001 — e.g. an audit I/O error on this ticket; earlier tickets are durable
                errored = key
                break
            recorded.append(key)
            try:
                self.on_result(t, changes, events)
            except Exception:  # noqa: BLE001 — telling people never changes what was recorded: the ticket is committed
                announce_failed += 1
        self._run("finished", recorded=len(recorded))
        text = (f"Automatic deploy records for release {to[:12]} (web {p['web']}): {p['result']} recorded on "
                f"{len(recorded)} CommandCenter ticket(s){': ' + ', '.join(recorded[:30]) if recorded else ''}; "
                f"{skipped} skipped as not eligible.")
        if withheld:
            text += ("\nWithheld by you in Slack, not recorded (their live-deploy gate stays open): "
                     + ", ".join(withheld[:30]) + ".")
        if pulls_note:
            text += (f" {pulls_note}, so nothing was recorded automatically"
                     + ("" if not recorded else " for the rest") + ": "
                     + ", ".join([k for k in known_c if k not in recorded and k not in withheld][:30]) + ".")
        if later:
            text += (" Not recorded automatically, needs your approval (merged after you pressed Go Live, or an earlier "
                     "deploy result is on the ticket): " + ", ".join(later[:30]) + ".")
        if stopped:
            text += " The policy was switched off part-way; the rest were not written."
        if errored:
            # CC-128 review (P2): earlier tickets are already durable, so say what was recorded and where it stopped.
            text += (f" It stopped on an error at {errored}: that ticket and any after it may not be recorded, and "
                     "the tickets listed above are. Check only the rest with `work`, and record those by hand.")
        if announce_failed:
            text += f" The live update could not be announced for {announce_failed} recorded ticket(s); the records stand."
        if p["result"] == "fail":
            text += " The release check failed: those tickets are blocked for the lead."
            if moved:
                text += " Main moved during the wait."
        if p.get("problems"):
            text += " The journal also held lines ccd did not use."
        if release["outsideWindow"]:
            text += " This release was outside the weekly window."
        self._notice(text, "action" if p["result"] == "fail" else "info")
        return {"done": True, "recorded": recorded}

    def _candidates(self, shas):
        """[(key, merge sha)] of the CommandCenter tickets whose merge commit is in `shas`."""
        rows = self.pipeline.db.execute(
            "SELECT t.key, w.merge FROM tickets t JOIN ticket_work w ON w.ticket_id=t.id "
            "WHERE t.project=? AND w.merge IS NOT NULL ORDER BY t.id", (PROJECT,)).fetchall()
        out = []
        for key, merge in rows:
            try:
                sha = (json.loads(merge) or {}).get("sha")
                if sha in shas:
                    out.append((key, sha))
            except (ValueError, AttributeError):
                continue
        return out

    def _system_audit(self, ticket, kind, text):
        """F5: the system audit row is written inside the ticket's own transaction (Audit.record joins it), so a row
        that cannot be written rolls the ticket write back too."""
        self.audit.record(actor=ACTOR, verified=True, via="system", method="EVENT", path=str(kind), status=0,
                          project=ticket.get("project"), ref=ticket.get("key"), summary=text,
                          profile_hash=self.switch.profile_hash)
