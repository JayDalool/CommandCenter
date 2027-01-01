"""The night shift's supervisor: keeps each project's coordinator working until its morning report says done.

The coordinator works by the /night-shift skill (skills/night-shift/SKILL.md). Claude stops when it thinks it
is finished, hits a pause or loses the thread; this module decides, once a minute and from facts only, whether
to remind it to continue:

  report "Status: complete"         → the shift ends (complete)
  morning cutoff (default 07:00)    → the shift ends (morning cutoff); nothing is typed into the pane
  coordinator working or blocked    → nothing to do (blocked: it waits on a prompt for Jay)
  idle ≥ IDLE_GRACE, last reminder ≥ NUDGE_GAP ago
     and MAX_NUDGES reminders sent  → the shift ends (reminder limit)
     and no progress after MAX_QUIET reminders in a row → the shift ends (no progress)
     otherwise                      → remind it (one fixed sentence; counted only once it was delivered)

Hard stops: MAX_NUDGES reminders per shift and the morning cutoff, whatever the coordinator does in between.
Progress is only a change of a ticket of the project or a rewrite of the morning report: "seen working" is not
progress, so a coordinator that works after every reminder without changing anything still runs out.
State lives in <night dir>/.state.json so a ccd restart resumes it.
"""
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from .config import LEGACY

# Where the coordinators write their morning reports (/night-shift skill) and the supervisor keeps its state.
NIGHT_DIR = Path(os.environ.get("CCD_NIGHT_DIR", LEGACY / "night-shift"))

IDLE_GRACE = 180       # s idle before a reminder: Claude often pauses briefly between steps
NUDGE_GAP = 600        # s between reminders
MAX_QUIET = 3          # reminders in a row with no progress → the shift ends
MAX_NUDGES = 6         # reminders in one shift, whatever happens in between → the shift ends
CUTOFF_DEFAULT = "07:00"   # local time: no reminder after it, the shift ends (CCD_NIGHT_CUTOFF=HH:MM)
REPORT_MAX = 64 * 1024
STATUS_RE = re.compile(r"^\s*Status:\s*(working|complete)\b", re.IGNORECASE)
KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
REPORT_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")   # the skill's <YYYY-MM-DD>.md: other notes in the folder (PR reviews…) are not reports
CUTOFF_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

NUDGE_WITH_REPORT = (
    "Night shift continues (Command Center): your morning report still says Status: working. Take the next item "
    "by the /night-shift rules for {project}. If nothing is left that can move without Jay, make the report's first "
    "line Status: complete and stop."
)
NUDGE_NO_REPORT = (
    "Night shift continues (Command Center): there is no morning report for this shift yet. Take the next item "
    "by the /night-shift rules for {project} and write the report as the skill says, first line Status: working. "
    "If nothing can move without Jay, write it with Status: complete and stop."
)
END_TEXT = (
    "Jay ended the night shift for {project}. Finish the step you are on safely, update the morning report "
    "(Status: complete, with what is left), and stop."
)


def _now():
    return time.time()


TOP_BORDER_RE = re.compile(r"\s*(?:[╭┌][─━]+[╮┐]|[─━]+)\s*")
BOTTOM_BORDER_RE = re.compile(r"\s*(?:[╰└][─━]+[╯┘]|[─━]+)\s*")
PROMPT_RE = re.compile(r"^\s*(?:[│┃]\s*)?(?:>|❯)(?:\s+(.*?))?\s*(?:[│┃])?\s*$")
# CC-176: `claude -n cto` puts the session name in the box's top rule ("──── cto ─"), so every named lead's empty box
# read as a draft and no Messages nudge was delivered after CC-113. The name stays strict (no space, 64 at most) so
# a pasted dashed line with words is still a draft.
NAMED_TOP_BORDER_RE = re.compile(r"\s*[─━]{3,} [A-Za-z0-9_.:-]{1,64} [─━]{1,4}\s*")


