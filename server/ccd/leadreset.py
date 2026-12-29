"""CC-077: alert-only lead reset. CC-070: the automatic reset behind lead_auto_reset.

ccd works out when a project lead's context should be cleared (a ticket reached DONE and the lead has saved its
notes, or the lead's context passed a token threshold), checks that the lead is safe to interrupt, saves "reset due"
and tells Jay and the lead once. Jay types /clear by hand. With lead_auto_reset also on (CC-070, off by default) ccd
does it for him in `run_reset`, the only code in this file that sends anything into a pane: it types /clear WITHOUT
Enter, reads the input box back, and presses Enter only when the box holds exactly /clear with /clear highlighted in
the slash menu. Only fixed texts are ever sent ('/clear', Backspace, Enter, one constant opener); no ticket, screen or
transcript text is kept, logged or sent. With the flag off the only pane access is `herdr.read_tail`, and its text is
used for one yes/no answer (c9).

What is saved, and where (all of it survives a restart, so every Needs Jay item is rebuilt from saved records):
  ticket trigger  ticket_events lead.reset_due / _blocked / _superseded / _cleared on the DONE ticket
  size trigger    ccd.db kv leadreset:size:<project> {sessionId, tokens, state, since}
  baseline        ccd.db kv leadreset:baseline:<project>: tickets that were DONE before the flag was first on never count

The transcript is read for integers (token counts) and file mtimes only. No transcript or pane text is kept, logged,
stored or sent anywhere.
"""
import asyncio
import json
import logging
import os
import re
import stat
import time

from . import coordinators, nightshift as nightshift_mod, registry, sources

log = logging.getLogger("ccd.leadreset")

# The Claude session id herdr reports. Anything else (a path piece, "..") is never used to build a path.
SESSION_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
BLOCK_AFTER = 4 * 3600      # c6: guards still blocking this long after the trigger raise one "blocked" item
QUIET_FOR = 60              # the lead's state_change_seq must not have moved for this long (two ticks)
ACTIVE_WITHIN = 600         # a lead or subagent transcript written this recently means work is running
TAIL_BYTES = 256 * 1024     # the last part of a transcript is enough to find the newest usage line
TOKEN_CAP = 10 ** 9
RESET_LIMIT = 60            # CC-070: the reset itself ends within this; cleanup has its own 10 s limit after it (about 70 s in all), so one hung herdr call cannot hold LeadReset.lock and the pane
CONFIRM_FOR = 30            # CC-070: how long to wait for the new session id after /clear
CLEAR = "/clear"
# CC-070: the one opener, built from the registry name only (never a ticket, screen or transcript text). 60 characters
# at most, so it stays on one line of the input box and the read-back can match it exactly.
OPENER = "Context cleared. Read your notes and resume {name}."
OPENER_MAX = 60
ATTENTION = ("leftover", "unconfirmed")      # marker phases that become one Needs Jay item
LEAD_ACTORS = ("agent:coordinator",)
KINDS = ("due", "blocked", "superseded", "cleared")
OPEN = ("due", "blocked")

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR = os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW | _CLOEXEC


