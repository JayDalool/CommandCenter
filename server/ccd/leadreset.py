"""CC-077: alert-only lead reset.

ccd works out when a project lead's context should be cleared (a ticket reached DONE and the lead has saved its
notes, or the lead's context passed a token threshold), checks that the lead is safe to interrupt, saves "reset due"
and tells Jay and the lead once. Jay types /clear by hand. Nothing in this file, or anything it calls, types or sends
keys into a pane (c9): the only pane access is `herdr.read_tail`, and its text is used for one yes/no answer.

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


# ---------- the supervisor ----------

class LeadReset:
    """Owned by the Daemon. `tick` runs from work_loop; `needs` is read by Daemon.state()."""

    def __init__(self, d, home=None):
        self.d = d
        self.home = home or os.path.expanduser("~")
        self.prev = {}                      # project -> (state_change_seq, at) of the previous tick
        self.lock = asyncio.Lock()

    # -- settings --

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
            items = [("due", f"after {o['key']}", o["key"], o["at"], o) for o in open_ if o["state"] == "due"]
            if size.get("state") == "due":
                k = f"context {size.get('tokens', 0) // 1000}k tokens"
                items.append(("due", k, f"size:{str(size.get('sessionId'))[:8]}", size.get("since"), size))
            if items:
                state, why, ref, at, _r = max(items, key=lambda i: i[3] or 0)
                text = (f"Lead reset due for {lead} ({why}): type /clear in its pane while it is idle with an empty "
                        f"input line")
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
                    await self._project(proj, now)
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