def input_is_empty(text, named_border=False):
    """True for a visibly empty input box, False for a draft, and None when the pane text is ambiguous.
    `named_border` also accepts Claude Code's session-name top rule (CC-176).
    Messages delivery always asks for it; night shift, work mode and lead reset only when `named_lead_reminders`
    is true."""
    lines = str(text or "").splitlines()[-60:]
    at = next((i for i in range(len(lines) - 1, -1, -1) if PROMPT_RE.match(lines[i])), None)
    if at is None:
        return None
    typed = (PROMPT_RE.match(lines[at]).group(1) or "").strip()
    if typed:
        # CC-113: the pane's plain text loses the dim styling that distinguishes a suggestion from a typed quote.
        return None if re.fullmatch(r'Try "[^"]+"', typed) else False

    # CC-113: a pasted line can be just ">", even inside a box. An empty prompt cannot be preceded by draft text.
    above = next((line for line in reversed(lines[:at]) if line.strip().strip("│┃").strip()), None)
    if above is not None and not TOP_BORDER_RE.fullmatch(above) \
            and not (named_border and NAMED_TOP_BORDER_RE.fullmatch(above)):
        return False
    below = next((line for line in lines[at + 1:] if line.strip().strip("│┃").strip()), "")
    return bool(BOTTOM_BORDER_RE.fullmatch(below))


def box_text(text, named_border=False):
    """CC-070: what the input box holds, as the same screen reading input_is_empty uses: the typed text of the last
    prompt line ("" for an empty box), or None when the box cannot be told apart from a multi-line draft or a pasted
    line. The line above the prompt must be the box's top rule and the next line below it its bottom rule: a draft
    whose later line is only ">" or starts with ">" has draft text above or below, so it reads as None and the lead
    reset never presses Enter or Backspace over it. The slash menu sits below the bottom rule, so it does not count."""
    lines = str(text or "").splitlines()[-60:]
    at = next((i for i in range(len(lines) - 1, -1, -1) if PROMPT_RE.match(lines[i])), None)
    if at is None:
        return None
    above = next((line for line in reversed(lines[:at]) if line.strip().strip("│┃").strip()), None)
    if above is None or not (TOP_BORDER_RE.fullmatch(above)
                             or (named_border and NAMED_TOP_BORDER_RE.fullmatch(above))):
        return None
    below = next((line for line in lines[at + 1:] if line.strip().strip("│┃").strip()), "")
    if not BOTTOM_BORDER_RE.fullmatch(below):
        return None
    return (PROMPT_RE.match(lines[at]).group(1) or "").strip()


def cutoff_after(started, hhmm=CUTOFF_DEFAULT):
    """The first local HH:MM strictly after `started` (epoch s): the shift's morning cutoff."""
    m = CUTOFF_RE.match(str(hhmm or "")) or CUTOFF_RE.match(CUTOFF_DEFAULT)
    d = datetime.fromtimestamp(started)
    c = d.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    if c <= d:
        c += timedelta(days=1)
    return c.timestamp()