def _count(v):
    """A real, non-negative integer (never a bool, never absurd), else None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= TOKEN_CAP else None


# ---------- transcripts: integers and mtimes only, never followed through a symlink ----------

def _slug(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd or ""))


def _open_dir(home, parts):
    """A directory descriptor for home/<parts>, every part opened with O_NOFOLLOW|O_DIRECTORY (the walk in
    files.py): a symlink swapped in for any folder fails the walk instead of being followed."""
    fd = os.open(str(home), os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        for p in parts:
            nfd = os.open(p, _DIR, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _project_dirs(home, cwds):
    """Directory descriptors of the lead's transcript folders, the pane's folder first, then the project root. A
    folder that is missing is skipped; anything else (a symlink swapped in, no permission) raises OSError."""
    seen = set()
    for cwd in cwds:
        slug = _slug(cwd)
        if not cwd or slug in seen:
            continue
        seen.add(slug)
        try:
            yield _open_dir(home, (".claude", "projects", slug))
        except FileNotFoundError:
            continue


def context_tokens(sid, cwds, home):
    """The lead's context size: input + cache_read + cache_creation tokens on the newest main-thread assistant line of
    <sid>.jsonl, from its last 256 KiB. None when it cannot be read as plain integers. Blocking: run it off the loop."""
    if not isinstance(sid, str) or not SESSION_RE.match(sid):
        return None
    try:
        for dfd in _project_dirs(home, cwds):
            try:
                raw, cut = _tail(dfd, f"{sid}.jsonl")
            finally:
                os.close(dfd)
            if raw is None:
                continue
            lines = raw.split(b"\n")
            return _newest_usage(lines[1:] if cut else lines)      # a cut first line is half a line
    except OSError:
        return None
    return None


def _tail(dfd, name):
    """(last 256 KiB of the regular file, whether the front was cut), or (None, False) when it is not there."""
    try:
        fd = os.open(name, os.O_RDONLY | _NOFOLLOW | _CLOEXEC, dir_fd=dfd)
    except FileNotFoundError:
        return None, False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        start = max(0, st.st_size - TAIL_BYTES)
        os.lseek(fd, start, os.SEEK_SET)
        raw = b""
        while len(raw) < TAIL_BYTES:
            chunk = os.read(fd, TAIL_BYTES - len(raw))
            if not chunk:
                break
            raw += chunk
        return raw, start > 0
    finally:
        os.close(fd)


def _newest_usage(lines):
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("isSidechain") or obj.get("type") != "assistant":
            continue
        msg = obj.get("message")
        use = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(use, dict):
            continue
        parts = [use.get(k, 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        if any(_count(p) is None for p in parts):
            return None
        return min(sum(parts), TOKEN_CAP)
    return None


def transcript_active(sid, cwds, home, now):
    """True when the lead's own transcript or any of its subagents' was written in the last 10 minutes. Stat only. A
    folder or file that cannot be statted for any reason but "it is not there" counts as running: fails closed."""
    if not isinstance(sid, str) or not SESSION_RE.match(sid):
        return True
    cutoff = now - ACTIVE_WITHIN
    for cwd in cwds:
        slug = _slug(cwd)
        if not cwd:
            continue
        try:
            dfd = _open_dir(home, (".claude", "projects", slug))
        except FileNotFoundError:
            continue
        except OSError:
            return True
        try:
            try:
                if os.stat(f"{sid}.jsonl", dir_fd=dfd, follow_symlinks=False).st_mtime >= cutoff:
                    return True
            except FileNotFoundError:
                pass
            except OSError:
                return True
            try:
                sfd = os.open(sid, _DIR, dir_fd=dfd)
            except FileNotFoundError:
                continue
            except OSError:
                return True                       # a symlinked <sid> folder is never followed
            try:
                try:
                    sub = os.open("subagents", _DIR, dir_fd=sfd)
                except FileNotFoundError:
                    continue
                except OSError:
                    return True
                try:
                    for name in os.listdir(sub):
                        if name.endswith(".jsonl") and \
                                os.stat(name, dir_fd=sub, follow_symlinks=False).st_mtime >= cutoff:
                            return True
                except OSError:
                    return True
                finally:
                    os.close(sub)
            finally:
                os.close(sfd)
        finally:
            os.close(dfd)
    return False


# ---------- guards ----------

def done_at(pl, key):
    """When the ticket last went to DONE (the status change recorded in its history), or None."""
    r = pl.db.execute("SELECT MAX(e.at) FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.key=? AND "
                      "e.kind='status' AND e.field='status' AND e.to_value='DONE'", (key,)).fetchone()
    return r[0] if r else None


def newest_done(pl, project, baseline):
    """(key, at) of the project's newest ticket that reached DONE after `baseline`, or None."""
    r = pl.db.execute(
        "SELECT t.key, MAX(e.at) AS d FROM tickets t JOIN ticket_events e ON e.ticket_id=t.id WHERE t.project=? AND "
        "t.archived=0 AND t.status='DONE' AND e.kind='status' AND e.field='status' AND e.to_value='DONE' "
        "GROUP BY t.id HAVING d > ? ORDER BY d DESC LIMIT 1", (project, baseline)).fetchone()
    return (r[0], r[1]) if r else None


def _lead_wrote(pl, tid, since):
    """A note by the lead (evidence, or a handoff) at or after `since`."""
    q = "SELECT 1 FROM ticket_evidence WHERE ticket_id=? AND actor IN (%s) AND at>=? LIMIT 1" % ",".join("?" * len(LEAD_ACTORS))
    if pl.db.execute(q, (tid, *LEAD_ACTORS, since)).fetchone():
        return True
    q = "SELECT 1 FROM ticket_events WHERE ticket_id=? AND kind='pipeline.handoff' AND actor IN (%s) AND at>=? LIMIT 1" \
        % ",".join("?" * len(LEAD_ACTORS))
    return bool(pl.db.execute(q, (tid, *LEAD_ACTORS, since)).fetchone())


def held_guards(pl, project, exclude=None):
    """c8: a lead note on every other open ticket the lead holds, so a fresh lead can pick each one up."""
    out = []
    for t, _w, fl, _h in pl.in_flight(project):
        h = fl.get("holder")
        if t["key"] == exclude or not h or h.get("seat") != "lead":
            continue
        if not _lead_wrote(pl, t["id"], h.get("since") or 0):
            out.append(f"no lead note on {t['key']}")
    return out