class NightShift:
    def __init__(self, root, cutoff=None):
        self.root = Path(root)
        self.cutoff = cutoff or os.environ.get("CCD_NIGHT_CUTOFF") or CUTOFF_DEFAULT
        self.state = self._load()

    # ---------- state ----------

    def _path(self):
        return self.root / ".state.json"

    def _load(self):
        try:
            data = json.loads(self._path().read_text())
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in data.items() if KEY_RE.match(k) and isinstance(v, dict)} if isinstance(data, dict) else {}

    def save(self):
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._path().with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        tmp.replace(self._path())

    def get(self, project):
        return dict(self.state.get(project) or {})

    def active(self, project):
        s = self.state.get(project) or {}
        return bool(s.get("startedAt")) and not s.get("endedAt")

    def start(self, project, now=None):
        now = now or _now()
        self.state[project] = {"startedAt": now, "endedAt": None, "endReason": None, "nudges": 0, "quiet": 0,
                               "lastNudgeAt": None, "idleSince": None, "progressAt": now,
                               "cutoffAt": cutoff_after(now, self.cutoff),
                               "goLiveAt": (self.state.get(project) or {}).get("goLiveAt"),
                               "goLiveKeys": (self.state.get(project) or {}).get("goLiveKeys") or []}
        self.save()

    def end(self, project, reason, now=None):
        s = self.state.get(project)
        if not s or s.get("endedAt"):
            return False
        s.update(endedAt=now or _now(), endReason=reason)
        self.save()
        return True

    def went_live(self, project, keys=(), now=None):
        """Go Live was sent for these ticket keys (the Go Live guard reads it back)."""
        self.state.setdefault(project, {}).update(goLiveAt=now or _now(), goLiveKeys=list(keys))
        self.save()

    def nudge_text(self, project):
        """The reminder, true to what exists: a report written in this shift, or none yet."""
        s, rep = self.state.get(project) or {}, self.report(project)
        fresh = bool(rep and rep["mtime"] >= (s.get("startedAt") or 0))
        return (NUDGE_WITH_REPORT if fresh else NUDGE_NO_REPORT).format(project=project)

    # ---------- the morning report ----------

    def report(self, project):
        """The newest <YYYY-MM-DD>.md report for the project: {name, mtime, status, text} or None."""
        if not KEY_RE.match(project or ""):
            return None
        d = self.root / project
        found = []
        try:
            for f in d.iterdir():
                try:   # a report can vanish between the listing and the stat: skip it
                    if REPORT_NAME_RE.match(f.name) and not f.is_symlink() and f.is_file():
                        found.append((f.stat().st_mtime, f))
                except OSError:
                    continue
        except OSError:
            return None
        for _, f in sorted(found, key=lambda x: x[0], reverse=True):
            try:
                with open(f, "rb") as fh:
                    raw = fh.read(REPORT_MAX + 1)
                    mtime = os.fstat(fh.fileno()).st_mtime
            except OSError:
                continue   # gone or unreadable now: the next newest one
            text = raw[:REPORT_MAX].decode("utf-8", "replace")
            first = text.splitlines()[0] if text else ""
            m = STATUS_RE.match(first)
            return {"name": f.name, "mtime": mtime, "status": m.group(1).lower() if m else None,
                    "text": text + ("\n[…truncated]" if len(raw) > REPORT_MAX else "")}
        return None

    # ---------- the decision ----------

    def decide(self, project, status, activity_at=None, now=None):
        """One supervisor tick for an active project. status: the coordinator's herdr status (idle, done, working,
        blocked) or None when no coordinator is identified. Returns "nudge", "end:<reason>" or None.
        "nudge" only says one is due: the caller sends it and then calls nudged() — a reminder that was not
        delivered, or found the coordinator busy, is not counted."""
        now = now or _now()
        s = self.state.get(project)
        if not s or not s.get("startedAt") or s.get("endedAt"):
            return None
        rep = self.report(project)
        if rep and rep["status"] == "complete" and rep["mtime"] >= s["startedAt"]:
            self.end(project, "complete", now)
            return "end:complete"
        cutoff = s.get("cutoffAt") or cutoff_after(s["startedAt"], self.cutoff)
        if now >= cutoff:
            self.end(project, "morning cutoff", now)
            return "end:morning cutoff"
        progress = max(s.get("progressAt") or 0, activity_at or 0,
                       rep["mtime"] if rep and rep["mtime"] >= s["startedAt"] else 0)
        changed = progress != s.get("progressAt")
        s["progressAt"] = progress
        if status not in ("idle", "done"):
            if s.get("idleSince"):
                s["idleSince"] = None
                changed = True
            if changed:
                self.save()
            return None
        if not s.get("idleSince"):
            s["idleSince"] = now
            self.save()
            return None
        last = s.get("lastNudgeAt")
        if now - s["idleSince"] < IDLE_GRACE or (last and now - last < NUDGE_GAP):
            if changed:
                self.save()
            return None
        if s.get("nudges", 0) >= MAX_NUDGES:
            self.end(project, f"reminder limit ({MAX_NUDGES})", now)
            return "end:reminder limit"
        if self._quiet(s, progress) >= MAX_QUIET:
            self.end(project, f"no progress after {MAX_QUIET} reminders", now)
            return "end:no progress"
        if changed:
            self.save()
        return "nudge"

    @staticmethod
    def _quiet(s, progress):
        last = s.get("lastNudgeAt")
        return 0 if (not last or progress > last) else s.get("quiet", 0) + 1

    def skipped(self, project, reason, now=None):
        """A due reminder was held back (the input line was not empty). Not counted; the state keeps the last reason."""
        s = self.state.get(project)
        if s and not s.get("endedAt") and s.get("lastSkip") != reason:
            s["lastSkip"] = reason
            s["lastSkipAt"] = now or _now()
            self.save()

    def nudged(self, project, now=None):
        """A reminder reached an idle coordinator: count it."""
        now = now or _now()
        s = self.state.get(project)
        if not s or s.get("endedAt"):
            return
        s.pop("lastSkip", None)
        s.update(quiet=self._quiet(s, s.get("progressAt") or 0), lastNudgeAt=now, nudges=s.get("nudges", 0) + 1,
                 idleSince=None)
        self.save()