def ticket_guards(pl, key):
    """c8: the closing note and evidence on the DONE ticket, and the lead's notes on the tickets it still holds.
    Names of what is missing, [] when nothing is."""
    t = pl.ts.get(key)
    out = []
    if not (pl._flow(t["id"]).get("closing") or {}).get("note"):
        out.append(f"no closing note on {key}")
    has_link = any(l for l in t.get("links") or [])
    has_ev = pl.db.execute("SELECT 1 FROM ticket_evidence WHERE ticket_id=? LIMIT 1", (t["id"],)).fetchone()
    if not (has_link or has_ev):
        out.append(f"no evidence or link on {key}")
    return out + held_guards(pl, t["project"], exclude=key)


def under(cwd, root):
    root = str(root or "").rstrip("/")
    return bool(root) and (cwd == root or str(cwd).startswith(root + "/"))


def seat_panes_running(panes, lead_pane, root, prefixes):
    """True when a live agent other than the lead is working or blocked in the project's folders (worktrees
    included) or is named after one of the project's tickets."""
    names = [re.compile(rf"^{re.escape(p)}-\d+$", re.I) for p in prefixes if p]
    for p in sources.agent_panes(panes):
        if p["pane_id"] == lead_pane or p.get("status") not in ("working", "blocked"):
            continue
        ticket = any(r.match(p.get("agent_name") or "") or r.match(p.get("label") or "") for r in names)
        if ticket or under(p.get("cwd"), root):
            return True
    return False


# ---------- reading the input box back (CC-070) ----------

SGR_RE = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_SGR_SET = re.compile(r"\x1b\[([0-9;:]*)m")


def _sgr_codes(codes):
    """The attribute codes of one SGR sequence, with extended colours collapsed. 38;2;R;G;B, 38;5;N (and the colon
    forms) carry numbers that are not attributes: read one by one, a truecolor 2 looked like "dim" and a 7 like
    "reverse", so /clear was never seen as highlighted (CC-070 review 4). A foreground colour comes out as "fg", a
    background or underline colour as nothing."""
    parts = codes.split(";") if codes else ["0"]
    i = 0
    while i < len(parts):
        c = parts[i] or "0"
        head = c.split(":")[0]
        i += 1
        if head in ("38", "48", "58"):
            if ":" not in c and i < len(parts):
                i += {"5": 2, "2": 4}.get(parts[i], 0)
            if head == "38":
                yield "fg"
            continue
        yield head


def _has_reverse(codes):
    on = False
    for c in _sgr_codes(codes):
        on = True if c == "7" else False if c in ("0", "27") else on
    return on


def strip_sgr(text):
    """The raw styled screen as plain text, locally, so the highlight and the text come from one capture."""
    return SGR_RE.sub("", str(text or ""))


def _prompt_at(plain_lines):
    return next((i for i in range(len(plain_lines) - 1, -1, -1)
                 if nightshift_mod.PROMPT_RE.match(plain_lines[i])), None)


def cursor_at_end(raw):
    """False when the input line's cursor (a reverse-video cell) sits on a character instead of after the text: Jay's
    own cursor moved into the text, so Backspace or Enter would not act on what the read-back showed."""
    lines = str(raw or "").splitlines()[-60:]
    at = _prompt_at([strip_sgr(x) for x in lines])
    if at is None:
        return False
    marks = [m for m in _SGR_SET.finditer(lines[at]) if _has_reverse(m.group(1))]
    if not marks:
        return True
    rest = lines[at][marks[-1].end():]
    cell = _SGR_SET.split(rest, 1)[0]
    return not cell.strip() and not strip_sgr(rest).strip(" │┃")


def slash_highlight(raw):
    """The command the slash menu below the input box highlights, from the raw styled capture: the one menu row that is
    not dim and carries a colour, bold or reverse. None when the menu is not open, no row or more than one row looks
    selected, or the screen cannot be parsed (fail closed)."""
    lines = str(raw or "").splitlines()[-60:]
    plain = [strip_sgr(x) for x in lines]
    at = _prompt_at(plain)
    if at is None:
        return None
    b = next((i for i in range(at + 1, len(plain)) if plain[i].strip().strip("│┃").strip()), None)
    if b is None or not nightshift_mod.BOTTOM_BORDER_RE.fullmatch(plain[b]):
        return None
    hits = []
    for i in range(b + 1, len(lines)):
        m = re.match(r"\s*/([A-Za-z0-9:_-]+)", plain[i])
        if not m:
            continue
        pre, dim, bright = lines[i][:lines[i].find("/")], False, False
        for codes in _SGR_SET.findall(pre):
            for c in _sgr_codes(codes):
                if c == "0":
                    dim = bright = False
                elif c == "2":
                    dim = True
                elif c == "22":
                    dim = False
                elif c in ("1", "7", "fg") or (c.isdigit() and (30 <= int(c) <= 37 or 90 <= int(c) <= 97)):
                    bright = True
        if bright and not dim:
            hits.append(m.group(1))
    return f"/{hits[0]}" if len(hits) == 1 else None


class _Abort(Exception):
    """A guard or read-back said no after something may have been typed: the cleanup decides what is left."""


# ---------- the supervisor ----------

class LeadReset:
    """Owned by the Daemon. `tick` runs from work_loop; `needs` is read by Daemon.state()."""

    def __init__(self, d, home=None):
        self.d = d
        self.home = home or os.path.expanduser("~")
        self.prev = {}                      # project -> (state_change_seq, at) of the previous tick
        self.lock = asyncio.Lock()
        # CC-070 limits as attributes so tests can shorten them; the production values are the constants.
        self.limit, self.confirm_for, self.poll, self.cleanup_limit = RESET_LIMIT, CONFIRM_FOR, 1.0, 10.0

    # -- settings --

    def auto(self):
        """CC-070: the automatic reset. Only JSON true counts (CC-177's rule) and only with the alerts on, so either
        flag off leaves CC-077 alert-only: no keystroke, no extra pane read, no transcript read by this code."""
        return self.enabled() and self.d.cfg.get("lead_auto_reset") is True

    def enabled(self):
        # CC-177: fail closed. bool("false") is True, so a string in config.json would switch alerts on; only JSON
        # true does, as for budget_holds and auto_merge (daemon.py).
        return self.d.cfg.get("lead_reset_alerts") is True and self.d.pipeline is not None

    def threshold(self):
        v = _count(self.d.cfg.get("lead_context_reset_tokens"))
        return v or 200000

    def _kv(self, key):
        return self.d.store.get(key, None)[0]

    # -- saved records -> Needs Jay --

    def needs(self):
        """At most one item per project, built only from saved records: never a live read. The ticket's due record
        first, then the size record, then a blocked one."""
        if not self.enabled():
            return []
        out = []
        for proj in self.d._projects():
            key = proj["key"]
            if registry.paused(key):
                continue
            lead = coordinators.canonical(proj)
            open_ = self.d.pipeline.lead_reset_open(key, self._kv(f"leadreset:baseline:{key}") or 0)
            size = self._kv(f"leadreset:size:{key}") or {}
            mark = self._kv(f"leadreset:sent:{key}") or {}
            if mark.get("phase") in ATTENTION:
                # CC-070: a keystroke was left or never confirmed; saved in the marker so it survives a restart.
                # Review 6: ccd types /clear once per session, so the text says plainly that it will not try again
                # and that Jay types /clear himself, instead of the vague "Check its pane". Review 7: "did not clear
                # it" was false when the leftover is the opener (the lead was cleared) and self-contradicting for
                # "unconfirmed", so the text says only that ccd could not confirm the clear.
                what = ("left text in its input box" if mark["phase"] == "leftover"
                        else "was sent /clear but no new session appeared")
                text = (f"Lead reset: {lead} {what}. ccd could not confirm the clear and will not type again "
                        f"for this session; type /clear in its pane yourself.")
                # Review 8: boxSession is the session the pane showed when the leftover was found. When it differs from
                # sessionId the marker went through confirmed, so the clear did happen and only the opener is left in
                # the box; telling Jay to type /clear again would be wrong. Behaviour is unchanged: nothing is retyped.
                if mark["phase"] == "leftover" and mark.get("boxSession") and mark.get("boxSession") != mark.get("sessionId"):
                    text = (f"Lead reset: {lead} was cleared, and the opener text is left in its input box. "
                            f"ccd will not type again for this session; nothing needs a second /clear.")
                out.append({"project": key, "ref": f"auto:{str(mark.get('sessionId'))[:8]}",
                            "text": text,
                            "kind": "reset_attention",
                            "gate": None, "url": None, "flags": ["lead-reset"], "status": None,
                            "since": mark.get("at")})
                continue
            items = [("due", f"after {o['key']}", o["key"], o["at"], o) for o in open_ if o["state"] == "due"]
            if size.get("state") == "due":
                k = f"context {size.get('tokens', 0) // 1000}k tokens"
                items.append(("due", k, f"size:{str(size.get('sessionId'))[:8]}", size.get("since"), size))
            if items:
                state, why, ref, at, _r = max(items, key=lambda i: i[3] or 0)
                text = (f"Lead reset due for {lead} ({why}): type /clear in its pane while it is idle with an empty "
                        f"input line")
                # CC-070 review 5: ccd types /clear at most once per session. After an abort or a backspace it did
                # not clear it and will not type again, so the text says Jay types /clear himself.
                spent = mark.get("phase") in ("aborted", "backspaced") and mark.get("sessionId") == _r.get("sessionId")
                if spent:
                    text = (f"Lead reset due for {lead} ({why}): ccd did not clear it and will not type again; "
                            f"type /clear in its pane yourself")
                elif self.auto():
                    text = (f"Lead reset due for {lead} ({why}): ccd clears it when it is idle with an empty input "
                            f"line")
                kind = "reset"
            else:
                blocked = [("blocked", f"after {o['key']}", o["key"], o["at"], o) for o in open_ if o["state"] == "blocked"]
                if size.get("state") == "blocked":
                    blocked.append(("blocked", "context size", f"size:{str(size.get('sessionId'))[:8]}",
                                    size.get("since"), size))
                if not blocked:
                    continue
                _s, why, ref, at, r = max(blocked, key=lambda i: i[3] or 0)
                text = f"Lead reset for {lead} is blocked ({why}): " + "; ".join((r.get("guards") or ["a guard"])[:6])
                kind = "reset_blocked"
            out.append({"project": key, "ref": ref, "text": text[:300], "kind": kind, "gate": None, "url": None,
                        "flags": ["lead-reset"], "status": None, "since": at})
        return out

    # -- the tick --

    async def tick(self, now=None):
        if not self.enabled():
            return
        now = time.time() if now is None else now
        async with self.lock:
            for proj in self.d._projects():
                if registry.paused(proj["key"]):
                    continue
                if self.d.night is not None and self.d.night.active(proj["key"]):
                    continue
                try:
                    # CC-070: the previous pair must be read before _project overwrites it, or the quiet check
                    # would compare the lead with itself.
                    prev = self.prev.get(proj["key"])
                    await self._project(proj, now)
                    if self.auto():
                        await self.run_reset(proj, prev, now)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — one project's failure must not stop the others
                    log.warning(json.dumps({"msg": "lead reset failed", "project": proj["key"],
                                            "error": type(e).__name__}))

    def _lead(self, proj, panes):
        d = self.d
        r = coordinators.resolution(proj, panes) if d.herdr_state["ok"] else {"state": "none"}
        if r["state"] != "ready" or not SESSION_RE.match(str(r.get("sessionId") or "")):
            return None
        row = next((p for p in sources.agent_panes(panes) if p["pane_id"] == r["paneId"]), {})
        return {"paneId": r["paneId"], "sessionId": r["sessionId"], "status": r.get("status"),
                "seq": row.get("state_change_seq"), "cwd": row.get("cwd")}

    async def _project(self, proj, now):
        d, pl, key = self.d, self.d.pipeline, proj["key"]
        base = self._kv(f"leadreset:baseline:{key}")
        if base is None:
            # Tickets that were already DONE when the alerts were switched on are old news.
            d.store.put(f"leadreset:baseline:{key}", now)
            base = now
        # One snapshot for the whole tick: a resync during the pane read must not change who counts as a seat.
        panes = list(d.panes)
        lead = self._lead(proj, panes)
        prev, self.prev[key] = self.prev.get(key), ((lead or {}).get("seq"), now)
        sid = lead["sessionId"] if lead else None

        # A new lead session means the /clear (or a restart) happened: close what was open for the old one.
        if sid:
            for o in pl.lead_reset_open(key, base):
                if o["sessionId"] and o["sessionId"] != sid:
                    self._record(key, o["key"], "cleared", {"sessionId": sid})
            size = self._kv(f"leadreset:size:{key}") or {}
            if size and size.get("sessionId") != sid and size.get("state") != "cleared":
                d.store.put(f"leadreset:size:{key}", dict(size, state="cleared", since=now))
            mark = self._kv(f"leadreset:sent:{key}") or {}
            if mark.get("phase") in ATTENTION and (mark.get("boxSession") or mark.get("sessionId")) != sid:
                d.store.put(f"leadreset:sent:{key}", dict(mark, phase="closed"))      # CC-070: a new session ends it

        target = newest_done(pl, key, base)
        tstate = (pl.lead_reset_state(target[0]) or {}).get("state") if target else None
        ticket_pending = bool(target) and tstate in (None, "blocked")
        tokens = None
        if lead:
            tokens = await asyncio.to_thread(context_tokens, sid, self._cwds(lead, coordinators.root_of(proj)),
                                             self.home)
        size = self._kv(f"leadreset:size:{key}") or {}
        over = tokens is not None and tokens >= self.threshold()
        size_pending = over and not (size.get("sessionId") == sid and size.get("state") in ("due", "cleared"))
        if not (ticket_pending or size_pending):
            if lead is not None and tokens is not None and size.get("sessionId") == sid and not over \
                    and size.get("state") in ("over", "blocked"):
                d.store.put(f"leadreset:size:{key}", dict(size, state="under", tokens=tokens))
            return

        guards = await self._session_guards(proj, lead, prev, now, panes)
        if ticket_pending:
            held = ticket_guards(pl, target[0])
            if not (guards or held):
                if self._record(key, target[0], "due", {"paneId": lead["paneId"], "sessionId": sid,
                                                        **({"tokens": tokens} if tokens is not None else {})}):
                    for o in pl.lead_reset_open(key, base):
                        if o["key"] != target[0]:
                            self._record(key, o["key"], "superseded", {"by": target[0]})
            elif now - target[1] >= BLOCK_AFTER and tstate is None:
                self._record(key, target[0], "blocked", {"sessionId": sid, "guards": guards + held})
        if size_pending:
            if size.get("sessionId") != sid or size.get("state") == "under":
                size = {"sessionId": sid, "tokens": tokens, "state": "over", "since": now}
                d.store.put(f"leadreset:size:{key}", size)
            held = held_guards(pl, key)
            if not (guards or held):
                size = dict(size, state="due", tokens=tokens, since=now)
                d.store.put(f"leadreset:size:{key}", size)
                d._event("action", "lead.reset", f"lead reset due for {key}: context size", project=key,
                         agent_id=lead["paneId"], data={"kind": "due"})
            elif size.get("state") == "over" and now - (size.get("since") or now) >= BLOCK_AFTER:
                d.store.put(f"leadreset:size:{key}", dict(size, state="blocked", guards=guards + held, tokens=tokens))
                d._event("action", "lead.reset", f"lead reset blocked for {key}: context size", project=key,
                         agent_id=lead["paneId"], data={"kind": "blocked"})

    def _record(self, project, ticket, kind, data):
        """One saved lead.reset_<kind> on the ticket, and one daemon event. False when it was already there."""
        if not self.d.pipeline.lead_reset(ticket, kind, data):
            return False
        self.d._event("action", "lead.reset", f"lead reset {kind} for {ticket}", project=project, ref=ticket,
                      data={"kind": kind})
        return True

    def _cwds(self, lead, root=None):
        return [c for c in (lead.get("cwd"), root or lead.get("root")) if c]

    async def _session_guards(self, proj, lead, prev, now, panes):
        """c10: names of what makes the lead unsafe to interrupt right now."""
        d, key = self.d, proj["key"]
        if lead is None:
            return ["lead not identified"]
        out = []
        if lead["status"] not in ("idle", "done"):
            out.append("lead is busy")
        # CC-077 review: a lead row without state_change_seq (herdr left it out) cannot show it was quiet, so it
        # counts as not quiet (fail closed) instead of None == None passing.
        if prev is None or lead["seq"] is None or prev[0] != lead["seq"] or now - prev[1] < QUIET_FOR:
            out.append("lead is not quiet")
        # Only a plainly empty box counts: a draft (False) and an unreadable or suggestion line (None) both block.
        try:
            screen = await d.herdr.read_tail(lead["paneId"], 40)
            empty = nightshift_mod.input_is_empty(
                screen["text"], named_border=d.cfg.get("named_lead_reminders") is True)
        except Exception:  # noqa: BLE001 — unreadable is not empty
            empty = None
        if empty is not True:
            out.append("draft or unreadable input line")
        if d.chat is not None and key in d.chat.waiting_conversations():
            out.append("Messages waiting")
        root = coordinators.root_of(proj)
        prefixes = [registry.prefix_of(key), *registry.legacy_of(key)]
        running = seat_panes_running(panes, lead["paneId"], root, prefixes)
        if not running:
            running = await asyncio.to_thread(transcript_active, lead["sessionId"], self._cwds(lead, root), self.home, now)
        if running:
            out.append("a seat or subagent is running")
        return out

    # ---------- CC-070: the automatic reset (lead_auto_reset) ----------

    def _mark(self, key, sid, pid, phase, box=None):
        """The saved marker kv leadreset:sent:<project>. It is written BEFORE the first keystroke, so a restart
        or a second tick can never type a second /clear for the same session, and the Needs Jay item for a leftover
        survives a restart. `sessionId` is the session that was cleared; `boxSession` is whose input box holds a
        leftover (the new session after an aborted opener)."""
        self.d.store.put(f"leadreset:sent:{key}", {"sessionId": sid, "paneId": pid, "phase": phase,
                                                   "boxSession": box or sid, "at": time.time()})

    def _ev(self, key, pid, kind, text):
        self.d._event("action", "lead.reset", text, project=key, agent_id=pid, data={"kind": kind})

    def _due_pane(self, ticket):
        """The pane a ticket's due record was saved for. pipeline._reset_fold drops it, so it is read here, read-only."""
        pl = self.d.pipeline
        try:
            r = pl.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='lead.reset_due' "
                              "ORDER BY id DESC LIMIT 1", (pl.ts._id_of(ticket),)).fetchone()
            pane = json.loads(r[0] or "{}").get("paneId") if r else None
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        return pane if isinstance(pane, str) else None

    def _due(self, proj):
        """The newest due record: {sessionId, paneId|None, at}. A ticket's record and the size record for the same session
        are one due: the marker allows one /clear per session either way."""
        key, pl = proj["key"], self.d.pipeline
        cands = [{"sessionId": o["sessionId"], "paneId": self._due_pane(o["key"]), "at": o["at"] or 0}
                 for o in pl.lead_reset_open(key, self._kv(f"leadreset:baseline:{key}") or 0)
                 if o["state"] == "due" and o.get("sessionId")]
        size = self._kv(f"leadreset:size:{key}") or {}
        if size.get("state") == "due" and size.get("sessionId"):
            cands.append({"sessionId": size["sessionId"], "paneId": None, "at": size.get("since") or 0})
        if not cands:
            return None
        best = dict(max(cands, key=lambda c: c["at"]))
        best["paneId"] = best["paneId"] or next((c["paneId"] for c in cands
                                                 if c["sessionId"] == best["sessionId"] and c["paneId"]), None)
        return best

    def _flags_ok(self, proj):
        d, key = self.d, proj["key"]
        return (self.auto() and not registry.paused(key) and not (d.night is not None and d.night.active(key))
                and not (d.chat is not None and key in d.chat.waiting_conversations()))

    async def _dyn(self, proj, pid, sid):
        """The guards that can change while a reset runs, re-run before /clear, before each Enter and before the opener:
        the flags, pause, night shift, Messages waiting, and the same pane and session still idle on a fresh resync."""
        if not self._flags_ok(proj):
            return False
        await self.d.resync("lead-reset")
        lead = self._lead(proj, list(self.d.panes))
        return bool(lead and lead["paneId"] == pid and lead["sessionId"] == sid and lead["status"] in ("idle", "done"))

    async def _send(self, key, pid, what, text=None, keys=None):
        """One keystroke call, one broker pane.input row. Only the fixed texts and keys of this file go through it."""
        self.d._broker("pane.input", key, f"lead reset {what} -> pane {pid}")
        if text is not None:
            await self.d.herdr.call("pane.send_text", {"pane_id": pid, "text": text})
        else:
            await self.d.herdr.call("pane.send_keys", {"pane_id": pid, "keys": keys})

    def _named(self):
        return self.d.cfg.get("named_lead_reminders") is True

    async def run_reset(self, proj, prev, now):
        """CC-070: clear the idle lead behind lead_auto_reset. Called by tick under LeadReset.lock right after _project;
        `prev` is the quiet pair from before this tick's own (see tick). The pane lock is taken without waiting: a Jay
        press or another sender holding it means the lead is not idle for us, so this tick skips."""
        d, key = self.d, proj["key"]
        if not d.herdr_state["ok"]:
            return
        if await self._recover(proj):
            return                      # a restart's leftover was just cleaned; that session gets no second /clear
        due = self._due(proj)
        mark = self._kv(f"leadreset:sent:{key}") or {}
        if due is None or mark.get("sessionId") == due["sessionId"]:      # one /clear per session, whatever happened to it
            return
        lead = self._lead(proj, list(d.panes))
        if lead is None or lead["sessionId"] != due["sessionId"] or \
                (due["paneId"] and due["paneId"] != lead["paneId"]):
            return
        pid = lead["paneId"]
        lock = d.pane_lock(pid)
        if lock.locked():
            return
        await lock.acquire()        # free, so it does not wait: nothing can slip in before _resetting is set
        d._resetting.add(pid)
        st = {"typed": False, "entered": False, "text": CLEAR, "sid": due["sessionId"], "box": due["sessionId"]}
        try:
            try:
                async with asyncio.timeout(self.limit):
                    await self._run_locked(proj, due, pid, prev, now, st)
            except (Exception, asyncio.CancelledError) as e:
                await self._cleanup(proj, pid, st)
                if isinstance(e, asyncio.CancelledError):
                    raise
                if not isinstance(e, _Abort):
                    log.warning(json.dumps({"msg": "lead reset stopped", "project": key, "error": type(e).__name__}))
        finally:
            d._resetting.discard(pid)       # before the release, so a sender that was waiting sees a free pane
            lock.release()

    async def _run_locked(self, proj, due, pid, prev, now, st):
        d, key, sid = self.d, proj["key"], due["sessionId"]
        await d.resync("lead-reset")
        panes = list(d.panes)
        lead = self._lead(proj, panes)
        if lead is None or lead["paneId"] != pid or lead["sessionId"] != sid or not self._flags_ok(proj):
            return
        if await self._session_guards(proj, lead, prev, now, panes):
            return
        # The marker first, then the keystroke: whatever happens next, this session never gets a second /clear.
        self._mark(key, sid, pid, "typed")
        st["typed"] = True
        await self._send(key, pid, "/clear", text=CLEAR)
        await self._read_back(key, pid, CLEAR, raw=True)
        if not await self._dyn(proj, pid, sid):
            raise _Abort("guard")
        await self._send(key, pid, "enter", keys=["Enter"])
        st["entered"] = True
        self._mark(key, sid, pid, "entered")
        self._ev(key, pid, "sent", f"lead reset sent for {key}")

        # A new session id in the same pane (coordinators rebinds it by label) is the proof /clear took effect.
        end, new = time.monotonic() + self.confirm_for, None
        while True:
            await d.resync("lead-reset")
            lead = self._lead(proj, list(d.panes))
            if lead and lead["paneId"] == pid and lead["sessionId"] != sid:
                new = lead
                break
            if time.monotonic() >= end:
                break
            await asyncio.sleep(self.poll)
        if new is None:
            self._mark(key, sid, pid, "unconfirmed")
            self._ev(key, pid, "unconfirmed", f"lead reset unconfirmed for {key}")
            return
        self._mark(key, sid, pid, "confirmed", box=new["sessionId"])

        text = self._opener(key)
        st.update(typed=False, entered=False, text=text, box=new["sessionId"])
        if not await self._dyn(proj, pid, new["sessionId"]):
            return
        screen = await d.herdr.read_tail(pid, 40)
        if nightshift_mod.box_text(screen["text"], named_border=self._named()) != "":
            return                      # not typed over anything
        # Marker before the keystroke, as for /clear: a restart before Enter finds it and cleans the opener out of the box.
        self._mark(key, sid, pid, "opener_typed", box=new["sessionId"])
        st["typed"] = True
        await self._send(key, pid, "opener", text=text)
        await self._read_back(key, pid, text, raw=False)
        if not await self._dyn(proj, pid, new["sessionId"]):
            raise _Abort("guard")
        await self._send(key, pid, "enter", keys=["Enter"])
        st["entered"] = True
        self._mark(key, sid, pid, "opened", box=new["sessionId"])
        self._ev(key, pid, "sent", f"lead reset opener sent for {key}")

    async def _read_back(self, key, pid, expect, raw):
        """Enter only after this: the box holds exactly `expect`. For /clear the slash menu must highlight /clear and
        the cursor must be after the text, read from one raw capture so the text and the highlight cannot disagree."""
        screen = await self.d.herdr.read_tail(pid, 40, strip_ansi=not raw)
        text = screen["text"]
        plain = strip_sgr(text) if raw else text
        if nightshift_mod.box_text(plain, named_border=self._named()) != expect:
            raise _Abort("read-back")
        if raw and (slash_highlight(text) != CLEAR or not cursor_at_end(text)):
            raise _Abort("menu")

    async def _cleanup(self, proj, pid, st):
        """After an abort, an error, a timeout or a cancel before Enter: look at the box once. Exactly what we typed
        -> Backspace it away. Empty -> nothing, no Needs Jay. Anything else (a draft of Jay's, a cursor inside the
        text, an unreadable screen) -> no keystroke, one Needs Jay item: his characters are never deleted."""
        key = proj["key"]
        if not st["typed"] or st["entered"]:
            return
        try:
            async def look():
                screen = await self.d.herdr.read_tail(pid, 40, strip_ansi=False)
                box = nightshift_mod.box_text(strip_sgr(screen["text"]), named_border=self._named())
                if box == "":
                    return "empty"
                if box == st["text"] and cursor_at_end(screen["text"]):
                    await self._send(key, pid, "backspace", keys=["Backspace"] * len(st["text"]))
                    return "backspaced"
                return "leftover"
            result = await asyncio.wait_for(look(), self.cleanup_limit)
        except asyncio.CancelledError:
            # A stop signal during cleanup must reach the tick (CC-070 review 4): swallowed, the tick went on to the
            # next project. What the box holds is unknown now, so it is saved as a leftover first, then it is re-raised.
            self._mark(key, st["sid"], pid, "leftover", box=st["box"])
            self._ev(key, pid, "aborted", f"lead reset aborted for {key}")
            raise
        except Exception:
            result = "leftover"
        self._mark(key, st["sid"], pid, "aborted" if result == "empty" else result, box=st["box"])
        if result != "empty":
            kind = "backspaced" if result == "backspaced" else "aborted"
            self._ev(key, pid, kind, f"lead reset {kind} for {key}")

    def _opener(self, key):
        name = registry.name_of(key)
        full = OPENER.format(name=name)
        return full if len(full) <= OPENER_MAX else OPENER.format(name=key)[:OPENER_MAX]

    async def _recover(self, proj):
        """A marker still at phase "typed" at the start of a tick is a /clear typed by a ccd that stopped before it
        knew what happened to it (restart, crash). Under both locks, look at the box once: exactly /clear -> remove it;
        entered or later -> nothing (never a second /clear for that session)."""
        d, key = self.d, proj["key"]
        mark = self._kv(f"leadreset:sent:{key}") or {}
        phase = mark.get("phase")
        if phase not in ("typed", "opener_typed"):
            return False
        pid = mark.get("paneId")
        lead = self._lead(proj, list(d.panes))
        # "opener_typed": the opener went into the NEW session's box (boxSession); same exact-match cleanup (CC-070).
        box = mark.get("sessionId") if phase == "typed" else mark.get("boxSession")
        st = {"typed": True, "entered": False, "text": CLEAR if phase == "typed" else self._opener(key),
              "sid": mark.get("sessionId"), "box": box}
        if lead is None or lead["paneId"] != pid or lead["sessionId"] != box:
            self._mark(key, st["sid"], pid, "aborted")           # the session moved on: nothing to look at
            return True
        lock = d.pane_lock(pid)
        if lock.locked():
            return True
        await lock.acquire()
        d._resetting.add(pid)
        try:
            await self._cleanup(proj, pid, st)
        finally:
            d._resetting.discard(pid)
            lock.release()
        return True
