"""The ticket pipeline: PLAN → BUILD → REVIEW → MERGE → VERIFY → DONE (plans/TICKET-PIPELINE-V1.md).

Durable work state lives in tasks.db (`ticket_work`, `ticket_findings`), so a new
coordinator can resume any ticket without a transcript. Every op validates the
ticket's current state and refuses (409) rather than skipping a stage; each one is
one transaction with its status change and an audit event.

Stages map onto the canonical statuses — there is no second status set:

    PLAN    INBOX PROPOSED RESEARCHING READY_TO_IMPLEMENT
    BUILD   IN_PROGRESS
    REVIEW  IN_REVIEW
    MERGE   READY_TO_MERGE
    VERIFY  VERIFYING
    DONE    DONE

Owner gates are conditional (`policy()`): a plan gate only for risky or ambiguous
tickets, a merge gate per project merge policy, UI/deploy gates from the ticket's
flags. Automatic moves come only from deterministic signals: an agent recording a
stage result through this module, or ccd's GitHub poll (PR head, CI, merge).
"""
import datetime
import hashlib
import json
import re
import subprocess
import time
import unicodedata
import zoneinfo

from . import autorelease as autorelease_mod
from . import basemerge
from . import evidence as evidence_mod
from . import flow as flow_mod
from . import github
from . import registry
from .security import board_hides, redact
from .tasks import CLOSED, PR_REF_RE, TaskError, _printable


# CC-208: a sign-off note may say it reviewed secret handling in plain words. Exact, case-sensitive phrases; to change
# the list, get Jay's approval first: the four phrases are his decision (CC-208, PR #265). security.py's redact() is untouched: each phrase is swapped for the word "reviewed"
# before redact() runs, so every secret-shaped value is still refused, including one after a phrase.
APPROVED_SIGNOFF_PHRASES = (
    "token handling was reviewed",
    "secret handling was reviewed",
    "password handling was reviewed",
    "Authorization header was reviewed",
)
# A phrase counts only whole: at the start of the note or after whitespace, and at the end of the note or before ". "
# or "; ". The space is a literal one, not \s: \s would let a newline, tab or CR LF carry a value past the phrase.
# Behaviour change: after such a sentence break the rest is checked on its own, so "token handling was reviewed. Done"
# passes where main refused "token handling" (token followed by a long word).
_APPROVED_PROSE_RE = re.compile(
    r"(?<!\S)(?:" + "|".join(re.escape(p) for p in APPROVED_SIGNOFF_PHRASES) + r")(?=[.;](?: |\Z)|\Z)")


class _ResetRefused(Exception):
    """CC-077: a lead reset record that would repeat or does not apply; the transaction is rolled back."""

STAGES = ("PLAN", "BUILD", "REVIEW", "MERGE", "VERIFY", "DONE")
STAGE_OF = {"INBOX": "PLAN", "PROPOSED": "PLAN", "RESEARCHING": "PLAN", "READY_TO_IMPLEMENT": "PLAN",
            "IN_PROGRESS": "BUILD", "IN_REVIEW": "REVIEW", "READY_TO_MERGE": "MERGE", "VERIFYING": "VERIFY",
            "DONE": "DONE"}
def _keep_plan_gate(w, blocked):
    """CC-179: a failure gate takes the single gate slot, but Jay's plan approval is still owed (planState stays
    accepted after review, so nothing else would ask for it). Record the open plan gate in `blocked` (no schema
    change) so confirm(failure) reopens it instead of closing with no gate."""
    if w["gate"] == "plan":
        return dict(blocked, planGate=w["gateReason"] or "plan approval")
    return blocked


# CC-179: where the lead may raise a size alone (after investigation, before the merge).
RAISE_STATUSES = ("RESEARCHING", "READY_TO_IMPLEMENT", "IN_PROGRESS", "IN_REVIEW", "READY_TO_MERGE")
# Where a resolved failure returns the ticket to.
RESUME_STATUS = {"PLAN": "RESEARCHING", "BUILD": "IN_PROGRESS", "REVIEW": "IN_REVIEW", "MERGE": "IN_REVIEW",
                 "VERIFY": "VERIFYING"}
PLAN_GATE_LABELS = {"security", "migration", "destructive", "architecture", "product-decision", "ambiguous",
                    "financial", "legal", "gate:plan"}
MERGE_POLICIES = ("owner", "low-risk")   # registry pipeline "merge"; "owner" is the default
AUTO_MERGE_KINDS = ("pipeline.auto_merge_held", "pipeline.auto_merged", "pipeline.auto_merge_failed")
GATES = ("plan", "merge", "ui", "deploy", "failure")
OWNER_GATES = ("plan", "ui", "deploy", "failure", "merge")
ROLE_NAMES = ("coordinator", "planner", "implementer", "reviewer", "verifier",
              "tech-reviewer", "user-reviewer", "design-reviewer",       # the flow's seats (flow.ROLE_OF)
              "security-engineer")
# CC-167: the security engineer signs off beside the flow, not as a stage seat. It may write only its own role, a
# note evidence (with its own session) and a review finding; everything else is refused, in the daemon and again in
# _tx (so a direct Pipeline call, e.g. ask or stale that write rows and return no ticket fields, cannot slip by).
SECURITY_ENGINEER = "agent:security-engineer"
SIGNOFF_OPS = ("role", "evidence", "finding")
SIGNOFF_EVENTS = ("pipeline.role", "pipeline.evidence", "pipeline.finding")
LEADS = ("jay", "agent:coordinator")          # who runs intake, edits criteria and writes the closing note
# CC-234 c3 (CC-225): the steps an agent seat writes. api.py reads a missing X-CCD-Actor as "jay", so on these steps
# only Developer Unlock proves Jay; a request with no actor header is refused, never recorded as him. Other routes keep
# today's default until Phase 2 actor tokens (Jay's decision on CC-225).
AGENT_SEAT_OPS = ("handoff", "role", "verify", "plan", "evidence", "finding", "review", "plan-review", "user-check")
# CC-071: a branch that is not KEY-<slug> (a repo-native name such as SamVision's SV-118-*) may start a ticket only
# when the lead pinned the ticket to a PR. The name still has to be safe to hand to git, a worktree and `git log`.
NATIVE_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,99}){0,2}")
PIN_STATUSES = ("READY_TO_IMPLEMENT", "IN_PROGRESS")


def native_branch_problem(branch, base=None):
    """Why a repo-native branch name is refused, or None. Refs and base branches would let `start` name the wrong
    thing (HEAD, origin/x, refs/heads/x are not task branches); .lock and .. are git-invalid or traversal."""
    if not isinstance(branch, str) or not NATIVE_BRANCH_RE.fullmatch(branch):
        return "the branch name has characters or a shape ccd will not accept"
    segs = branch.split("/")
    if segs[0].lower() in ("refs", "heads", "remotes", "origin"):
        return "the branch name starts like a git ref, not a task branch"
    if ".." in branch or any(x.endswith(".lock") or x.endswith(".") for x in segs):
        return "the branch name is not valid for git"
    if branch.lower() in ("head", "main", "master") or (base and branch.lower() == str(base).lower()):
        return "that is the base branch, not a task branch"
    return None


USER_REVIEWERS = ("agent:user-reviewer", "agent:design-reviewer")
CRITERION_ID_RE = re.compile(r"^c[0-9]{1,3}$")
CRITERION_ID_MAX = 999
# CC-121: early versions could store longer IDs. They still count in the allocation floor and a draft's base.
CRITERION_HISTORY_ID_RE = re.compile(r"c(?:[0-9]{1,3}|[1-9][0-9]{3,})")
MAX_REVIEW_CYCLES = 2
# CC-076: who can own a blocked ticket's next step (the seat names of FLOW.md, plus Jay). A fixed list, checked on
# its own, so "owner" can never be free text that a reader mistakes for a decision.
OWNERS = ("lead", "investigator", "tech-reviewer", "developer", "user-reviewer", "code-reviewer", "verifier", "jay")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")   # the full PR head commit: no prefix can match another head
SLUG_RE = r"[a-z0-9][a-z0-9-]{0,60}"
META_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/@+-]{0,79}$")
CATEGORY_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


# Every ticket has a priority and a due date once it is through intake (Jay, 2026-11-15). The lead picks the priority;
# the due date is the lead's or, when it gives none, so many days from intake by size. Work mode orders by both.
PRIORITY_SET = ("URGENT", "HIGH", "MEDIUM", "LOW")
DUE_DAYS = {"small": 2, "standard": 5, "risky": 10}
DUE_TZ = zoneinfo.ZoneInfo("America/Winnipeg")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _end_of(day):
    """23:59 local on a date: a ticket due that day is overdue only from the next morning."""
    return datetime.datetime(day.year, day.month, day.day, 23, 59, tzinfo=DUE_TZ).timestamp()


def clean_priority(v):
    if v not in PRIORITY_SET:
        raise TaskError(400, f"priority must be one of {', '.join(PRIORITY_SET)}")
    return v


def clean_owner(v):
    """The seat that owns a blocked ticket's next step, or None when none is given."""
    if v in (None, ""):
        return None
    if v not in OWNERS:
        raise TaskError(400, f"owner must be one of {', '.join(OWNERS)}")
    return v


def clean_due(v, at):
    """A due date given as YYYY-MM-DD (local), as the end of that day; refused when it is already past."""
    if not isinstance(v, str) or not DATE_RE.match(v):
        raise TaskError(400, "due is a date, YYYY-MM-DD")
    try:
        day = datetime.date.fromisoformat(v)
    except ValueError:
        raise TaskError(400, "The due date must be a real calendar date.") from None
    if day < datetime.datetime.fromtimestamp(at, DUE_TZ).date():
        raise TaskError(400, f"due {v} is already past")
    return _end_of(day)


def due_by_size(size, at):
    return _end_of(datetime.datetime.fromtimestamp(at, DUE_TZ).date() + datetime.timedelta(days=DUE_DAYS[size]))


def _now():
    return time.time()


def stage_of(status):
    return STAGE_OF.get(status)


def policy(ticket, project_key=None):
    """Which owner gates this ticket needs. Derived from flags, labels, type and the project registry."""
    labels = set(ticket.get("labels") or [])
    # tasks.get() reports flags as needs_jay …; accept the label spelling (needs:jay) too.
    flags = {f.replace(":", "_").replace("-", "_") for f in ticket.get("flags") or []}
    reasons = sorted(labels & PLAN_GATE_LABELS)
    if "needs_jay" in flags:
        reasons.append("needs Jay")
    if "needs_legal" in flags:
        reasons.append("needs legal")
    if ticket.get("type") in ("SECURITY", "LEGAL"):
        reasons.append(ticket["type"].lower())
    merge = registry.pipeline_of(project_key or ticket.get("project")).get("merge", "owner")
    if merge not in MERGE_POLICIES:     # the retired "auto", or a typo: Jay accepts
        merge = "owner"
    return {
        "plan": "owner" if reasons else "auto",
        "planReasons": reasons,
        "merge": merge,
        "ui": "needs_ui_review" in flags or ticket.get("type") == "DESIGN" or "ui" in labels,
        "deploy": "needs_deploy" in flags,
        # CC-112: what ccd read of the PR's changed files (flow.surface_read), for flow.route. Only the ticket's own
        # stored read counts; a ticket dict without one owes the check, as a ticket the poll has not read yet does.
        "surface": ticket.get("userSurface"),
        # CC-082: the project has approval tiers (the technical reviewer records Tier 1 or 2). Read by plan_review
        # and the Work panel; never changes a gate by itself.
        "tiers": bool(registry.pipeline_of(project_key or ticket.get("project")).get("plan_tiers")),
    }


_TIER_TIERS = {"1": 1, "2": 2, "unsure": None}

# CC-082 (Jay's answer 307): Tier 1 is only an explicit list of file types in existing folders, read on the plan exactly
# as it was recorded. A folder part or a file name starts with a letter, digit or _ and holds only letters, digits and
# . _ - @ +: no space, control character, backslash, comma, glob, brace or note, so nothing needs guessing or repairing.
_PART_RE = r"[A-Za-z0-9_][A-Za-z0-9._@+-]*"
TIER1_ENTRY_RE = re.compile(rf"^({_PART_RE}(?:/{_PART_RE})*)/({_PART_RE})$")
# A folder that can hold migrations is never Tier 1, whatever else the plan says (GYST keeps them in migrations/).
MIGRATION_DIRS = frozenset({"migrations", "migration", "migrate", "alembic"})
# Agent instruction files steer agents wherever they sit, so they are Tier 2 at any depth and in any case. The tier2_paths
# globs anchor AGENTS.md and CLAUDE.md at the root, so docs/AGENTS.md slipped through as Tier 1 (CC-082, Codex 4).
INSTRUCTION_NAMES = frozenset({"agents.md", "claude.md", "skill.md", "gemini.md", "agent.md", "agents.override.md",
                               "claude.local.md"})


def _folders_in_tree(project, folders):
    """The folders that exist in the project's checkout at origin's default branch (git objects, not the working tree,
    which a branch can change). Anything unreadable gives an empty set, so the ticket is Tier 2."""
    root = (registry.PROJECTS.get(project) or {}).get("root")
    if not root or not folders:
        return set()
    try:
        head = subprocess.run(["git", "-C", root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"],
                              capture_output=True, text=True, timeout=10)
        ref = head.stdout.strip()
        if head.returncode or not ref:
            return set()
        names = sorted(folders)
        out = subprocess.run(["git", "-C", root, "cat-file", "--batch-check"], capture_output=True, text=True,
                             timeout=10, input="".join(f"{ref}:{f}\n" for f in names))
        lines = out.stdout.splitlines()
        if out.returncode or len(lines) != len(names):
            return set()
        return {n for n, line in zip(names, lines) if line.split()[1:2] == ["tree"]}
    except (OSError, subprocess.SubprocessError):
        return set()


def _not_plain_files(project, entries):
    """The entries that exist at origin's default branch as anything but a regular file (a symlink, a submodule), or
    None when the tree cannot be read. _folders_in_tree only proves the folders are trees; the last path part can still
    be a symlink to a rail (docs/x.md -> ../AGENTS.md), so it is read here too (CC-082, Codex). A new file is not in the
    tree yet and is fine."""
    root = (registry.PROJECTS.get(project) or {}).get("root")
    if not root:
        return None
    try:
        head = subprocess.run(["git", "-C", root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"],
                              capture_output=True, text=True, timeout=10)
        ref = head.stdout.strip()
        if head.returncode or not ref:
            return None
        out = subprocess.run(["git", "-C", root, "ls-tree", "-z", ref, "--", *sorted(entries)],
                             capture_output=True, text=True, timeout=10)
        if out.returncode:
            return None
        bad = set()
        for rec in out.stdout.split("\0"):
            meta, _, path = rec.partition("\t")
            if path and meta.split()[:1] not in (["100644"], ["100755"]):
                bad.add(path)
        return bad
    except (OSError, subprocess.SubprocessError):
        return None


def _under(folder, listed):
    return any(folder == f or folder.startswith(f + "/") for f in listed)


def tier1_refusal_paths(project, raw, exts, rails, allow, deny=()):
    """Why the plan's recorded affected entries are not all Tier 1, else None. Tier 1 needs every entry to be a plain
    <folder>/<name>.<ext> with an allowed ext, in a folder that exists in the project's checkout and is neither a
    migrations folder nor a rail. Anything else (an odd entry, an unreadable tree) is Tier 2 (CC-082, answer 307)."""
    from . import merge_policy      # here: merge_policy imports pipeline
    if not isinstance(raw, list) or not raw:
        return "the plan lists no affected files as recorded, so a Tier 2 path cannot be ruled out"
    folders = set()
    for e in raw:
        shown = str(e)[:80]
        m = TIER1_ENTRY_RE.fullmatch(e) if isinstance(e, str) else None
        if not m or ".." in e:
            return f"{shown!r} is not a plain <folder>/<name>.<ext> path"
        folder, name = m.groups()
        if "." not in name or name.rsplit(".", 1)[1] not in exts:
            return f"{shown} is not a file type on the Tier 1 list"
        if name.lower() in INSTRUCTION_NAMES:
            return f"{shown} is an agent instruction file, Tier 2 in any folder"
        if MIGRATION_DIRS & {part.lower() for part in folder.split("/")}:
            return f"{shown} is in a migrations folder"
        for pat in rails:
            if re.match("^" + merge_policy._glob(pat.lower()) + "$", e.lower()):
                return f"{shown} is Tier 2 ({pat})"
        # Jay's answer 416: a folder is Tier 1 only when it is a listed folder or below one, whole path parts only
        # (docs-x/ and tests2/ are not docs/ or tests/), and not at or below a folder named as an exception.
        if not _under(folder, allow) or _under(folder, deny):
            return f"{shown} is not in a folder on the project's Tier 1 list"
        folders.add(folder)
    missing = sorted(folders - _folders_in_tree(project, folders))
    if missing:
        return f"{missing[0]} is not a folder in the project's checkout at origin's default branch"
    linked = _not_plain_files(project, raw)
    if linked is None:
        return "the project's checkout at origin's default branch could not be read"
    if linked:
        return f"{sorted(linked)[0]} is a symlink or other non-regular file in the project's checkout"
    return None


def _small_tier2_trigger(t):
    # A label is the same label however it is spelled: customer_facing and customer-facing are one (CC-082, Codex 3).
    labels = {str(x).lower().replace("_", "-") for x in t.get("labels") or []}
    if t.get("type") in ("FEATURE", "DESIGN"):
        return f"a {t['type'].lower()} ticket"
    hit = sorted(labels & {"feature", "new-screen", "customer-facing", "customer", "migration", "auth", "privacy"})
    return f"the {hit[0]} label" if hit else None


def tier2_paths_of(project):
    return tuple(registry.pipeline_of(project).get("tier2_paths") or ())


def tier1_folders_of(project):
    pol = registry.pipeline_of(project)
    return tuple(pol.get("tier1_folders") or ()), tuple(pol.get("tier1_not") or ())


def tier1_exts_of(project):
    return tuple(registry.pipeline_of(project).get("tier1_exts") or ())


CLOSED_STATUSES = ("DONE", "DENIED", "CANCELLED")
HOLDING_GATES = ("plan", "failure")       # jay_first: Jay's decisions that hold a ticket (questions too)
STALE_OPTIONS = ("Cancel it", "Keep it")   # the task check's question; "Cancel it" cancels the ticket
# CC-085: the weekly "Still needed?" list. A ticket question was tried first and rejected: it became a start gate, hid
# real plan/failure holds and tangled with answer delivery. The list is a Messages line only and writes no question.
SWEEP_QUIET = 5 * 86400    # no recorded progress for this long
SWEEP_EVERY = 7 * 86400    # one list per week; the last list's Messages row is the stamp (Chat.last_at), so a restart does not resend it
# The ten stages Jay sees (spec §24). The canonical statuses stay as they are underneath.
VISIBLE_STAGES = ("Planning", "Implementing", "Reviewing", "UI Testing", "Verifying", "Ready to Merge", "Deploying",
                  "Needs Jay", "Blocked", "Closed")


def visible_stage(t, w=None):
    """One of VISIBLE_STAGES for a ticket and (optionally) its work state."""
    w = w or {}
    st = t["status"]
    gate = w.get("gate")
    if st in CLOSED_STATUSES:
        return "Closed"
    if st == "BLOCKED" or gate == "failure":
        return "Blocked"
    if w.get("openQuestions") or gate in ("plan", "merge", "ui", "deploy"):
        return "Needs Jay"
    flags = set(t.get("flags") or [])
    if "needs_jay" in flags and st in ("INBOX", "PROPOSED"):
        return "Needs Jay"
    d = w.get("deploy") or {}
    if d.get("approvedAt") and not d.get("result"):
        return "Deploying"
    stage = STAGE_OF.get(st)
    if stage == "PLAN":
        return "Planning"
    if stage == "BUILD":
        return "Implementing"
    if stage == "REVIEW":
        return "Reviewing"
    if stage == "MERGE":
        return "Ready to Merge"
    if stage == "VERIFY":
        pol = w.get("policy") or policy(t)
        return "UI Testing" if pol["ui"] and not w.get("verification") else "Verifying"
    return "Planning"


def needs_acceptance(t, w):
    """Gate 3 — Jay accepts before a merge when the project says so ("owner"), the change is user-facing or UI,
    the ticket is flagged needs:jay, or its plan changed after it was approved (a re-plan). A "low-risk"
    project needs no acceptance up front: ccd's classifier decides at merge time and opens the merge gate
    itself (Pipeline.hold_merge) when the PR does not qualify."""
    pol = policy(t)
    flags = {f.replace(":", "_").replace("-", "_") for f in t.get("flags") or []}
    return pol["merge"] == "owner" or pol["ui"] or "needs_jay" in flags or "owner:accept" in (w.get("confirmed") or [])


# Letters and symbols that Slack (like most fonts) draws as nothing: Hangul fillers, the braille blank, Khmer vowels.
BLANK_CHARS = frozenset("\u115f\u1160\u3164\uffa0\u2800\u180e\u17b4\u17b5")
UNSHOWN_CATEGORIES = ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp", "Mn", "Me")


def unshown(text):
    """The first character of `text` that a reader may not see, or None: control and format characters (zero-width,
    bidirectional controls, tag characters), private-use, unassigned and surrogate code points, line and paragraph
    separators, combining marks (variation selectors among them) and the blank letters above. Line breaks and tabs
    are shown. Text Jay approves from Slack must have none: the approval covers what he could read."""
    for ch in unicodedata.normalize("NFC", str(text or "")):   # an accent typed as a combining mark is shown
        if ch in "\n\t":
            continue
        if ch in BLANK_CHARS or unicodedata.category(ch) in UNSHOWN_CATEGORIES:
            return ch
    return None


def _text(v, limit, field, multiline=True):
    return _printable(str(v if v is not None else "").strip(), limit, field, multiline)


def _list(v, field, items=20, limit=500):
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or len(v) > items:
        raise TaskError(400, f"{field} must be a list of at most {items} items")
    return [x for x in (_text(i, limit, field, multiline=False) for i in v) if x]


def clean_plan(raw):
    if not isinstance(raw, dict):
        raise TaskError(400, "plan must be an object")
    plan = {"summary": _text(raw.get("summary"), 2000, "summary"),
            "requirements": _list(raw.get("requirements"), "requirements"),
            "approach": _text(raw.get("approach"), 4000, "approach"),
            "affected": _list(raw.get("affected"), "affected", 40, 300),
            # The entries exactly as sent: cleaning above trims, drops blanks and stringifies, which would turn an odd
            # entry into a plain one. Tier 1 reads only this copy (CC-082, Codex 3 finding 1).
            "affectedRaw": raw.get("affected"),
            "risk": _text(raw.get("risk"), 1000, "risk"),
            "tests": _list(raw.get("tests"), "tests"),
            "questions": _list(raw.get("questions"), "questions"),
            # The investigator's part (the flow): did it reproduce, and what it found before choosing an approach.
            "reproduced": raw.get("reproduced") if raw.get("reproduced") in ("yes", "no", "na") else None,
            "findings": _list(raw.get("findings"), "findings")}
    if raw.get("reproduced") not in (None, "", "yes", "no", "na"):
        raise TaskError(400, "reproduced is yes, no or na")
    if not plan["summary"]:
        raise TaskError(400, "a plan needs a summary")
    return plan


def plan_digest(plan):
    """A plan's identity for an approval made elsewhere (a Slack DM showed it): any change to it changes this."""
    return hashlib.sha256(json.dumps(plan or {}, sort_keys=True).encode()).hexdigest()[:16]


def _merge_ok(confirmed, head):
    """Jay's merge authorisation is for one head: it is recorded as merge:<sha>."""
    return bool(head) and f"merge:{head}" in confirmed


def _no_merge(confirmed):
    return [g for g in confirmed if g != "merge" and not g.startswith("merge:")]


def _trim(v):
    """A session name as compared: surrounding whitespace never makes a session a different one (CC-072)."""
    return v.strip() if isinstance(v, str) else v


def _meta(v, field):
    if v in (None, ""):
        return None
    if not isinstance(v, str) or not META_RE.match(v):
        raise TaskError(400, f"{field} must be a short name (letters, digits, . _ : / @ + -)")
    return v


def clean_criteria(raw, old=(), at=None, by=None, floor=0):
    """The acceptance checklist after an edit. `raw` is a list of texts or {id, text}: an item with a known id keeps
    its state unless its text changed (then it is open again); an item without an id is new. Items left out are
    removed. A dict {"new": true, "text": ...} is always a new criterion, even when its text equals an existing one
    (CC-100: remove a passed row and add the same words in one save must not bring its id and Passed state back; a bare
    text keeps matching an existing criterion for older callers). State is never set here: only the user check sets it. `floor` is the highest id number ever used on the
    ticket: without it, removing the top criterion and adding another later reuses its id, and the history (which
    names criteria by id, CC-100) would then use one id for two criteria."""
    if raw is None:
        return list(old)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > flow_mod.MAX_CRITERIA:
        raise TaskError(400, f"criteria must be a list of at most {flow_mod.MAX_CRITERIA} items")
    have = {c["id"]: c for c in old}
    used = [int(c["id"][1:]) for c in old if CRITERION_HISTORY_ID_RE.fullmatch(c.get("id") or "")]
    nxt = max(max(used, default=0), floor) + 1
    out, seen = [], set()
    for item in raw:
        fresh = isinstance(item, dict) and item.get("new") is True and item.get("id") is None
        cid, text = (None, item) if isinstance(item, str) else \
            ((item.get("id"), item.get("text")) if isinstance(item, dict) else (None, None))
        if text is None:
            raise TaskError(400, "each criterion is text or {id, text}")
        text = _text(text, 300, "criterion", multiline=False)
        if not text:
            raise TaskError(400, "a criterion needs text (1-300 characters)")
        if cid is None and not fresh:     # a bare text that is already on the list keeps that criterion (its id and state)
            cid = next((c["id"] for c in old if c["text"] == _text(text, 300, "criterion", multiline=False)
                        and c["id"] not in seen), None)
        if cid is not None:
            if (isinstance(cid, str) and CRITERION_HISTORY_ID_RE.fullmatch(cid)
                    and not CRITERION_ID_RE.fullmatch(cid)):
                raise TaskError(400, "Remove criterion IDs above c999 before saving.")
            if cid not in have or cid in seen:
                raise TaskError(400, f"no criterion {str(cid)[:20]} on this ticket")
            c = dict(have[cid])
            if c["text"] != text:
                c.update(text=text, state="open", by=None, at=None, head=None)
        else:
            if nxt > CRITERION_ID_MAX:
                raise TaskError(400, "This ticket cannot add criteria with IDs above c999.")
            c = {"id": f"c{nxt}", "text": text, "state": "open", "by": None, "at": None, "head": None}
            nxt += 1
        seen.add(c["id"])
        out.append(c)
    return out


def _protected_read(pr):
    """CC-193: what ccd read of one PR's changed files, kept for the protected-path rule: {head, ref, paths, unknown,
    unread}. `unknown` is True unless the list is complete (under gh's 100-file cap) and every file is plainly added or
    modified at a safe path: a rename, copy or delete shows only one of its two paths, and a missing change type says
    nothing, so each counts as possibly protected."""
    pr = pr or {}
    head = pr.get("head")
    if not head:
        return None
    rec = {"head": head, "ref": pr.get("ref"), "paths": [], "unknown": False}
    files = pr.get("files")
    if not isinstance(files, list) or not files or pr.get("filesComplete") is not True or len(files) >= 100:
        return dict(rec, unknown=True, unread=True)
    from . import merge_policy      # here: merge_policy imports pipeline
    for x in files:
        path, change = (x.get("path"), x.get("changeType")) if isinstance(x, dict) else (x, None)
        if not merge_policy.safe_path(path):
            rec["unknown"] = True
            continue
        rec["paths"].append(path)
        if change not in merge_policy.GOOD_CHANGES:
            rec["unknown"] = True
    return rec


def _protected_hits(paths, patterns):
    """The paths a protected glob matches. As the engine (autonomy._matches): a pattern with "/" is anchored at the
    root, one without matches the name at any depth; CC-193 adds case-insensitivity, so Server/CCD/x.py and agents.md
    cannot slip past on a case-insensitive checkout."""
    from . import merge_policy      # here: merge_policy imports pipeline
    rx = [re.compile((r"^" if "/" in p else r"^(?:.*/)?") + merge_policy._glob(p) + "$", re.IGNORECASE)
          for p in patterns]
    return [p for p in paths if any(r.match(p) for r in rx)]


class Pipeline:
    """Ops over one TaskStore. Methods return (ticket, changes, events)."""

    def __init__(self, store):
        self.ts = store
        self.db = store.db
        # Whether ccd's auto-merge is switched on (config.json `auto_merge`, set by the daemon). While it is off,
        # a "low-risk" project behaves like "owner": a ready PR opens a merge gate for Jay.
        self.auto_merge = False
        # CC-193: project -> the globs a PR may not change without a security sign-off at its head (set by the daemon from
        # the policy profile). [] = the project lists none; None = unknown (missing or invalid profile: hold). The
        # attribute None (a bare Pipeline) = no gate at all, so tests that do not set it behave as before.
        self.protected_paths = None
        self._carrying = None     # CC-192: (ticket id, H0, Hn, via heads) while a base-merge carry is being applied in this poll
        # The release window (ccd/release.py, set by the daemon): a live project's live deploys wait for it.
        self.releases = None
        # CC-128: reads the auto-deploy switch (ccd/autodeploy.py Switch.read, set by the daemon). None = no policy,
        # so no automatic record is ever written or honoured.
        self.auto_authority = None
        # CC-116: what TaskStore.update settled after its COMMIT, as (ticket, changes, events), for the daemon to
        # announce (Daemon._announce empties it). Filled only after the commit: a rolled-back edit leaves nothing.
        self.settled = []
        store.after_update = self._after_update
        store.update_settled = self._update_settled

    # ---------- reading ----------

    def _row(self, tid):
        r = self.db.execute("SELECT plan, plan_state, gate, gate_reason, confirmed, worktree, roles, review_verdict, "
                            "review_head, review_cycles, verification, handoff, blocked, merge, updated_at, review_pr, "
                            "writer, checkpoint, deploy, released FROM ticket_work WHERE ticket_id=?", (tid,)).fetchone()
        if not r:
            return None
        j = lambda v, d: json.loads(v) if v else d  # noqa: E731
        return {"plan": j(r[0], {}), "planState": r[1], "gate": r[2], "gateReason": r[3], "confirmed": j(r[4], []),
                "worktree": r[5], "roles": j(r[6], {}),
                "review": {"verdict": r[7], "head": r[8], "cycles": r[9], "pr": r[15]},
                "verification": j(r[10], None), "handoff": j(r[11], None), "blocked": j(r[12], None),
                "merge": j(r[13], None), "updatedAt": r[14], "writer": r[16], "checkpoint": j(r[17], None),
                "deploy": j(r[18], None), "released": j(r[19], None)}

    FLOW_EMPTY = {"size": None, "requirements": [], "criteria": [], "planReview": None, "userCheck": None,
                  "closing": None, "rounds": {}, "reviewDue": None, "staleAt": None}

    def _flow(self, tid):
        """The ticket's flow row (migration 14), or the empty one."""
        if not self._has_flow():
            return dict(self.FLOW_EMPTY, rounds={})
        r = self.db.execute("SELECT size, requirements, criteria, plan_review, user_check, closing, rounds, review_due, "
                            "stale_at FROM ticket_flow WHERE ticket_id=?", (tid,)).fetchone()
        if not r:
            return dict(self.FLOW_EMPTY, rounds={})
        j = lambda v, d: json.loads(v) if v else d  # noqa: E731
        return {"size": r[0], "requirements": j(r[1], []), "criteria": j(r[2], []), "planReview": j(r[3], None),
                "userCheck": j(r[4], None), "closing": j(r[5], None), "rounds": j(r[6], {}), "reviewDue": r[7],
                "staleAt": r[8]}

    def _has_flow(self):
        """False on a file older than migration 14 (the migration drill drives today's code over older schemas)."""
        return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ticket_flow'").fetchone())

    FLOW_COLS = ("size", "requirements", "criteria", "plan_review", "user_check", "closing", "rounds", "review_due",
                 "stale_at")

    def _flow_set(self, tid, at, **cols):
        """Write flow columns inside the caller's transaction (creating the row the first time)."""
        bad = set(cols) - set(self.FLOW_COLS)
        if bad:
            raise ValueError(f"unknown flow columns {bad}")
        self.db.execute("INSERT OR IGNORE INTO ticket_flow(ticket_id, updated_at) VALUES (?,?)", (tid, at))
        if cols:
            vals = [v if v is None or isinstance(v, (str, int, float)) else json.dumps(v) for v in cols.values()]
            self.db.execute(f"UPDATE ticket_flow SET {', '.join(f'{c}=?' for c in cols)}, updated_at=? WHERE ticket_id=?",
                            (*vals, at, tid))

    def _pol(self, t, f):
        """policy(t) with the surface read stored in this transaction's own flow row, so a read written a moment ago
        by the poll decides the same step (the ticket dict `t` was fetched before it)."""
        return policy(dict(t, userSurface=(f.get("rounds") or {}).get("surface")))

    def _events(self, tid):
        return self.db.execute("SELECT at, actor, kind, field, from_value, to_value, data FROM ticket_events "
                               "WHERE ticket_id=? ORDER BY id", (tid,)).fetchall()

    def _children(self, tid):
        """{total, done, open: [keys]} of the ticket's children (archived ones left out)."""
        rows = self.db.execute("SELECT key, status FROM tickets WHERE parent_id=? AND archived=0 ORDER BY number",
                               (tid,)).fetchall()
        return {"total": len(rows), "done": sum(1 for _k, st in rows if st == "DONE"),
                "open": [k for k, st in rows if st not in CLOSED_STATUSES]}

    def flow_of(self, key, t=None, w=None, now=None):
        """(flow, handoffs) for one ticket: flow.view over what is recorded."""
        t = t or self.ts.get(key)
        tid = t["id"]
        if w is None:
            w = self.work_row(tid)
        f = self._flow(tid)
        kids = self._children(tid)
        return flow_mod.view(t, w, f, self._events(tid), self._pol(t, f), len(kids["open"]), now)

    def work_row(self, tid):
        """The work row with open questions counted (what flow.view reads), or the empty one."""
        w = self._row(tid) or self._empty_work()
        w["openQuestions"] = self.db.execute("SELECT COUNT(*) FROM ticket_questions WHERE ticket_id=? AND "
                                             "answered_at IS NULL", (tid,)).fetchone()[0]
        return w

    @staticmethod
    def _empty_work():
        return {"plan": {}, "planState": "none", "gate": None, "gateReason": None, "confirmed": [],
                "worktree": None, "roles": {}, "review": {"verdict": None, "head": None, "cycles": 0, "pr": None},
                "verification": None, "handoff": None, "blocked": None, "merge": None, "updatedAt": None,
                "writer": None, "checkpoint": None, "deploy": None, "released": None}

    DEV_ROLES = ("planner", "implementer", "reviewer", "verifier")

    def recorded(self, ids):
        """{ticket id: {"roles", "review"}} for the tickets that have pipeline work, in ONE query.

        Only what a pipeline step recorded: roles by name (model + time), and the review verdict/head.
        """
        ids = list(ids)
        out = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for tid, roles, verdict, head in self.db.execute(
                    "SELECT ticket_id, roles, review_verdict, review_head FROM ticket_work WHERE ticket_id IN (%s)"
                    % ",".join("?" * len(chunk)), chunk).fetchall():
                have = json.loads(roles) if roles else {}
                out[tid] = {"roles": {r: {"model": have[r].get("model"), "at": have[r].get("at")}
                                      for r in self.DEV_ROLES if isinstance(have.get(r), dict)},
                            "review": {"verdict": verdict, "head": head} if verdict or head else None}
        return out

    def work(self, key):
        """Everything a coordinator needs to resume this ticket, in one object."""
        t = self.ts.get(key)
        tid = self.ts._id_of(key)
        w = self._row(tid) or self._empty_work()
        stage = stage_of(t["status"]) or ((w.get("blocked") or {}).get("stage") if t["status"] == "BLOCKED" else None)
        findings = [{"at": a, "source": s, "scope": sc, "category": c, "summary": m, "head": h} for a, s, sc, c, m, h in
                    self.db.execute("SELECT at, source, scope, category, summary, head FROM ticket_findings "
                                    "WHERE ticket_id=? ORDER BY id", (tid,)).fetchall()]
        prs = [link["ref"] for link in t.get("links") or [] if link.get("provider") == "github" and link.get("kind") == "pr"]
        questions = self.questions(tid)
        evidence = [{"id": i, "at": a, "actor": ac, "stage": st, "kind": k, "ref": ref, "note": n}
                    for i, a, ac, st, k, ref, n in self.db.execute(
                        "SELECT id, at, actor, stage, kind, ref, note FROM ticket_evidence WHERE ticket_id=? ORDER BY id",
                        (tid,)).fetchall()]
        # CC-180: priority and dueAt were missing here, so `pipeline_cli work` read None for a ticket intake had set.
        out = dict(w, key=t["key"], status=t["status"], stage=stage, branch=t.get("branch"), prs=prs,
                   priority=t.get("priority"), dueAt=t.get("dueAt"),
                   policy=policy(t), stages=self._stages(t["status"], stage), findings=findings,
                   questions=questions, openQuestions=sum(1 for q in questions if q["answer"] is None),
                   evidence=evidence)
        out["visibleStage"] = visible_stage(t, out)
        d = out.get("deploy") or {}
        if d.get("env") == "live" and d.get("requestedAt") and not d.get("result") and not d.get("urgent"):
            # Worked out on every read: a missed window, or a project marked live after the request, moves it.
            out["deploy"] = dict(d, heldUntil=self._held(t, out, _now()))
        f = self._flow(tid)
        out.update(size=flow_mod.shown_size(f["size"], out["policy"]), requirements=f["requirements"],
                   criteria=f["criteria"], planReview=f["planReview"], userCheck=f["userCheck"], closing=f["closing"])
        events = self._events(tid)
        out["planReviews"] = self._plan_reviews(events)
        out["securitySignoffs"] = self._security_signoffs(tid, events)
        out["securityGate"] = self._security_gate(tid, t, (w.get("review") or {}).get("head"),
                                                  self._gate_head(t, w, f, events))
        out["flow"], out["handoffs"] = flow_mod.view(t, out, f, events, out["policy"],
                                                     len(self._children(tid)["open"]))
        # CC-140: receipts are events, never part of `deploy` (which resets on replan/rework and means "in progress").
        out["liveReleases"] = self._live_releases(events)
        # CC-077 c7/c8: what a lead rebuilding from the ticket needs to see: is a /clear due or blocked, and why.
        lr = self.lead_reset_state(key)
        out["leadReset"] = {k: lr[k] for k in ("state", "guards", "at")} if lr else None
        return out

    def _security_signoffs(self, tid, events):
        """CC-167: the security engineer's sign-offs, oldest first: its evidence note joined by row id to the event
        that carries the seat and session. CC-193: head and result come from the event's data, never from the note
        text; the gate (security_owed) reads the same events."""
        rows = {r[0]: r for r in self.db.execute(
            "SELECT id, stage, ref, note FROM ticket_evidence WHERE ticket_id=?", (tid,))}
        out = []
        for at, actor, kind, _f, _from, _to, data in events:
            if kind != "pipeline.evidence" or actor != SECURITY_ENGINEER:
                continue
            try:
                d = json.loads(data or "{}") if isinstance(data, str) else (data or {})
            except ValueError:
                d = {}
            r = rows.get(d.get("evidence"))
            if r:
                out.append({"at": at, "seat": d.get("seat"), "session": d.get("session"),
                            "stage": r[1], "ref": r[2], "note": r[3], "head": d.get("head"), "result": d.get("result")})
        return out

    def _signoff_heads(self, tid, head):
        """The set of heads whose security sign-offs count for `head` (CC-193's test pins the set)."""
        return set(self._signoff_scope(tid, head))

    def _signoff_scope(self, tid, head):
        """{head: newest event id that still counts, or None} for the heads whose security sign-offs count for `head`.
        CC-193: the head itself. CC-192: a pass at H0 counts at H1 only through a pipeline.review_carried event
        (from H0, to H1, written by the proven base-merge carry); the sign-off record itself is never rewritten. Only
        a pass recorded before that carry counts (a fail counts whenever it was recorded), and the latest sign-off on the heads still wins, so a fail never
        carries as a pass. The carry being made in this very poll is not an event yet (the transaction writes it after
        the step), so `_carrying` stands for it and _ready sees the carry in the same poll."""
        heads = {head: None}
        if self._carrying and self._carrying[0] == tid and self._carrying[2] == head:
            heads[self._carrying[1]] = None
            for v in self._carrying[3]:          # CC-211: the heads between H0 and Hn count too, so a fail at H1 holds
                heads[v] = None
        # Only ccd's own poll writes a carry; an event from any other actor (the evidence and event routes take
        # caller text) must not widen what counts (CC-192 security review).
        for eid, data in self.db.execute("SELECT id, data FROM ticket_events WHERE ticket_id=? AND "
                                         "kind='pipeline.review_carried' AND actor='system:automation' "
                                         "ORDER BY id DESC", (tid,)):
            try:
                d = json.loads(data or "{}")
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            to, frm = d.get("to"), d.get("from")
            # CC-211: a chain carry names the heads it crossed (`via`); they get the same cutoff as `from`, so a fail
            # at any of them holds Hn and a pass counts only if recorded before the carry. A via that is not a short
            # list of strings makes the whole event widen nothing.
            via = d.get("via", [])
            if not (isinstance(via, list) and len(via) <= basemerge.MAX_HOPS - 1 and all(isinstance(v, str) for v in via)):
                continue
            if to in heads and isinstance(frm, str) and (heads[to] is None or eid < heads[to]):
                for h in [frm, *via]:
                    heads[h] = eid if heads.get(h) is None else min(heads[h], eid)
        return heads

    def _gate_head(self, t, w, f, events):
        """CC-210: the head the security gate shows: the newest of (a) the latest review or base-merge carry, (b) the
        latest handoff that names a head, (c) ccd's last poll head change of the reviewed PR (rounds.headSeen, only
        while In Review or Ready). The newest by time wins and a tie goes to the review head, so a poll or handoff
        older than the latest review or carry never shows (a leftover poll head from before a rework must not beat
        the review that followed). None while there is no review head. Display only: the merge presses ask
        security_owed at the approved head, never this one."""
        rh = (w.get("review") or {}).get("head")
        if not rh:
            return None
        best = (-1.0, 2, rh)       # a review head with no review event (a legacy row) ranks oldest
        rev_at = None
        for e in events:
            if e[2] == "pipeline.review" or (e[2] == "pipeline.review_carried" and e[1] == "system:automation"):
                rev_at = e[0]
        if rev_at is not None:
            best = (rev_at, 2, rh)
        for e in reversed(events):
            if e[2] != "pipeline.handoff":
                continue
            try:
                hh = (json.loads(e[6] or "{}") or {}).get("head")
            except ValueError:
                hh = None
            if isinstance(hh, str) and SHA_RE.fullmatch(hh):
                best = max(best, (e[0], 1, hh), key=lambda c: (c[0], c[1]))
                break
        if t["status"] in ("IN_REVIEW", "READY_TO_MERGE"):
            seen = (f.get("rounds") or {}).get("headSeen")
            ph = flow_mod.polled_head(seen, {"pr": (w.get("review") or {}).get("pr") or (f.get("userCheck") or {}).get("pr")})
            if ph and isinstance(seen.get("at"), (int, float)):
                best = max(best, (seen["at"], 0, ph), key=lambda c: (c[0], c[1]))
        return best[2]

    def _security_gate(self, tid, t, head, gate_head=None):
        """work()['securityGate']: {required, head, signed, reason}, or None while the ticket has no review head. Feeds
        every board read, so it never raises: an error inside the rule holds (required, unsigned) with a reason.
        CC-210: state and head are those of `gate_head` (the newest head ccd knows, see _gate_head), not only the
        reviewed one."""
        if not head:
            return None
        head = gate_head or head
        try:
            st = self._security_state(tid, t, head)
        except Exception:     # noqa: BLE001 — a bug here must hold the PR, never break work() (CC-193)
            h = head[:7]
            st = {"required": True, "signed": False,
                  "reason": f"no security sign-off at {h}: ccd could not read the protected-path rule, so protected "
                            f"paths cannot be ruled out; the security engineer records a pass with --head {h}"}
        return {"required": st["required"], "head": head, "signed": st["signed"], "reason": st["reason"]}

    def security_owed(self, tid, t, head):
        """CC-193, the one rule: why this PR head may not be ready to merge for want of a security sign-off, or None.
        _ready, the poll's late merge gate and the merge presses (Daemon._merge_hold) ask it at the approved review
        head; work() shows the state at the newest head instead (CC-210, _gate_head)."""
        if not head:
            return None
        try:
            st = self._security_state(tid, t, head)
        except Exception:     # noqa: BLE001 — fail closed: an error holds the PR
            h = head[:7]
            return (f"no security sign-off at {h}: ccd could not read the protected-path rule, so protected paths "
                    f"cannot be ruled out; the security engineer records a pass with --head {h}")
        return st["reason"] if st["required"] and not st["signed"] else None

    def _is_risky(self, tid, t):
        """CC-118: risky as the board shows it (stored size, or a plan-gate label/flag/type), the same helper work()
        uses for `size`, so what the board calls risky is what the gate holds."""
        f = self._flow(tid)
        return flow_mod.shown_size(f["size"], self._pol(t, f)) == "risky"

    def _role_events(self, tid):
        """The pipeline.role events, oldest first, as (role, session). Replaced seats live only here: the roles row keeps
        the latest session of each seat."""
        out = []
        for (data,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.role' "
                                       "ORDER BY id", (tid,)):
            try:
                d = json.loads(data or "{}")
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("role"):
                out.append((d["role"], _trim(d.get("session"))))
        return out

    def _seat_sessions(self, tid, w=None):
        """CC-234 c2: every (seat, session) the ticket has seen, now or before: the roles row, the pipeline.role events,
        each technical plan review (events) and the user-check record and its events. The roles row and the user-check
        record keep only the latest holder of a seat, so the past ones are read back from the events."""
        w = w if w is not None else self._row(tid)
        out = [(seat, _trim((r or {}).get("session"))) for seat, r in ((w or {}).get("roles") or {}).items()]
        out += self._role_events(tid)
        for kind, data in self.db.execute("SELECT kind, data FROM ticket_events WHERE ticket_id=? AND "
                                          "kind IN ('pipeline.plan_reviewed','pipeline.user_checked') ORDER BY id", (tid,)):
            try:
                d = json.loads(data or "{}")
            except ValueError:
                continue
            if isinstance(d, dict):
                out.append(("tech-reviewer" if kind == "pipeline.plan_reviewed" else "user-reviewer",
                            _trim(d.get("session"))))
        uc = self._flow(tid)["userCheck"] or {}
        out.append(("design-reviewer" if uc.get("by") == "agent:design-reviewer" else "user-reviewer",
                    _trim(uc.get("session"))))
        return [(seat, s) for seat, s in out if s]

    def _barred_sessions(self, tid, t, allow, w=None):
        """CC-234 c2: the ticket's own key and every session that held any seat but `allow`. A review is barred to every
        other seat's session and a security pass likewise, whenever it is read (CC-118: the write-time check saw the
        roles of that moment, so a seat taken later by the same session slipped past it)."""
        return {t["key"], t["key"].lower()} | {s for seat, s in self._seat_sessions(tid, w) if seat != allow}

    def _signoff_barred(self, tid, t):
        """CC-118 c2, widened by CC-234 c2: the sessions whose security pass never counts. It was the ticket's key and the
        implementer and planner seats; a pass whose session later took the reviewer or coordinator seat still counted."""
        return self._barred_sessions(tid, t, "security-engineer") - {None, ""}

    def _seat_write(self, tid, t, actor, session, developer, op):
        """CC-234 c1 (GYST-321: a lead wrote start as coordinator and handoff as implementer with no session for an
        ended developer seat). A handoff or a verify is written under the writer's own seat session: the one its own
        role step recorded last. Returns (seat, session). Jay with Developer Unlock is seat jay with no session: the
        header is self-asserted, so unlock is his only proof; without it the step is refused (c3)."""
        if actor == "jay":
            self.agent_seat_actor(op, actor, developer)
            return "jay", None
        if actor == SECURITY_ENGINEER:      # CC-167's backstop, before the session rules speak: it writes no handoff or verify
            raise TaskError(403, "the security engineer records a sign-off (role, evidence, finding) only")
        seat = actor[len("agent:"):] if actor.startswith("agent:") else ""
        if seat not in ROLE_NAMES:
            raise TaskError(403, f"{op} is written as agent:<seat> under that seat's own session")
        fix = f"record your seat first: role {t['key']} --role {seat} --session S, then pass --session S"
        session = _trim(session) if isinstance(session, str) else None
        if not session:
            raise TaskError(400, f"{op} needs your own seat session (--session); {fix}")
        if session in (t["key"], t["key"].lower()):
            raise TaskError(409, f"the ticket key is no seat session; {fix}")
        # CC-234 review: role refuses a coordinator's session only at write time, so a session that recorded implementer
        # first and coordinator later still matched its old implementer event. Read at every write, whatever the order.
        if seat != "coordinator" and session in {s for r, s in self._seat_sessions(tid) if r == "coordinator"}:
            raise TaskError(409, f"{session} held the coordinator seat on {t['key']}; a lead's session never writes "
                                 f"as {seat}: {fix}")
        last = next((s for r, s in reversed(self._role_events(tid)) if r == seat), None)
        if last != session:
            raise TaskError(409, f"{session} is not the session your {seat} role step recorded; {fix}")
        return seat, session

    @staticmethod
    def agent_seat_actor(op, actor, developer):
        """CC-234 c3: an agent-seat step written as Jay needs Developer Unlock. api.py reads a missing X-CCD-Actor as jay,
        so the header alone proves nothing. Called by the daemon before the paused check, the budget gate and metering,
        so a refused step costs and records nothing; again inside the step for a direct Pipeline call."""
        if op in AGENT_SEAT_OPS and actor == "jay" and not developer:
            raise TaskError(403, f"{op} is an agent seat's step: send X-CCD-Actor: agent:<role>, or Jay needs "
                                 f"Developer Unlock")

    def _security_state(self, tid, t, head):
        none = {"required": False, "signed": False, "reason": None, "hit": [], "unknown": False}
        # CC-118 c1: a risky ticket needs the pass whatever it changed, and also when the protected-path rule cannot be
        # read; a non-risky ticket goes through the CC-193 rule exactly as before.
        risky = self._is_risky(tid, t)
        if self.protected_paths is None and not risky:
            return none
        h = head[:7]
        tail = f"the security engineer records a pass with --head {h}"
        hit, unknown, why_unknown = [], False, None
        rule_project, where = t["project"], ""
        if self.protected_paths is not None:
            # CC-202: a pinned PR may live in another repo (CC-071). Its protected paths are that repo's project rule, not
            # this ticket's project's; when no registered project owns the repo the rule is unknown, so the PR holds.
            # The stored read names the repo only for the head it was taken at: a read of an older head must not decide
            # the repo for this one (it could name the ticket's own repo and skip the hold).
            stored = (self._flow(tid)["rounds"] or {}).get("protected")
            stored = stored if isinstance(stored, dict) and stored.get("head") == head else {}
            pr_repo = str(stored.get("ref") or "").rpartition("#")[0]
            own = registry.github_of(t["project"])
            if pr_repo and own and pr_repo.lower() != own.lower():
                rule_project = registry.project_of_repo(pr_repo)
                where = f"{pr_repo}: "
                if rule_project is None:
                    return dict(none, required=True, unknown=True,
                                reason=f"no security sign-off at {h}: the PR is in {pr_repo}, which is no registered "
                                       f"project's repository, so its protected-path rule is unknown; {tail}")
            try:
                pats = self.protected_paths(rule_project)
            except Exception:      # noqa: BLE001 — a broken policy reader means "cannot rule out", not "nothing protected"
                pats = None
            if pats is not None and not (isinstance(pats, (list, tuple)) and all(isinstance(p, str) and p for p in pats)):
                pats = None
            if pats is None:
                unknown = True
                why_unknown = (f"no security sign-off at {h}: {where}{rule_project}'s policy profile is missing or invalid, "
                               f"so protected paths cannot be ruled out; {tail}")
            elif pats:      # a valid profile that lists no protected paths: this project is unaffected
                rec = (self._flow(tid)["rounds"] or {}).get("protected")
                if not isinstance(rec, dict) or rec.get("head") != head:
                    rec = {"unknown": True, "paths": []}      # no read of this head yet: cannot rule it out
                hit = _protected_hits(rec.get("paths") or [], pats)
                unknown = rec.get("unknown") is not False
        if not hit and not unknown and not risky:
            return none
        state = dict(none, required=True, hit=hit[:20], unknown=unknown)
        last, barred_pass = None, False
        heads = self._signoff_scope(tid, head)
        barred = self._signoff_barred(tid, t)
        for eid, data in self.db.execute("SELECT id, data FROM ticket_events WHERE ticket_id=? AND "
                                         "kind='pipeline.evidence' AND actor=? ORDER BY id", (tid, SECURITY_ENGINEER)):
            try:
                d = json.loads(data or "{}")
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("seat") == "security-engineer" and d.get("head") in heads \
                    and d.get("result") in ("pass", "fail") \
                    and (d["result"] == "fail" or heads[d["head"]] is None or eid < heads[d["head"]]):
                # Only a pass is skipped for a barred session: a fail from any session still holds the PR.
                if d["result"] == "pass" and _trim(d.get("session")) in barred:
                    barred_pass = True
                    continue
                last = d["result"]          # the latest sign-off wins: a fail after a pass holds
        if last == "pass":
            return dict(state, signed=True)
        if last == "fail":
            return dict(state, reason=f"the security sign-off at {h} is a fail: the developer fixes it and the "
                                      f"security engineer signs off again at the new head")
        if barred_pass:
            return dict(state, reason=f"the security sign-off at {h} was written under the developer's or planner's "
                                      f"session and does not count; a fresh session signs off at {h}")
        if risky:
            more = f" and the PR changes protected paths ({', '.join(hit[:3])})" if hit else ""
            return dict(state, reason=f"no security sign-off at {h}: {t['key']} is a risky ticket{more}; {tail}")
        if why_unknown:
            return dict(state, reason=why_unknown)
        if hit:
            return dict(state, reason=f"no security sign-off at {h}: {where}the PR changes protected paths "
                                      f"({', '.join(hit[:3])}); {tail}")
        return dict(state, reason=f"no security sign-off at {h}: ccd has not read the PR's complete changed-file list, "
                                  f"so protected paths cannot be ruled out; {tail}")

    def _head_seen_store(self, tid, pr, at, review_head):
        """CC-210: when ccd's poll last saw the PR move to a head (rounds.headSeen {head, ref, at}, no schema change),
        so the security gate can tell a poll newer than the latest review from an older one (rounds.surface has no
        time). Written only when head or ref changes, and once more when a review or carry was recorded after that
        write at an older head while the poll still sees the newer one: otherwise the gate would keep showing the
        reviewed head until the next review."""
        head, ref = pr.get("head"), pr.get("ref")
        if not head:
            return
        f = self._flow(tid)
        cur = (f["rounds"] or {}).get("headSeen")
        if isinstance(cur, dict) and (cur.get("head"), cur.get("ref")) == (head, ref):
            if head == review_head:
                return
            row = self.db.execute("SELECT MAX(at) FROM ticket_events WHERE ticket_id=? AND "
                                  "kind IN ('pipeline.review','pipeline.review_carried')", (tid,)).fetchone()
            if row[0] is None or not isinstance(cur.get("at"), (int, float)) or cur["at"] >= row[0]:
                return
        self._flow_set(tid, at, rounds=dict(f["rounds"], headSeen={"head": head, "ref": ref, "at": at}))

    def _protected_store(self, tid, pr, at):
        """CC-193: keep ccd's read of the PR's changed paths with the ticket (rounds.protected, no schema change), next
        to _surface_store and written only when it differs. Only when a protected-path reader is wired."""
        if self.protected_paths is None:
            return
        rec = _protected_read(pr)
        if rec is None:
            return
        f = self._flow(tid)
        cur = (f["rounds"] or {}).get("protected")
        # As _surface_store: the files of one head never change, so a later poll that could not read them must not undo
        # a complete read of the same head and PR.
        if rec.get("unread") and isinstance(cur, dict) and not cur.get("unread") \
                and (cur.get("head"), cur.get("ref")) == (rec["head"], rec["ref"]):
            return
        if cur != rec:
            self._flow_set(tid, at, rounds=dict(f["rounds"], protected=rec))

    def _security_owed_noted(self, tid, head):
        """True when the newest pipeline.security_owed event is already for this head (a poll writes one per head)."""
        r = self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.security_owed' "
                            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        try:
            return bool(r) and json.loads(r[0] or "{}").get("head") == head
        except ValueError:
            return False

    @staticmethod
    def _plan_reviews(events):
        """CC-066: every technical plan review, oldest first. planReview holds only the latest (a new plan clears it),
        so earlier notes, blast radius and tests are read back from the events. Events written before the fix carry
        only the verdict: their text fields are None."""
        out = []
        for at, actor, kind, _field, _frm, _to, data in events:
            if kind != "pipeline.plan_reviewed":
                continue
            try:
                d = json.loads(data or "{}") if isinstance(data, str) else (data or {})
            except ValueError:
                d = {}
            out.append({"verdict": d.get("verdict"), "by": actor, "session": d.get("session"), "at": at,
                        "note": d.get("note"), "blast": d.get("blast"), "tests": d.get("tests"),
                        "tier": d.get("tier"), "tierReason": d.get("tierReason")})
        return out

    def questions(self, tid):
        rec = self.recommendations(tid)
        out = []
        for i, b, pos, tx, k, o, aa, ab, an, at, by, pu in self.db.execute(
                "SELECT id, batch, position, text, kind, options, asked_at, asked_by, answer, answered_at, answered_by, "
                "purpose FROM ticket_questions WHERE ticket_id=? ORDER BY batch, position", (tid,)).fetchall():
            options = json.loads(o or "[]")
            r = rec.get((b, pos)) or {}
            ok = k == "choice" and isinstance(r.get("index"), int) and 0 <= r["index"] < len(options)
            out.append({"id": i, "batch": b, "position": pos, "text": tx, "kind": k, "options": options,
                        "recommended": r["index"] if ok else None, "why": r.get("why") if ok else None,
                        "askedAt": aa, "askedBy": ab, "answer": an, "answeredAt": at, "answeredBy": by, "purpose": pu})
        return out

    def recommendations(self, tid):
        """{(batch, position): {index, why}} from the ticket's pipeline.questions events."""
        out = {}
        for (data,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.questions' "
                                       "AND data LIKE '%\"recommended\"%'", (tid,)):
            try:
                d = json.loads(data or "{}")
                for pos, r in (d.get("recommended") or {}).items():
                    out[(int(d["batch"]), int(pos))] = r
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
        return out

    def compact(self, ids):
        """{ticket id: {gate, openQuestions, deploy}} for the ticket list, in two queries."""
        ids = list(ids)
        out = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for tid, gate, reason, deploy, verification in self.db.execute(
                    f"SELECT ticket_id, gate, gate_reason, deploy, verification FROM ticket_work WHERE ticket_id IN ({marks})",
                    chunk):
                d = json.loads(deploy) if deploy else None
                v = json.loads(verification) if verification else None
                out[tid] = {"gate": gate, "gateReason": reason, "openQuestions": 0,
                            "deploy": {k: d.get(k) for k in ("env", "requestedAt", "approvedAt", "result")} if d else None,
                            "verification": {"result": v.get("result")} if v else None}
            for tid, n in self.db.execute(f"SELECT ticket_id, COUNT(*) FROM ticket_questions WHERE answered_at IS NULL "
                                          f"AND ticket_id IN ({marks}) GROUP BY ticket_id", chunk):
                out.setdefault(tid, {"gate": None, "gateReason": None, "deploy": None, "verification": None})["openQuestions"] = n
            # What the list's size / stage / stale need (flow.list_marks), without each ticket's whole history.
            for tid, plan_state, blocked, handoff in self.db.execute(
                    f"SELECT ticket_id, plan_state, blocked, handoff FROM ticket_work WHERE ticket_id IN ({marks})", chunk):
                m = out.setdefault(tid, {"gate": None, "gateReason": None, "deploy": None, "verification": None,
                                         "openQuestions": 0})
                m.update(planState=plan_state, blocked=json.loads(blocked) if blocked else None,
                         handoff=json.loads(handoff) if handoff else None)
            for tid, size, review_due, user_check, criteria, requirements, rounds in self.db.execute(
                    f"SELECT ticket_id, size, review_due, user_check, criteria, requirements, rounds FROM ticket_flow "
                    f"WHERE ticket_id IN ({marks})", chunk) if self._has_flow() else ():
                m = out.setdefault(tid, {"gate": None, "gateReason": None, "deploy": None, "verification": None,
                                         "openQuestions": 0})
                # criteria and requirements ride along because the one user-check rule compares the scope digest
                # (CC-116): without them every scoped pass would look owed in the list.
                m["flowRow"] = {"size": size, "reviewDue": review_due,
                                "userCheck": json.loads(user_check) if user_check else None,
                                "criteria": json.loads(criteria) if criteria else [],
                                "requirements": json.loads(requirements) if requirements else [],
                                "surface": (json.loads(rounds) if rounds else {}).get("surface")}
            for tid, last in self.db.execute(
                    f"SELECT ticket_id, MAX(at) FROM ticket_events WHERE ticket_id IN ({marks}) AND kind != ? AND "
                    f"(kind LIKE 'pipeline.%' OR field = 'status') GROUP BY ticket_id", (*chunk, flow_mod.STALE_KIND)):
                out.setdefault(tid, {"gate": None, "gateReason": None, "deploy": None, "verification": None,
                                     "openQuestions": 0})["idleSince"] = last
        return out

    @staticmethod
    def list_marks(t, m, now=None):
        """{size, stage, route, stale} for one row of GET /api/tasks, from compact()'s marks."""
        f = m.get("flowRow") or {}
        pol = policy(dict(t, userSurface=f.get("surface")))
        rt = flow_mod.route(f.get("size"), pol)
        w = {"gate": m.get("gate"), "blocked": m.get("blocked"), "planState": m.get("planState")}
        stage = flow_mod.current(t, w, f, rt, flow_mod.polled_head(f.get("surface"), f.get("userCheck")))
        waiting = "jay" if m.get("gate") or m.get("openQuestions") else None
        idle = m.get("idleSince") or t.get("createdAt")
        now = time.time() if now is None else now
        return {"size": flow_mod.shown_size(f.get("size"), pol), "stage": stage, "route": list(rt),
                "stale": flow_mod.is_stale(stage, t["status"], waiting, idle, now),
                "needsTriage": Pipeline.triage_needed(t["status"], m.get("blocked"), m.get("handoff"),
                                                      m.get("openQuestions"))}

    @staticmethod
    def _stages(status, stage):
        """PLAN … VERIFY as done / active / todo (BLOCKED marks its stage blocked)."""
        if status == "DONE":
            return [{"stage": s, "state": "done"} for s in STAGES[:-1]]
        at = STAGES.index(stage) if stage in STAGES else -1
        out = []
        for i, s in enumerate(STAGES[:-1]):
            state = "done" if i < at else "todo"
            if i == at:
                state = "blocked" if status == "BLOCKED" else "active"
            out.append({"stage": s, "state": state})
        return out

    def needs(self, *, include_hidden_gates=False):
        """Open owner gates and questions, with questions taking precedence in the Needs Jay queue."""
        rows = self.db.execute(
            "SELECT t.key, t.project, t.title, t.status, w.gate, w.gate_reason, w.updated_at FROM ticket_work w "
            "JOIN tickets t ON t.id=w.ticket_id WHERE w.gate IS NOT NULL AND t.archived=0 "
            "AND t.status NOT IN ('DONE','DENIED','CANCELLED') ORDER BY w.updated_at").fetchall()
        what = {"plan": "Plan needs approval", "merge": "Ready to merge", "ui": "UI review",
                "deploy": "Deploy approval", "failure": "Blocked"}
        out = [{"project": p, "ref": k, "text": f"{what[g]}: {reason or title}"[:300], "kind": "gate", "gate": g,
                "url": None, "flags": [f"gate:{g}"], "status": st, "since": at}
               for k, p, title, st, g, reason, at in rows]
        gated = {o["ref"] for o in out}
        for k, p, title, st, n, stale, at in self.db.execute(
                "SELECT t.key, t.project, t.title, t.status, COUNT(*), SUM(q.purpose IS 'stale'), MIN(q.asked_at) "
                "FROM ticket_questions q JOIN tickets t ON t.id=q.ticket_id WHERE q.answered_at IS NULL AND t.archived=0 "
                "AND t.status NOT IN ('DONE','DENIED','CANCELLED') GROUP BY t.id ORDER BY MIN(q.asked_at)").fetchall():
            text = (f"Task check — still needed? {title}" if stale == n
                    else f"Claude needs {n} answer{'s' if n > 1 else ''}: {title}")
            item = {"project": p, "ref": k, "text": text[:300], "kind": "questions", "gate": None, "questions": n,
                    "stale": bool(stale), "url": None, "flags": ["questions"] + (["stale"] if stale else []),
                    "status": st, "since": at}
            if k in gated and not include_hidden_gates:   # one item per ticket: the questions come first, they are what unblocks it
                out = [o for o in out if o["ref"] != k]
            out.append(item)
        return out

    # ---------- CC-077: lead reset records (alert only; ccd never types /clear) ----------

    RESET_EVENTS = ("lead.reset_due", "lead.reset_blocked", "lead.reset_superseded", "lead.reset_cleared")

    @staticmethod
    def _reset_fold(rows):
        """{state, at, sessionId, tokens, guards} from one ticket's lead.reset_* events, oldest first."""
        out = None
        for kind, at, data in rows:
            try:
                d = json.loads(data or "{}")
            except ValueError:
                d = {}
            state = kind.split("_", 1)[1]
            out = {"state": state, "at": at, "sessionId": d.get("sessionId") or (out or {}).get("sessionId"),
                   "tokens": d.get("tokens", (out or {}).get("tokens")),
                   "guards": d.get("guards") if state == "blocked" else None}
        return out

    def lead_reset(self, key, kind, data=None):
        """Save lead.reset_<kind> on a DONE ticket in one transaction. False when the record would repeat or does not
        follow (c12): one due and one blocked per ticket, a superseded or cleared only for an open one. Changes
        nothing but updated_at: no status, stage, approval or closing."""
        if kind not in ("due", "blocked", "superseded", "cleared"):
            raise ValueError(f"unknown lead reset record {kind}")
        d = {k: data[k] for k in ("paneId", "sessionId", "tokens", "guards", "by") if data and k in data}

        def fn(tid, t, w, at):
            if t["status"] != "DONE":
                raise _ResetRefused()
            have = {k.split("_", 1)[1] for (k,) in self.db.execute(
                "SELECT kind FROM ticket_events WHERE ticket_id=? AND kind IN (%s)" % ",".join("?" * 4),
                (tid, *self.RESET_EVENTS))}
            closed = bool(have & {"superseded", "cleared"})
            ok = {"due": "due" not in have and not closed, "blocked": not (have & {"due", "blocked"}) and not closed,
                  "superseded": bool(have & {"due", "blocked"}) and not closed,
                  "cleared": bool(have & {"due", "blocked"}) and not closed}[kind]
            if not ok:
                raise _ResetRefused()
            return {}, {}, [(f"lead.reset_{kind}", f"lead reset {kind}", d)]
        try:
            self._tx(key, "system:leadreset", fn)
        except _ResetRefused:
            return False
        return True

    def lead_reset_state(self, key):
        """{state, at, sessionId, tokens, guards} of the ticket's lead reset, or None."""
        tid = self.ts._id_of(key)
        return self._reset_fold(self.db.execute(
            "SELECT kind, at, data FROM ticket_events WHERE ticket_id=? AND kind IN (%s) ORDER BY id"
            % ",".join("?" * 4), (tid, *self.RESET_EVENTS)).fetchall())

    def lead_reset_open(self, project, since=0):
        """The project's due or blocked records on tickets updated since `since` (a reset record bumps updated_at, and
        the ticket reached DONE after the baseline), newest first: [{key, state, at, sessionId, tokens, guards}]."""
        per = {}
        for k, kind, at, data in self.db.execute(
                "SELECT t.key, e.kind, e.at, e.data FROM tickets t JOIN ticket_events e ON e.ticket_id=t.id "
                "WHERE t.project=? AND t.status='DONE' AND t.updated_at>=? AND e.kind IN (%s) ORDER BY e.id"
                % ",".join("?" * 4), (project, since, *self.RESET_EVENTS)):
            per.setdefault(k, []).append((kind, at, data))
        out = [dict(self._reset_fold(rows), key=k) for k, rows in per.items()]
        return sorted([o for o in out if o["state"] in ("due", "blocked")], key=lambda o: -o["at"])

    def gate_counts(self):
        """Two integers for the unauthenticated /api/health (the desktop launcher reads them): how many owner
        gates are open, and the id of the newest pipeline.gate_opened / pipeline.blocked event (ticket_events
        is append-only, so the id only grows). Counts only: no keys, titles or reasons."""
        (n,) = self.db.execute(
            "SELECT COUNT(*) FROM ticket_work w JOIN tickets t ON t.id=w.ticket_id WHERE w.gate IS NOT NULL "
            "AND t.archived=0 AND t.status NOT IN ('DONE','DENIED','CANCELLED')").fetchone()
        # no index on kind: SQLite reads ticket_events backwards from the newest id and stops at the first match
        r = self.db.execute("SELECT id FROM ticket_events WHERE kind IN ('pipeline.gate_opened','pipeline.blocked') "
                            "ORDER BY id DESC LIMIT 1").fetchone()
        return {"open": int(n), "last": int(r[0]) if r else 0}

    def held(self, key):
        """What makes this ticket wait for Jay (registry `jay_first`, default on): an open question for Jay, a
        plan to approve or a blocker only he can clear — on this ticket, or on an open ticket it is blocked by.
        Every other ticket goes ahead. Sign-offs on finished work (merge acceptance, UI review, live deploy) do
        not hold; a blocking ticket that needs a lawyer (needs:legal, type LEGAL) waits on the lawyer, not Jay."""
        t = self.db.execute("SELECT id, key, project FROM tickets WHERE key=?", (str(key).upper(),)).fetchone()
        if not t or not registry.pipeline_of(t[2]).get("jay_first", True):
            return []
        blockers = {k for (k,) in self.db.execute(
            "SELECT b.key FROM ticket_relations r JOIN tickets b ON b.id=r.src_id WHERE r.dst_id=? AND r.kind='blocks' "
            "AND b.status NOT IN ('DONE','DENIED','CANCELLED') AND b.needs_legal=0 AND COALESCE(b.type,'')!='LEGAL'",
            (t[0],))}
        refs = blockers | {t[1]}
        return [n for n in self.needs() if n["ref"] in refs
                and (n["kind"] == "questions" or n.get("gate") in HOLDING_GATES)]

    def participating(self, key):
        """In the pipeline: an accepted plan or a recorded review. Its review state then belongs to the
        pipeline only — GitHub's reviewDecision never promotes it."""
        r = self.db.execute("SELECT plan_state, review_head FROM ticket_work w JOIN tickets t ON t.id=w.ticket_id "
                            "WHERE t.key=?", (str(key).upper(),)).fetchone()
        if bool(r) and (r[0] in ("proposed", "accepted") or r[1] is not None):
            return True
        # A sized ticket is in the flow from intake on (a small one never has a plan): its review state, too,
        # moves only through pipeline steps.
        return self._has_flow() and bool(self.db.execute(
            "SELECT 1 FROM ticket_flow f JOIN tickets t ON t.id=f.ticket_id WHERE t.key=? AND f.size IS NOT NULL",
            (str(key).upper(),)).fetchone())

    def review_head(self, key):
        """The PR head a review was last recorded at, or None before any review."""
        r = self.db.execute("SELECT review_head FROM ticket_work w JOIN tickets t ON t.id=w.ticket_id "
                            "WHERE t.key=?", (str(key).upper(),)).fetchone()
        return r[0] if r else None

    def merged_pr(self, key):
        """The PR ref whose merge was recorded for the ticket (ticket_work.merge.pr), or None."""
        r = self.db.execute("SELECT w.merge FROM ticket_work w JOIN tickets t ON t.id=w.ticket_id WHERE t.key=?",
                            (str(key).upper(),)).fetchone()
        return (json.loads(r[0]) or {}).get("pr") if r and r[0] else None

    def rework_prs(self, key):
        """The open PRs {(ref, head)} recorded by the ticket's latest rework, or None if it never had one."""
        r = self.db.execute("SELECT e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                            "WHERE t.key=? AND e.kind='pipeline.rework' ORDER BY e.id DESC LIMIT 1",
                            (str(key).upper(),)).fetchone()
        if not r:
            return None
        prs = json.loads(r[0] or "{}").get("prs") or []
        return {(p.get("ref"), p.get("head")) for p in prs if isinstance(p, dict)}

    def _handoff_names(self, key, head):
        """CC-164: True when the latest pipeline.handoff after the latest pipeline.rework names exactly `head`, and
        `head` is not the head of the latest failed user check (a failed check also writes a rework, and a handoff
        must not send the head that just failed back to review)."""
        if not isinstance(head, str) or not SHA_RE.fullmatch(head):
            return False
        k = str(key).upper()
        rw = self.db.execute("SELECT e.id FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                             "WHERE t.key=? AND e.kind='pipeline.rework' ORDER BY e.id DESC LIMIT 1", (k,)).fetchone()
        ho = self.db.execute("SELECT e.id, e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                             "WHERE t.key=? AND e.kind='pipeline.handoff' ORDER BY e.id DESC LIMIT 1", (k,)).fetchone()
        if not rw or not ho or ho[0] < rw[0] or json.loads(ho[1] or "{}").get("head") != head:
            return False
        for (d,) in self.db.execute("SELECT e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                                    "WHERE t.key=? AND e.kind='pipeline.user_checked' ORDER BY e.id DESC", (k,)):
            d = json.loads(d or "{}")
            if d.get("result") == "fail":
                return d.get("head") != head
        return True

    def _pin_of(self, tid):
        r = self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.linked' "
                            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        return (json.loads(r[0] or "{}").get("pr") or None) if r else None

    def _pin_record(self, tid):
        """(ref, actor, lead_pinned) of the ticket's latest pin, or None. The actor is the audit row's, so it says
        whether the lead or Jay (link, or their own handoff --pr) or an implementer's handoff --pr wrote it (CC-217).
        lead_pinned (CC-216) is true when ANY pin event on the ticket came from someone other than the implementer,
        so a developer handoff that replaced a lead's pin (pre-CC-217 rows) or an unknown writer still counts as
        the lead's: ccd's low-risk auto-merge must never overturn a choice the lead or Jay made."""
        r = self.db.execute("SELECT data, actor FROM ticket_events WHERE ticket_id=? AND kind='pipeline.linked' "
                            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        ref = (json.loads(r[0] or "{}").get("pr") or None) if r else None
        if not ref:
            return None
        lead = self.db.execute("SELECT 1 FROM ticket_events WHERE ticket_id=? AND kind='pipeline.linked' "
                               "AND COALESCE(actor,'')<>'agent:implementer' LIMIT 1", (tid,)).fetchone()
        return (ref, r[1], bool(lead))

    def pin_record(self, key):
        """(ref, actor, lead_pinned) of the ticket's latest pin, or None (CC-217, widened by CC-216). The one helper
        that says who pinned; read-only."""
        r = self.db.execute("SELECT id FROM tickets WHERE key=?", (str(key).upper(),)).fetchone()
        return self._pin_record(r[0]) if r else None

    def pin_of(self, key):
        """The one PR (`owner/repo#N`) the ticket is pinned to, or None (CC-071). A pin is the ticket's latest
        pipeline.linked event, written by `link` (the lead or Jay) or by `handoff` with `pr` (the implementer or a
        lead, CC-194, after the handoff's own checks): the plain links route and ccd's own key-led linking never
        pin. There is no unpin; a re-pin replaces it. An implementer's handoff `pr` never replaces a pin the lead or
        Jay wrote (409, CC-217)."""
        r = self.db.execute("SELECT id FROM tickets WHERE key=?", (str(key).upper(),)).fetchone()
        return self._pin_of(r[0]) if r else None

    def pins(self):
        """lowercase PR ref -> key of the open ticket that owns it: the newest pin among tickets that are neither
        closed nor archived. A ticket that holds a pin it does not own (a reopen after another ticket took the PR)
        is inert for it. One query, no per-ticket reads."""
        out = {}
        marks = ",".join("?" * len(CLOSED))
        for key, data in self.db.execute(
                "SELECT t.key, e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                "WHERE e.kind='pipeline.linked' AND t.archived=0 AND t.status NOT IN (" + marks + ") "
                "AND e.id=(SELECT MAX(x.id) FROM ticket_events x WHERE x.ticket_id=e.ticket_id AND "
                "x.kind='pipeline.linked') ORDER BY e.id", CLOSED):
            ref = json.loads(data or "{}").get("pr")
            if ref:
                out[ref.lower()] = key
        return out

    def pinned_keys(self):
        """Keys of every ticket that holds a pin, owner or not: a pinned ticket ignores every other PR."""
        return {r[0] for r in self.db.execute(
            "SELECT DISTINCT t.key FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
            "WHERE e.kind='pipeline.linked' AND t.archived=0")}

    def new_head(self, key, pr):
        """True when this (PR, head) is one the pipeline has not already dealt with: not the reviewed head, and
        not an open PR recorded when the ticket was last sent back to implementation. Only such a head or
        PR sends a reworked ticket back to IN_REVIEW. (As in sync_pr, an unrecorded review PR matches any PR.)"""
        if (pr.get("ref"), pr.get("head")) in (self.rework_prs(key) or ()):
            # CC-164: rework records the heads ccd had polled as already seen, so a fix pushed before the rework
            # (a BLOCKED ticket) could never return to review. A handoff after the latest rework that names exactly
            # this head says it is the fix; the ordering is by event id, not clock time.
            if not self._handoff_names(key, pr.get("head")):
                return False
        r = self.db.execute("SELECT review_head, review_pr FROM ticket_work w JOIN tickets t ON t.id=w.ticket_id "
                            "WHERE t.key=?", (str(key).upper(),)).fetchone()
        if not r or not r[0]:
            return True
        return not (pr.get("head") == r[0] and (not r[1] or pr.get("ref") == r[1]))

    def lanes(self, project):
        """Implementation lanes running in one project: its tickets IN_PROGRESS with a worktree."""
        return self.db.execute(
            "SELECT COUNT(*) FROM tickets t JOIN ticket_work w ON w.ticket_id=t.id "
            "WHERE t.status='IN_PROGRESS' AND w.worktree IS NOT NULL AND t.project=?", (project,)).fetchone()[0]

    # No per-project cap on implementation lanes or investigations (Jay, 2026-11-26: "working at all the tasks all
    # the time"). The 2-lane / 2-investigation limits made start, rework, "Fix and continue" and clearing a blocker
    # fail with 409; lanes() and investigating() still count, for the flow view.

    def in_flight(self, project):
        """[(ticket, work, flow, handoffs)] for the project's open tickets past intake (not INBOX / PROPOSED)."""
        out = []
        for (key,) in self.db.execute(
                "SELECT key FROM tickets WHERE project=? AND archived=0 AND status NOT IN "
                "('INBOX','PROPOSED','DONE','DENIED','CANCELLED') ORDER BY number", (project,)).fetchall():
            t = self.ts.get(key)
            w = self.work_row(t["id"])
            fl, hs = self.flow_of(key, t, w)
            out.append((t, w, fl, hs))
        return out

    def investigating(self, project, exclude=None, flying=None):
        """Keys of the project's tickets in investigate with an investigator in the seat."""
        return [t["key"] for t, _w, fl, _h in (flying if flying is not None else self.in_flight(project))
                if t["key"] != exclude and fl["size"] is not None and fl["stage"] == "investigate"
                and t["status"] == "RESEARCHING" and fl["waitingOn"] != "jay"
                and fl["holder"] and fl["holder"]["seat"] == "investigator"]

    def done_worktrees(self):
        """[(key, project, branch, worktree)] of every DONE ticket that still has a recorded worktree."""
        return self.db.execute(
            "SELECT t.key, t.project, t.branch, w.worktree FROM tickets t JOIN ticket_work w ON w.ticket_id=t.id "
            "WHERE t.status='DONE' AND w.worktree IS NOT NULL ORDER BY t.id").fetchall()

    # ---------- writing ----------

    def _tx(self, key, actor, fn, *, defer_work_init=False):
        """Run fn(tid, ticket, work, at) in one transaction; it returns (status_fields, work_fields, events)."""
        at = _now()
        self.ts._begin()
        try:
            tid = self.ts._id_of(key)
            t = self.ts.get(key)
            w = self._row(tid)
            needs_work_row = w is None
            if needs_work_row and not defer_work_init:
                self.db.execute("INSERT INTO ticket_work(ticket_id, updated_at) VALUES (?,?)", (tid, at))
                w = self._row(tid)
            before = self._scope(tid)
            # CC-121: intake and criteria validate under the write lock, before even an INSERT that would roll back.
            fields, work, events = fn(tid, t, w if w is not None else self._empty_work(), at)
            # CC-167: the sign-off seat may only record role, evidence and finding. Checked on the events too, since
            # ask and stale write question rows and return no fields; the raise rolls back every row fn wrote.
            if actor == SECURITY_ENGINEER and (fields or set(work) - {"roles"}
                                               or any(e[0] not in SIGNOFF_EVENTS for e in events)):
                raise TaskError(403, "the security engineer records a sign-off (role, evidence, finding) only")
            if needs_work_row and defer_work_init:
                self.db.execute("INSERT INTO ticket_work(ticket_id, updated_at) VALUES (?,?)", (tid, at))
            changes = self.ts._apply(tid, fields, actor, at, trigger=events[0][1] if events else None) if fields else []
            if work:
                cols = ", ".join(f"{c}=?" for c in work)
                vals = [v if v is None or isinstance(v, (str, int, float)) else json.dumps(v) for v in work.values()]
                self.db.execute(f"UPDATE ticket_work SET {cols}, updated_at=? WHERE ticket_id=?", (*vals, at, tid))
            for kind, text, data in events:
                self.ts._audit(tid, actor, kind, trigger=text, data=data, at=at)
            # CC-116: after the op's own writes and events, so an op that rewrites `confirmed` (a failure gate
            # closing) cannot put a dropped merge OK back, and so a review written here is the "last review".
            # Read by _settle (kept to its signature): this write recorded a user check.
            self._fresh_check = any(e[0] == "pipeline.user_checked" for e in events)
            more, more_events = self._settle(tid, before, at, any(c["field"] == "status" for c in changes))
            self.ts._touch(tid, at)
            self.ts._commit()
        except BaseException:
            self.ts._rollback()
            raise
        return self.ts.get(key), changes + more, events + more_events

    # ---------- CC-116: the scope and spent-approval drops ----------

    def _scope(self, tid):
        """(size, criteria digest, requirements digest) as the ticket's flow row holds them now."""
        f = self._flow(tid)
        return (f["size"], *flow_mod.scope_parts(f))

    @staticmethod
    def _merge_recorded(w):
        """The reviewed PR's merge is on record (merge.pr and review.pr both set and equal, ignoring case). Only
        then is an approval spent legitimately; a merge of another PR, or a review with no PR, is not that."""
        m = (w.get("merge") or {}).get("pr")
        r = (w.get("review") or {}).get("pr")
        return bool(m and r and str(m).lower() == str(r).lower())

    def _spent(self, tid, w):
        """An APPROVE whose ticket went through VERIFYING after its last review with no recorded merge of the
        reviewed PR: Jay's drag to Verifying and back (or a block in between) must not return it to Ready to Merge
        on the old approval (CC-116 c4)."""
        if w["review"]["verdict"] != "APPROVE" or self._merge_recorded(w):
            return False
        last = self.db.execute("SELECT MAX(id) FROM ticket_events WHERE ticket_id=? AND kind='pipeline.review'",
                               (tid,)).fetchone()[0] or 0
        return self.db.execute("SELECT 1 FROM ticket_events WHERE ticket_id=? AND kind='status' AND field='status' "
                               "AND to_value='VERIFYING' AND id>? LIMIT 1", (tid, last)).fetchone() is not None

    def _approval_predates_scope(self, tid, w):
        """CC-104 c8: an APPROVE older than a real criteria, requirements or size edit. CC-116 drops the approval at
        such an edit, so only an edit made before CC-116 existed can leave one: it must not survive the upgrade just
        because a fresh user check now passes. A priority or due edit is no scope event, and a review newer than
        the edit makes the approval current again."""
        if w["review"]["verdict"] != "APPROVE":
            return False
        last = self.db.execute("SELECT MAX(id) FROM ticket_events WHERE ticket_id=? AND kind='pipeline.review'",
                               (tid,)).fetchone()[0] or 0
        for kind, data in self.db.execute("SELECT kind, data FROM ticket_events WHERE ticket_id=? AND id>? AND "
                                          "kind IN ('pipeline.criteria','pipeline.intake')", (tid, last)).fetchall():
            d = json.loads(data or "{}")
            if kind == "pipeline.intake":
                return True
            # An event from before the "changed" key: a criteria count alone is also written by a resubmitted or
            # reordered list, so only CC-100's id lists (added, edited, removed) prove a criteria edit. Requirements
            # and size carry no such evidence; their presence counts (size is only written when it differs).
            if d["changed"] if "changed" in d else (
                    any(d.get(k) for k in ("added", "edited", "removed")) or "requirements" in d or "size" in d):
                return True
        return False

    _fresh_check = False

    def _settle(self, tid, before, at, status_moved):
        """The post-step of every pipeline transaction (and, through TaskStore.update, every hand move): drops what
        no longer holds, in the same transaction. Returns (changes, events) to announce.

        D1, when `before` (the scope the op started with) differs from the scope it left: the user check, the code
        approval, Jay's merge OK and an open merge gate go; a Ready to Merge ticket returns to In Review.
        D2, only when THIS transaction moved the status (an older Ready to Merge row, the first poll after a
        restart or an agent's handoff must not demote, answer 291): a ticket that went through Verifying with no
        recorded merge of its reviewed PR loses the approval and the merge OK on returning to an earlier stage; the
        user check stays. Neither runs for a ticket whose reviewed PR's merge is recorded."""
        w = self._row(tid)
        if w is None:
            return [], []
        key, status = self.db.execute("SELECT key, status FROM tickets WHERE id=?", (tid,)).fetchone()
        f = self._flow(tid)
        rv = w["review"]
        if self._merge_recorded(w):
            return [], []
        has_ok = any(g == "merge" or g.startswith("merge:") for g in w["confirmed"])
        changed = []
        if before is not None:
            now = (f["size"], *flow_mod.scope_parts(f))
            changed = [n for n, a, b in zip(("size", "criteria", "requirements"), before, now) if a != b]
        if changed and (f["userCheck"] is not None or rv["verdict"] == "APPROVE" or has_ok or w["gate"] == "merge"):
            gone = [x for x, on in (("user check", f["userCheck"] is not None),
                                    ("code approval", rv["verdict"] == "APPROVE"), ("merge OK", has_ok),
                                    ("merge gate", w["gate"] == "merge")) if on]
            t = self.ts.get(key)
            data = {"scope": True, "changed": changed, "from": status,
                    "userCheck": "userCheck" in flow_mod.route(f["size"], self._pol(t, f),
                                                                head=w["review"].get("head"))}
            return self._drop(tid, w, f, at, status, True,
                              f"scope changed ({', '.join(changed)}): {', '.join(gone)} dropped; a new user check "
                              f"and code review are needed", data)
        # Only a status move in this transaction or a fresh user check drops it; a write that does neither (an
        # ordinary poll, an agent's handoff) leaves it: answer 291 says nothing is demoted at the upgrade. Until
        # then the merge guards hold the row ("proof owed") and sync_pr does not promote it.
        if (status_moved or self._fresh_check) and status in ("IN_REVIEW", "READY_TO_MERGE") \
                and self._approval_predates_scope(tid, w):
            return self._drop(tid, w, f, at, status, False,
                              "the criteria, requirements or size changed after the approval; approval and merge OK "
                              "dropped, a new code review is needed", {"scope": True, "legacy": True, "from": status})
        if status_moved and STAGE_OF.get(status) in ("PLAN", "BUILD", "REVIEW", "MERGE") and self._spent(tid, w):
            where = rv.get("pr") or "the reviewed PR"
            return self._drop(tid, w, f, at, status, False,
                              f"went to Verifying with no recorded merge of {where}; approval and merge OK dropped",
                              {"spent": True, "from": status})
        return [], []

    def _drop(self, tid, w, f, at, status, check, text, data):
        cols = {}
        if check and f["userCheck"] is not None:
            self._flow_set(tid, at, user_check=None)
        if w["review"]["verdict"] == "APPROVE":
            cols["review_verdict"] = None
        if any(g == "merge" or g.startswith("merge:") for g in w["confirmed"]):
            cols["confirmed"] = json.dumps(_no_merge(w["confirmed"]))
        if w["gate"] == "merge":
            cols.update(gate=None, gate_reason=None)
        if cols:
            self.db.execute(f"UPDATE ticket_work SET {', '.join(f'{c}=?' for c in cols)}, updated_at=? WHERE ticket_id=?",
                            (*cols.values(), at, tid))
        changes = []
        if status == "READY_TO_MERGE":
            data = dict(data, to="IN_REVIEW")
            # system:automation WITH a trigger: without one `_auto` would read this status row as Jay's own move.
            changes = self.ts._apply(tid, {"status": "IN_REVIEW"}, "system:automation", at, trigger=text)
        self.ts._audit(tid, "system:automation", "pipeline.not_ready", trigger=text, data=data, at=at)
        return changes, [("pipeline.not_ready", text, data)]

    def _after_update(self, tid, at):
        """TaskStore.update's hook, inside its transaction and only for a status change: a hand move settles too."""
        return self._settle(tid, None, at, True)

    def _update_settled(self, ticket, payload):
        """After TaskStore.update's COMMIT: queue what the settle dropped for the daemon to announce."""
        changes, events = payload
        if changes or events:
            self.settled.append((ticket, changes, events))

    def _owed(self, tid, t, head=None, pin=None):
        """user_check_owed for this ticket on its own route, or None."""
        f = self._flow(tid)
        pol = self._pol(t, f)
        return flow_mod.user_check_owed(f, flow_mod.route(f["size"], pol, head=head), head=head, pin=pin,
                                        ui=bool(pol.get("ui")))

    OWED_WAY = {
        "READY_TO_MERGE": "the lead runs rework and a new commit is checked and reviewed again, or the user reviewer runs a "
                          "user check now (CC-161), or Jay moves it to In Review in HQ, or drops the label that put a user check on its route",
        # CC-112: a ticket that owes the check because of its PR's files has no label to drop; dropping one would do
        # nothing. Its ways out are a user check, or a PR whose files are only docs, tests or server code outside the user-visible list.
        "FILES": "the lead runs rework and a new commit is checked and reviewed again (a PR whose files are only docs, tests or server code outside the user-visible list needs no check), or the user reviewer runs a user check now (CC-161), or Jay moves it to In Review in HQ",
    }

    @classmethod
    def way_out(cls, pol):
        """The way out of a user check that does not count, for a Ready to Merge ticket: the label step only when a
        label (or flag, or DESIGN type) is what put the check on its route."""
        return cls.OWED_WAY["READY_TO_MERGE" if (pol or {}).get("ui") else "FILES"]

    def owed_text(self, tid, t, code):
        """One sentence for a refusal because the user check does not count, naming the way out for a Ready to Merge
        ticket (CC-116 condition 2: no dead ends). A ticket with no criteria cannot pass at all: the lead replans."""
        f = self._flow(tid)
        out = flow_mod.OWED.get(code, "the user check does not count")
        if code in ("proof", "observations"):
            # CC-104 c8: a pass recorded before proof existed is kept as history but cannot satisfy the new rule.
            out += (" (proof owed: the user reviewer runs a fresh user check with --proof files and an observation "
                    "per criterion)")
        if not f["criteria"]:
            return f"{out}, and {t['key']} has no acceptance criteria to pass: the lead replans it (pipeline_cli replan) and adds one"
        if t["status"] == "READY_TO_MERGE":
            return f"{out}; the way out: {self.way_out(self._pol(t, f))}"
        return out

    @staticmethod
    def _need(t, statuses, op):
        if t["status"] not in statuses:
            raise TaskError(409, f"{t['key']} is {t['status']}; {op} needs {' or '.join(statuses)}")

    @staticmethod
    def _role(w, role, model=None, session=None, at=None):
        roles = dict(w["roles"])
        # CC-067: the same session writing again (role --model, then review) keeps its model; a different
        # session taking the seat must not inherit the previous session's model.
        # CC-072: review trims its session, so a reviewer registered as "rev-1 " by the role step must still count as
        # the same session or it loses its model. Compared trimmed on both sides, only to keep the model: the stored
        # name stays as given, so no other comparison of roles[...]["session"] changes.
        old = roles.get(role) or {}
        if model is None and _trim(session) and _trim(old.get("session")) == _trim(session):
            model = old.get("model")
        roles[role] = {"model": _meta(model, "model"), "session": _meta(session, "session"), "at": at}
        return roles

    def plan(self, key, raw, actor, model=None, session=None):
        plan = clean_plan(raw)

        def fn(tid, t, w, at):
            self._need(t, ("INBOX", "PROPOSED", "RESEARCHING", "READY_TO_IMPLEMENT"), "a plan")
            pol = policy(t)
            f = self._flow(tid)
            if f["size"] in flow_mod.SIZES:
                return self._flow_plan(tid, t, w, f, at, plan, pol, model, session)
            return self._unsized_plan(t, w, pol, plan, model, session, at)
        return self._tx(key, actor, fn)

    def _unsized_plan(self, t, w, pol, plan, model, session, at):
        """plan on a ticket nobody sized: the plan is recorded as proposed and the lead is asked for a size.

        CC-191 (CC-179 c3, option a; GYST-117 started unsized with no technical review): an unsized plan used to be
        accepted at once (or opened Jay's gate), so a ticket reached Ready to Implement with no size and no review,
        and start then refused it. Now no plan is accepted until the ticket is sized and technically reviewed. No
        gate opens here even under the owner policy: sizing makes the ticket risky (define) and plan_review opens
        Jay's gate. A plan gate left open by the old rule is cleared (the plan goes through review once sized, as
        _flow_plan does); "owner:plan" stays sticky. Fixtures that need the old rule use tests.helpers.legacy_plan."""
        work = {"plan": plan, "roles": self._role(w, "planner", model, session, at),
                "confirmed": [g for g in w["confirmed"] if g != "plan"], "plan_state": "proposed"}
        if w["gate"] == "plan":
            work.update(gate=None, gate_reason=None)
        step = "intake" if t["status"] in ("INBOX", "PROPOSED") else "criteria --size"
        events = [("pipeline.plan", "plan recorded; size needed", {"owner": False, "sizeNeeded": True}),
                  ("pipeline.size_needed", f"the lead sizes it: {step}", {"step": step})]
        # Only a ticket already accepted by the old rule moves (back to RESEARCHING); earlier ones stay where intake is.
        return ({"status": "RESEARCHING"} if t["status"] == "READY_TO_IMPLEMENT" else {}), work, events

    def _flow_plan(self, tid, t, w, f, at, plan, pol, model, session):
        """plan on a sized ticket: the plan goes to the technical reviewer; nobody accepts it by recording it."""
        if flow_mod.effective_size(f["size"], pol) == "small":
            raise TaskError(409, f"{t['key']} is small: its route has no investigation; start it")
        if t["status"] not in ("INBOX", "PROPOSED", "RESEARCHING"):
            raise TaskError(409, f"{t['key']} is {t['status']}; its plan was already reviewed (re-plan to change it)")
        if t["status"] != "RESEARCHING":
            raise TaskError(409, f"{t['key']} is {t['status']}; run intake first")
        work = {"plan": plan, "roles": self._role(w, "planner", model, session, at),
                "confirmed": [g for g in w["confirmed"] if g != "plan"], "plan_state": "proposed"}
        if w["gate"] == "plan":     # a risky plan waiting for Jay was replaced: it goes back through review
            work.update(gate=None, gate_reason=None)
        self._flow_set(tid, at, review_due=at, plan_review=None)
        return {}, work, [("pipeline.plan", "plan recorded for technical review", {"owner": False, "review": True})]

    def _pin(self, tid, t, at, actor, ref):
        """The pin itself, inside the caller's transaction: link's body, shared with handoff (CC-194). Returns the
        events to write ([] when the ticket is already pinned to this PR)."""
        project = t["project"]
        if registry.paused(project):
            raise TaskError(409, f"{project} is paused; nothing is pinned there, not even by Jay")
        self._need(t, PIN_STATUSES, "link")
        if not self.participating(t["key"]):
            raise TaskError(409, f"{t['key']} is not in the pipeline yet (it needs an accepted plan)")
        if not isinstance(ref, str) or not PR_REF_RE.fullmatch(ref):
            raise TaskError(400, "pr must be owner/repo#N (N without a leading zero)")
        allowed = {a.lower(): a for a in registry.link_repos(project)}
        slug, _, num = ref.rpartition("#")
        if slug.lower() not in allowed:
            raise TaskError(400, f"{slug} is not on {project}'s list of repositories a ticket may be pinned to "
                                 f"({', '.join(sorted(allowed.values())) or 'none'})")
        canon = f"{allowed[slug.lower()]}#{num}"
        owner = self.pins().get(canon.lower())
        if owner and owner != t["key"]:
            raise TaskError(409, f"{canon} is pinned to {owner}; one PR belongs to one open ticket")
        previous = self._pin_of(tid)
        if previous and previous.lower() == canon.lower():
            return []
        # A display row only: the pin is the event. Never updated or promoted, and not added when a row with
        # another spelling of the same PR is there (links are unique by exact spelling).
        if not self.db.execute("SELECT 1 FROM ticket_links WHERE ticket_id=? AND provider='github' AND kind='pr' "
                               "AND lower(ref)=lower(?)", (tid, canon)).fetchone():
            self.db.execute("INSERT INTO ticket_links(ticket_id, provider, kind, ref, url, title, created_at, "
                            "created_by) VALUES (?,?,?,?,?,?,?,?)",
                            (tid, "github", "pr", canon, github.pr_ref_url(canon), "", at, actor))
        return [("pipeline.linked", f"pinned to {canon}", {"pr": canon, "previous": previous})]

    def link(self, key, ref, actor):
        """CC-071: the lead (or Jay) pins the ticket to the one PR (`owner/repo#N`) that may move it, be reviewed,
        be user-checked and count as its merge. Needed when the PR's branch does not lead with the key (SamVision's
        SV-118-*) or lives in another allow-listed repository (jay-dev). Besides this step only a handoff with `pr`
        pins (CC-194: own repo, head and branch checked); the plain links route never does. The actor is self-asserted (X-CCD-Actor), the same strength as intake."""
        self._lead(actor, "link")

        def fn(tid, t, w, at):
            return {}, {}, self._pin(tid, t, at, actor, ref)
        return self._tx(key, actor, fn)

    def parent(self, key, parent, actor):
        """CC-166: the lead sets an open ticket's parent after intake. Re-running intake to do it replaces the
        criteria (and only works while the ticket is in INBOX or PROPOSED), and PATCH has no project or open-ticket
        check. This touches no flow row: criteria, requirements, size and approvals stay. The two-level and loop rules
        are TaskStore._apply's, and it writes the 'parent' audit row; this adds the pipeline.parent event."""
        self._lead(actor, "parent")
        if not isinstance(parent, str) or not parent.strip():
            raise TaskError(400, "parent must be a ticket key")

        def fn(tid, t, w, at):
            ts = self.ts
            # CC-169: same refusal as link; the CC-166 security review found parent skipped it.
            if registry.paused(t["project"]):
                raise TaskError(409, f"{t['project']} is paused; nothing is pinned there, not even by Jay")
            if t["archived"] or t["status"] in CLOSED_STATUSES:
                raise TaskError(409, f"{t['key']} is {'archived' if t['archived'] else t['status']}; "
                                     f"parent needs an open ticket")
            if not ts.exists(parent):
                raise TaskError(404, f"no ticket {parent}")
            p = ts.get(parent)
            if p["project"] != t["project"]:
                raise TaskError(400, f"{p['key']} is in {p['project']}; a parent is a ticket of the same project")
            if p["archived"] or p["status"] in CLOSED_STATUSES:
                raise TaskError(409, f"{p['key']} is {'archived' if p['archived'] else p['status']}; "
                                     f"a parent must be an open ticket")
            if t["parent"] == p["key"]:
                return {}, {}, []
            return {"parent": p["key"]}, {}, [("pipeline.parent", f"parent set to {p['key']}",
                                               {"parent": p["key"], "previous": t["parent"]})]
        return self._tx(key, actor, fn)

    @staticmethod
    def _start_refusal(t, w, f, pol):
        """CC-138: why start must not open build yet, or None. GYST-117 started unsized with no technical review
        (plan() accepts an unsized plan on the spot) and GYST-111 was sized risky after a legacy accept, so its
        planReview is null. A small ticket (stored and effective) is exempt: its route has no technical review.
        plan_review is cleared only by a new plan or a replan, so this reads the review of the current plan."""
        if f["size"] not in flow_mod.SIZES:
            return (f"{t['key']} has no size; start needs one. The lead re-plans it (pipeline_cli replan), sizes it "
                    f"(pipeline_cli criteria {t['key']} --size standard|risky ...) and the new plan goes through "
                    f"technical review")
        small = flow_mod.effective_size(f["size"], pol) == "small" and f["size"] == "small"
        if not small and (f.get("planReview") or {}).get("verdict") != "APPROVE":
            return (f"{t['key']} is {flow_mod.effective_size(f['size'], pol)} and its plan has no approved technical "
                    f"review; the lead re-plans it (pipeline_cli replan) so a new plan is reviewed")
        return None

    def start(self, key, branch, worktree, actor, model=None, session=None, base=None):
        def fn(tid, t, w, at):
            self._need(t, ("READY_TO_IMPLEMENT",), "start")
            f = self._flow(tid)
            problem = self._start_refusal(t, w, f, policy(t))
            if problem:
                raise TaskError(409, problem)
            if w["gate"] == "plan":      # CC-179: Jay has not approved the (raised) plan yet
                raise TaskError(409, f"{t['key']} waits for Jay's plan approval; build starts after he confirms it")
            small = flow_mod.effective_size(f["size"], policy(t)) == "small" and f["size"] == "small"
            if w["planState"] != "accepted" and not small:
                raise TaskError(409, f"{t['key']} has no accepted plan")
            if not isinstance(branch, str) or not re.match(rf"^{re.escape(t['key'])}-{SLUG_RE}$", branch):
                # CC-071: a repo-native branch starts a ticket only when the lead pinned it to its PR first.
                if not self._pin_of(tid):
                    raise TaskError(400, f"branch must be {t['key']}-<short-slug> (lowercase, digits, hyphens); for a "
                                         f"repo-native branch the lead pins the PR first "
                                         f"(pipeline_cli link {t['key']} --pr owner/repo#N)")
                problem = native_branch_problem(branch, base)
                if problem:
                    raise TaskError(400, f"branch must be {t['key']}-<short-slug> or a safe repo-native name: {problem}")
            if not isinstance(worktree, str) or not worktree.startswith("/") or len(worktree) > 300 \
                    or not re.match(r"^/[A-Za-z0-9._/-]+$", worktree) or "/../" in worktree + "/":
                raise TaskError(400, "worktree must be an absolute path")
            # CC-160 (Jay, Dec 18): a review nobody has taken holds only its own ticket; it shows on the board
            # and the lead fills the seat. It used to refuse start and first plan for the whole project.
            held = self.held(t["key"])
            if held:
                refs = ", ".join(sorted({h["ref"] for h in held}))
                raise TaskError(409, f"{t['key']} waits for Jay: open question(s) or decision(s) on {refs[:200]}. "
                                     f"Leave it for him and take another task.")
            # The implementation runs in the ticket's task session (spec §8): the implementer is seeded with the ticket
            # key, which keeps CC-072's bar (a reviewer must differ) and authorizes no write. CC-234 c1 (GYST-321): the
            # caller's --session used to become the implementer's, so a lead's session was the developer's identity. A
            # lead's session is the coordinator's, recorded by a role event; only the developer's own role step
            # (agent:implementer) names the implementer session.
            roles = self._role(w, "implementer", None if actor in LEADS else model, t["key"].lower(), at)
            events = [("pipeline.started", f"implementation started on {branch}", {"branch": branch})]
            lead_session = _meta(_trim(session), "session") if actor in LEADS and actor != "jay" else None
            if lead_session:
                roles = self._role({"roles": roles}, "coordinator", model, lead_session, at)
                events.append(("pipeline.role", "coordinator reported", {"role": "coordinator", "session": lead_session}))
            return {"status": "IN_PROGRESS", "branch": branch}, {"worktree": worktree, "roles": roles}, events
        return self._tx(key, actor, fn)

    def _one_pr(self, tid, t, pr, head):
        """CC-071: on a pinned ticket the pin is the only PR a review or user check can be about: it must be the
        ticket's own pin (not inert after a re-pin or another ticket's claim), ccd must have seen it open in this
        process, and the head submitted must be the head seen. Unpinned tickets pass untouched."""
        pin = self._pin_of(tid)
        if not pin:
            return None
        if self.pins().get(pin.lower()) != t["key"]:
            raise TaskError(409, f"{t['key']}'s pin {pin} belongs to another ticket now; the lead pins it again")
        if not pr or str(pr.get("ref") or "").lower() != pin.lower() or not pr.get("head"):
            raise TaskError(409, f"{t['key']} is pinned to {pin} and ccd has not seen that PR open; one PR per ticket")
        if pr["head"] != head:
            raise TaskError(409, f"{head[:7]} is not the head of {pin} ({pr['head'][:7]})")
        return pin

    @staticmethod
    def _anchor(w):
        """CC-075: the reviewed delivery PR this ticket already merged, or None. Records written before the
        reviewed keys existed fall back to merge.pr when it is the PR review.pr named (review.pr survives rework)."""
        m = w.get("merge") or {}
        if m.get("reviewedPr"):
            return str(m["reviewedPr"])
        if "reviewed" not in m and m.get("pr") and str(w["review"].get("pr") or "").lower() == str(m["pr"]).lower():
            return str(m["pr"])
        return None

    def _post_merge_guard(self, t, w, pr):
        """CC-075: after a ticket's reviewed PR merged, a review or user check on any other PR is refused (409)
        before anything changes. The route is a new ticket: a child's sibling, or a child of this ticket."""
        anchor = self._anchor(w)
        if not anchor:
            return
        ref = str((pr or {}).get("ref") or "")
        if ref and ref.lower() == anchor.lower():
            return
        # Narrowed (recovery-cto, Jay's workflow): a fix PR after a FAILED VERIFICATION of the anchor stays on the same
        # ticket. Only verify() records verify="fail"; a lead's block or a failed deploy never lifts the guard, and the
        # failure must come after the anchor's merge event.
        tid = self.ts._id_of(t["key"])
        rows = self.db.execute("SELECT id, kind, data FROM ticket_events WHERE ticket_id=? AND kind IN "
                               "('pipeline.merged','pipeline.blocked','pipeline.verified') ORDER BY id", (tid,)).fetchall()
        anchor_id = max((i for i, _, d in rows if str(json.loads(d or "{}").get("pr") or "").lower() == anchor.lower()),
                        default=None)
        verdicts = [json.loads(d or "{}").get("verify") for i, k, d in rows
                    if anchor_id is not None and i > anchor_id and k in ("pipeline.blocked", "pipeline.verified")]
        verdicts = [v for v in verdicts if v in ("fail", "pass")]
        if verdicts and verdicts[-1] == "fail":
            return
        parent = t.get("parent") or t["key"]
        raise TaskError(409, f"{t['key']}'s reviewed PR {anchor} already merged; {ref or 'a PR with no visible ref'} "
                             f"needs its own ticket: intake --parent {parent} (one PR per ticket)")

    def review(self, key, verdict, head, actor, findings=(), model=None, session=None, pr=None):
        if verdict not in ("APPROVE", "REQUEST_CHANGES"):
            raise TaskError(400, "verdict must be APPROVE or REQUEST_CHANGES")
        if not isinstance(head, str) or not SHA_RE.fullmatch(head):
            raise TaskError(400, "head must be the PR head commit SHA")
        # CC-072: both verdicts name their reviewer session, refused before anything is written. Without it a
        # REQUEST_CHANGES skipped the own-work check below and could write a verdict and a cycle anonymously.
        session = session.strip() if isinstance(session, str) else None
        if not session:
            raise TaskError(400, "say which fresh reviewer session reviews (--session)")
        rows = [self._finding(f) for f in (findings or [])]

        def fn(tid, t, w, at):
            self._need(t, ("IN_REVIEW", "READY_TO_MERGE"), "a review")
            pin = self._one_pr(tid, t, pr, head)
            self._post_merge_guard(t, w, pr)
            # CC-072: the refusal covers REQUEST_CHANGES too, so an implementer cannot write a review verdict
            # (and a cycle count) on its own ticket; only a fresh reviewer session may.
            # Both sides trimmed the same way: an implementer session stored before the trim (with a trailing
            # space) must still match its own spelling. Stored records are compared, never rewritten.
            # CC-234 c2: no longer only the implementer's: a session that held any other seat, now or before (planner,
            # tech reviewer, user reviewer, design reviewer, security engineer, coordinator, verifier), is no review.
            held = self._barred_sessions(tid, t, "reviewer", w)
            impl = {s for seat, s in self._seat_sessions(tid, w) if seat == "implementer"} | {t["key"], t["key"].lower()}
            if actor == "agent:implementer" or session in impl:
                raise TaskError(409, "the implementer cannot review its own work; a fresh reviewer must")
            if session in held:
                raise TaskError(409, "this session held another seat on the ticket (planner, technical or user reviewer, "
                                     "security engineer, coordinator or verifier); a fresh reviewer session must review")
            if verdict == "APPROVE":
                # CC-112: the files the caller read with this head decide whether the route owes a check; a read
                # for another head is never stored here.
                if pr and pr.get("head") == head:
                    self._surface_store(tid, pr, at)
                    self._protected_store(tid, pr, at)       # CC-193
                f = self._flow(tid)
                pol = self._pol(t, f)
                rt = flow_mod.route(f["size"], pol, head=head)
                ui = bool(pol.get("ui"))
                code = flow_mod.user_check_owed(f, rt, head=head, ui=ui)
                if code in ("none", "head"):
                    raise TaskError(409, f"{t['key']} has not passed its user check at {head[:7]}; "
                                         f"the code review approves after it")
                if code:       # CC-116: the criteria, requirements or size changed (or not all marked) since it
                    raise TaskError(409, f"{t['key']}'s user check no longer counts: {flow_mod.OWED[code]}; "
                                         f"the code review approves after a new one")
                if pin and flow_mod.user_check_owed(f, rt, head=head, pin=pin, ui=ui):
                    raise TaskError(409, f"the user check of {t['key']} was not on {pin}; it is checked again there")
            roles = self._role(w, "reviewer", model, session, at)
            for f in rows:
                self.db.execute("INSERT INTO ticket_findings(ticket_id, at, source, scope, category, summary, head) "
                                "VALUES (?,?,?,?,?,?,?)", (tid, at, "review", f["scope"], f["category"], f["summary"], head))
            if verdict == "REQUEST_CHANGES":
                cycles = w["review"]["cycles"] + 1
                work = {"review_verdict": verdict, "review_head": head, "review_pr": (pr or {}).get("ref"),
                        "review_cycles": cycles, "roles": roles, "confirmed": _no_merge(w["confirmed"])}
                if w["gate"] == "merge":
                    work.update(gate=None, gate_reason=None)
                events = [("pipeline.review", f"changes requested at {head[:7]} (cycle {cycles})",
                           {"verdict": verdict, "head": head, "cycles": cycles, "findings": len(rows)})]
                status = {"status": "IN_REVIEW"} if t["status"] != "IN_REVIEW" else {}
                if cycles >= MAX_REVIEW_CYCLES:
                    reason = f"{cycles} review cycles requested changes"
                    work.update(gate="failure", gate_reason=reason,
                                blocked=_keep_plan_gate(w, {"stage": "REVIEW", "reason": reason, "at": at}))
                    events.append(("pipeline.blocked", reason, {"stage": "REVIEW"}))
                    status = {"status": "BLOCKED"}
                return status, work, events
            work = {"review_verdict": verdict, "review_head": head, "review_pr": (pr or {}).get("ref"), "roles": roles}
            events = [("pipeline.review", f"approved at {head[:7]}", {"verdict": verdict, "head": head})]
            status = {}
            if self._spent(tid, w):
                # CC-116 finding 1: a row an old build returned from Verifying still holds Jay's merge OK. This
                # review's own event would make `_spent` false before `_settle` looks, so the spent OK is consumed
                # here, before the replacement approval is written and before `_ready` decides the gate. Polls and
                # handoffs leave such rows alone (condition 1); only this explicit review reaches here.
                if w["gate"] == "merge":
                    work.update(gate=None, gate_reason=None)
                w = dict(w, confirmed=_no_merge(w["confirmed"]), gate=work.get("gate", w["gate"]))
                work["confirmed"] = w["confirmed"]
            prev_pr = str(w["review"].get("pr") or "").lower()
            changed = (bool(w["review"].get("head") or prev_pr)
                       and (head != w["review"]["head"] or str((pr or {}).get("ref") or "").lower() != prev_pr))
            if changed:
                # CC-152: Jay's merge OK is stored by head only, and a gate opened for the old PR or head says
                # nothing about this one. Whenever the reviewed PR or the head changes (also to a PR that sits at
                # an old head again), drop every merge OK and the gate, and re-decide from IN_REVIEW: _ready opens a
                # new gate, and only when CI is green, so a replacement PR with red CI holds no pending gate. The
                # same PR at the same head (red CI turned green) keeps its OK.
                w = dict(w, confirmed=_no_merge(w["confirmed"]))
                work["confirmed"] = w["confirmed"]
                if w["gate"] == "merge":
                    work.update(gate=None, gate_reason=None)
                if t["status"] == "READY_TO_MERGE":
                    status = {"status": "IN_REVIEW"}
                    t = dict(t, status="IN_REVIEW")
            st2, more, ev = self._ready(t, dict(w, gate=work.get("gate", w["gate"]),
                                                review={"verdict": verdict, "head": head, "pr": (pr or {}).get("ref"),
                                                        "cycles": w["review"]["cycles"]}), pr)
            status = st2 or status
            work.update(more)
            return status, work, events + ev
        return self._tx(key, actor, fn)

    def _gate_due(self, t, w, head):
        """Jay must accept this merge and has not: the project is `owner`, or the ticket needs acceptance, or the
        project is `low-risk` while ccd's auto-merge is switched off; and no `merge:<head>` approval is recorded."""
        low_risk_off = policy(t)["merge"] == "low-risk" and not self.auto_merge
        return (needs_acceptance(t, w) or low_risk_off) and not _merge_ok(w["confirmed"], head)

    def _ready(self, t, w, pr):
        """IN_REVIEW → READY_TO_MERGE when the recorded approval covers the PR's current head and CI is green."""
        rv = w["review"]
        if t["status"] != "IN_REVIEW" or rv["verdict"] != "APPROVE" or not pr:
            return {}, {}, []
        if w["gate"] == "plan":     # CC-179: a merge gate must not overwrite Jay's open plan gate (one gate slot)
            return {}, {}, []
        if rv.get("pr") and pr.get("ref") != rv["pr"]:
            return {}, {}, []   # another PR on this ticket says nothing about the reviewed one
        if pr.get("head") != rv["head"] or not pr.get("ciGreen") or pr.get("draft"):
            return {}, {}, []
        # CC-116: an approval does not promote a ticket whose user check no longer counts (scope edited, a label
        # put a check on its route): nothing is written, so the poll adds no event per tick.
        tid = self.ts._id_of(t["key"])
        if self._owed(tid, t, head=rv["head"]):
            return {}, {}, []
        # CC-193: a PR that changes a protected path needs the security engineer's pass at this exact head. The row
        # stays at In Review; one event per head tells the board why (a poll adds nothing per tick).
        why = self.security_owed(tid, t, rv["head"])
        if why:
            if self._security_owed_noted(tid, rv["head"]):
                return {}, {}, []
            try:
                st = self._security_state(tid, t, rv["head"])
            except Exception:     # noqa: BLE001 — the hold stands; only the event's detail is lost
                st = {}
            return {}, {}, [("pipeline.security_owed", f"held at {rv['head'][:7]}: {why}",
                             {"head": rv["head"], "files": st.get("hit") or [], "unknown": bool(st.get("unknown")),
                              "risky": self._is_risky(tid, t)})]
        # "–" (no checks configured) counts as ready, but the record must not call it green.
        none = bool(pr.get("ciNone"))
        work, events = {}, [("pipeline.ready_to_merge",
                             f"approved head {rv['head'][:7]} with {'no CI checks' if none else 'green checks'}",
                             {"ci": "none" if none else "green"})]
        if self._gate_due(t, w, rv["head"]):
            work = {"gate": "merge",
                    "gate_reason": f"PR {pr.get('ref') or ''} approved and {'has no CI checks' if none else 'green'}".strip()}
            events.append(("pipeline.gate_opened", "merge gate", {"gate": "merge"}))
        return {"status": "READY_TO_MERGE"}, work, events

    def _surface_store(self, tid, pr, at):
        """Keep ccd's read of the PR's changed files with the ticket (rounds.surface, no schema change), written only
        when it differs so an ordinary poll adds no row."""
        rec = flow_mod.surface_read(pr)
        if rec is None:
            return
        f = self._flow(tid)
        cur = (f["rounds"] or {}).get("surface")
        # The files of one head never change, so a later poll that could not read them (cut short, or a node without
        # a list) must not undo a complete read of the same head and PR; only a new head starts over.
        if rec.get("unread") and isinstance(cur, dict) and not cur.get("unread") \
                and (cur.get("head"), cur.get("ref")) == (rec["head"], rec["ref"]):
            return
        # The newest read wins here only for a force-push back to an earlier head, or a poll node without a seq
        # stamp (sync_pr drops a stamped late response before this point, CC-112 c2). A read for another head owes the
        # check (surface_owed(read, head) is asked for the exact head decided), so a wrong-head read never lets a PR
        # through; the next poll reads the current head and repairs it. (Remembering earlier heads left the ticket
        # stuck on a stale read.)
        if cur != rec:
            self._flow_set(tid, at, rounds=dict(f["rounds"], surface=rec))

    def _poll_gate(self, tid, pr, at):
        """CC-112 c2: strict ordering of poll results. `pr["seq"]` grows with every stored GitHub result, so a node whose
        seq is not greater than the last one applied for the same PR is a late (or repeated) response and changes
        nothing. The last applied seq of each PR lives in rounds["poll"] ({ref: seq}), the ticket's existing JSON field, so it survives a
        restart and needs no migration. A node without a seq is not ordered and is applied as before."""
        seq = pr.get("seq")
        if not isinstance(seq, (int, float)) or isinstance(seq, bool):
            return True
        f = self._flow(tid)
        # One key per PR (lowercase ref): a poll of PR B never reads, replaces or resets PR A's last seq.
        polls = dict((f["rounds"] or {}).get("poll") or {})
        # CC-112 c2: the first form was one record {ref, seq}. Read it as that PR's entry (it names its own PR), so a
        # stale poll after an upgrade or restart is still refused; the next write stores the per-PR map.
        if "seq" in polls and "ref" in polls:
            old = polls.pop("seq"), str(polls.pop("ref") or "").lower()
            if old[1] and isinstance(old[0], (int, float)) and not isinstance(old[0], bool):
                polls.setdefault(old[1], old[0])
        ref = str(pr.get("ref") or "").lower()
        last = polls.get(ref)
        if isinstance(last, (int, float)) and not isinstance(last, bool) and seq <= last:
            return False
        polls[ref] = seq
        self._flow_set(tid, at, rounds=dict(f["rounds"] or {}, poll=polls))
        return True

    def poll_fresh(self, key, pr):
        """True when this poll node is newer than the last one applied for the PR (and records it). The daemon asks
        before it moves a ticket to review, so a stale node cannot do what sync_pr's own check would have refused."""
        out = []
        self._tx(key, "system:automation", lambda tid, t, w, at: (out.append(self._poll_gate(tid, pr, at)), ({}, {}, []))[1])
        return out[0]

    @staticmethod
    def _no_carry_note(pr):
        """CC-192: why a new head that the daemon looked at was not carried (the reason the proof gave)."""
        bm = pr.get("baseMerge")
        return f" (not carried: {str(bm['reason'])[:80]})" if isinstance(bm, dict) and bm.get("ok") is not True \
            and bm.get("reason") else ""

    def _bound(self, tid, w, f=None):
        """The head the recorded approval (APPROVE) or, failing that, the passing user check is bound to."""
        rv = w["review"]
        if rv["verdict"] == "APPROVE" and rv.get("head"):
            return rv["head"]
        f = f if f is not None else self._flow(tid)
        return self._passed_head(f)

    @staticmethod
    def _passed_head(f):
        """The head a passing user check is bound to, or None. Whether it passes is asked of user_check_owed, the one
        function that reads a stored check's result (test_only_the_one_function_reads_a_checks_result)."""
        head = (f["userCheck"] or {}).get("head")
        return head if head and flow_mod.user_check_owed(f, head=head) != "none" else None

    def bound_head(self, key):
        """CC-192: the head the ticket's records are bound to (read-only; the daemon asks before it reads GitHub)."""
        tid = self.ts._id_of(key)
        w = self._row(tid)
        return self._bound(tid, w) if w else None

    def carry_candidates(self):
        """CC-192: {pr ref (lower case): (key, bound head)} for tickets in review whose records a base merge could carry."""
        out = {}
        for key, tid in self.db.execute("SELECT key, id FROM tickets WHERE status IN ('IN_REVIEW', 'READY_TO_MERGE') "
                                        "AND archived=0").fetchall():
            w = self._row(tid)
            if not w:
                continue
            f = self._flow(tid)
            head = self._bound(tid, w, f)
            ref = w["review"].get("pr") or (f["userCheck"] or {}).get("pr")
            if head and ref:
                out[str(ref).lower()] = (key, head)
        return out

    def _base_merge_plan(self, tid, t, w, pr):
        """CC-192: "carry", "hold" or None (today's rules). A carry needs the daemon's proof for exactly this head and
        every guard below; "hold" is the same proof while CI on the new head is not real green yet."""
        bm = pr.get("baseMerge")
        if not isinstance(bm, dict) or bm.get("ok") is not True or t["status"] not in ("IN_REVIEW", "READY_TO_MERGE"):
            return None
        f = self._flow(tid)
        h0 = self._bound(tid, w, f)
        rv, uc = w["review"], f["userCheck"] or {}
        ref = str(rv.get("pr") or uc.get("pr") or "").lower()
        if not (h0 and pr.get("head") and bm.get("from") == h0 and bm.get("to") == pr["head"] and pr["head"] != h0
                and ref and ref == str(pr.get("ref") or "").lower()):
            return None
        # What does not carry: an approval that went back through Verifying or is older than a scope edit, and a user
        # check that is owed for any reason but the head (scope, criteria, proof, files), judged at the old head.
        if self._spent(tid, w) or self._approval_predates_scope(tid, w) or self._owed_for_carry(tid, t, h0, pr["head"]):
            return None
        if not pr.get("ciGreen") or pr.get("ciNone") or pr.get("draft"):
            return "hold"
        return "carry"

    def _owed_for_carry(self, tid, t, h0, h1):
        """CC-192: user_check_owed for the check at the OLD head on the route the NEW head's files give. The poll stores
        the new head's file read first, so asking _owed(head=h0) reads no files for h0 and puts a user check on the
        route of a small ticket that has none (docs, tests, server code), which dropped its approval."""
        f = self._flow(tid)
        pol = self._pol(t, f)
        return flow_mod.user_check_owed(f, flow_mod.route(f["size"], pol, head=h1), head=h0, ui=bool(pol.get("ui")))

    def _base_merge_hold(self, t, w, pr):
        """CC-192: a proven base merge whose CI is not green yet (red, pending, no checks, or a draft) keeps the
        approval and the user check at the old head and promotes nothing. A READY_TO_MERGE ticket goes back to review
        (Jay's merge OK was for the old head); a ticket already in review writes nothing per poll."""
        dirty = t["status"] == "READY_TO_MERGE" or w["confirmed"] != _no_merge(w["confirmed"]) or w["gate"] == "merge"
        if not dirty:
            return {}, {}, []
        work = {"confirmed": _no_merge(w["confirmed"])}
        if w["gate"] == "merge":
            work.update(gate=None, gate_reason=None)
        status = {"status": "IN_REVIEW"} if t["status"] == "READY_TO_MERGE" else {}
        events = [("pipeline.not_ready", f"back to review: waiting for green CI on a base merge (new head {pr['head'][:7]})",
                   {"head": pr["head"]})] if status else []
        return status, work, events

    def _carry(self, tid, w, pr, at):
        """CC-192: move the records bound to the old head to the new one. Returns the ticket_work columns and the audit
        event; the user check and criteria (flow columns) are written here, inside the caller's transaction."""
        rv, f = w["review"], self._flow(tid)
        h0, h1 = pr["baseMerge"]["from"], pr["head"]
        records, work = [], {"confirmed": _no_merge(w["confirmed"])}
        if rv["verdict"] == "APPROVE" and rv.get("head") == h0:
            work["review_head"] = h1
            records.append("approval")
        uc = f["userCheck"] or {}
        if self._passed_head(f) == h0:
            crit = [dict(c, head=h1) if isinstance(c, dict) and c.get("head") == h0 else c for c in f["criteria"]]
            self._flow_set(tid, at, user_check=dict(uc, head=h1, carriedFrom=h0), criteria=crit)
            records.append("user_check")
        if w["gate"] == "merge":
            work.update(gate=None, gate_reason=None)
        via = pr["baseMerge"].get("via") or []
        if any(sg.get("head") in [h0, *via] for sg in self._security_signoffs(tid, self._events(tid))):
            records.append("security")     # counts at h1 through this event (_signoff_heads); the record is untouched
        bm = pr["baseMerge"]
        base = str(bm.get("base") or "")
        return work, [("pipeline.review_carried",
                       f"checks carried from {h0[:7]} to {h1[:7]}: {len(via) + 1} merge{'s' if via else ''} of the base (last at {base[:7]}), PR diff unchanged, CI green",
                       {"from": h0, "to": h1, "via": list(via), "base": base, "baseBranch": bm.get("baseBranch"), "reason": bm["reason"], "records": records,
                        "diff": bm.get("diff")})]

    def _named_pr(self, tid, w):
        """The PR a ticket names: the reviewed one, else the one its user check passed on (CC-112 round 4, CC-174)."""
        return w["review"].get("pr") or (self._flow(tid)["userCheck"] or {}).get("pr")

    def named_pr(self, key):
        """Read-only _named_pr for the daemon, which decides from one snapshot whether that PR is closed (CC-174)."""
        tid = self.ts._id_of(key)
        return self._named_pr(tid, self._row(tid) or self._empty_work())

    @staticmethod
    def _pr_number(ref):
        m = re.fullmatch(r"([^#\s]+)#(\d+)", str(ref or "").strip())
        return (m.group(1).lower(), int(m.group(2))) if m else None

    def _replacement_ok(self, w, named, ref, replaces):
        """CC-174: re-check the daemon's claim inside the transaction, so a forged or stale `replaces` is ignored: it
        must be the named PR, in the same repo, older than this one, and not a PR this ticket already merged
        (CC-075 post-merge guard)."""
        a, b = self._pr_number(replaces), self._pr_number(ref)
        if not (named and replaces and a and b and str(replaces).lower() == str(named).lower()
                and a[0] == b[0] and b[1] > a[1]):
            return False
        m = w.get("merge") or {}
        return not (str(self._anchor(w) or "").lower() == str(replaces).lower()
                    or str(m.get("pr") or "").lower() == str(replaces).lower())

    def sync_pr(self, key, pr, ordered=False, replaces=None):
        """ccd's GitHub poll, per linked PR: promote a covered approval, or invalidate a stale one. A user check that
        passed on another head of the same PR is cleared: the new commits are checked again. `ordered`: the caller ran
        poll_fresh for this node already (CC-112 c2). `replaces` (CC-174): the daemon saw the named PR gone from a
        complete open list and this newer PR open on the ticket's branch; the new PR's read is stored and an approval
        or user check that was for the closed PR is dropped, never carried or promoted."""
        def fn(tid, t, w, at):
            # CC-112: the surface read comes first, so this poll's promotion below is decided on the files of the
            # head it is promoting. The poll node carries head and files together; a read for another PR on the
            # ticket (not the reviewed one) is not stored.
            rv0 = w["review"]
            # CC-112 round 4: a poll result that comes late for an older PR of the ticket changes nothing. The PR the
            # ticket names is the reviewed one, else the one its user check passed on; a result for any other PR
            # must not replace the stored read or clear the pass or approval.
            cur_pr = self._named_pr(tid, w)
            repl = self._replacement_ok(w, cur_pr, pr.get("ref"), replaces)     # CC-174
            if cur_pr and not repl and str(pr.get("ref") or "").lower() != str(cur_pr).lower():
                return {}, {}, []
            if not ordered and not self._poll_gate(tid, pr, at):
                return {}, {}, []
            if repl or not (rv0.get("pr") and pr.get("ref") != rv0["pr"]):
                self._surface_store(tid, pr, at)
                self._protected_store(tid, pr, at)           # CC-193
                self._head_seen_store(tid, pr, at, rv0.get("head"))     # CC-210
            # CC-192: a head proven to be only a merge of the base into the reviewed head keeps the records, once CI is
            # green on it. Until then nothing is dropped and nothing is bound to the new head.
            plan = None if repl else self._base_merge_plan(tid, t, w, pr)    # CC-174: nothing carries onto a new PR
            carry_work, carry_events = {}, []
            if plan == "hold":
                return self._base_merge_hold(t, w, pr)
            if plan == "carry":
                carry_work, carry_events = self._carry(tid, w, pr, at)
                w = dict(w, review=dict(w["review"], head=carry_work.get("review_head", w["review"]["head"])),
                         confirmed=carry_work["confirmed"], gate=carry_work.get("gate", w["gate"]),
                         gateReason=carry_work.get("gate_reason", w["gateReason"]))
            self._carrying = (tid, pr["baseMerge"]["from"], pr["head"], tuple(pr["baseMerge"].get("via") or ())) if plan == "carry" else None
            try:
                status, work, events = inner(tid, t, w, at, repl)
            finally:
                self._carrying = None
            work = dict(carry_work, **work)
            events = carry_events + events
            f = self._flow(tid)
            uc = f["userCheck"] or {}
            # (subscript, not `.get("result")`: test_user_check_gate lets only flow.user_check_owed read a result that way.)
            if repl and uc and uc["result"] == "pass" and str(uc.get("pr") or "").lower() == str(replaces).lower():
                # CC-174: user_check_owed reads the head only, so a pass on the closed PR at the same head would count
                # for the new PR. A check is never carried to another PR: cleared whatever the head.
                self._flow_set(tid, at, user_check=None)
                return status, work, events + [("pipeline.user_check_stale",
                                                f"{replaces} closed; {pr.get('ref')} opened on the same branch; "
                                                f"the user check was for {replaces}", {"head": pr.get("head")})]
            # `pr.get("head") and`: a poll node without a head must never clear a good pass (CC-116 condition 4).
            if pr.get("head") and flow_mod.user_check_owed(f, head=pr["head"]) == "head" \
                    and (not uc.get("pr") or uc["pr"] == pr.get("ref")):
                self._flow_set(tid, at, user_check=None)
                events = events + [("pipeline.user_check_stale",
                                    f"new PR head {pr['head'][:7]}; the user check was for {str(uc.get('head'))[:7]}"
                                    f"{self._no_carry_note(pr)}", {"head": pr["head"]})]
            return status, work, events

        def inner(tid, t, w, at, repl=False):
            rv = w["review"]
            if repl:
                # CC-174: stop here, so _ready and the merge gate below never see the new PR: it needs a review of its
                # own. Only an approval recorded for the closed PR goes; any other gate and reason stay.
                if rv["verdict"] != "APPROVE":
                    return {}, {}, []
                work = {"review_verdict": None, "confirmed": _no_merge(w["confirmed"]),
                        "gate": None if w["gate"] == "merge" else w["gate"],
                        "gate_reason": None if w["gate"] == "merge" else w["gateReason"]}
                return ({"status": "IN_REVIEW"} if t["status"] == "READY_TO_MERGE" else {}), work, \
                    [("pipeline.review_stale", f"PR {replaces} closed; PR {pr.get('ref')} opened on the same branch; "
                                               f"approval was for {replaces}", {"head": pr.get("head")})]
            if rv.get("pr") and pr.get("ref") != rv["pr"]:
                return {}, {}, []
            if t["status"] == "READY_TO_MERGE" and rv["verdict"] == "APPROVE" and pr.get("head") \
                    and pr["head"] != rv["head"]:
                # The head stays recorded (the ticket is still in the pipeline); the approval and any
                # merge authorisation were for the old head, so both go.
                work = {"review_verdict": None, "confirmed": _no_merge(w["confirmed"]),
                        "gate": None if w["gate"] == "merge" else w["gate"],
                        "gate_reason": None if w["gate"] == "merge" else w["gateReason"]}
                return {"status": "IN_REVIEW"}, work, [("pipeline.review_stale",
                                                        f"new PR head {pr['head'][:7]}; approval was for {rv['head'][:7]}"
                                                        f"{self._no_carry_note(pr)}",
                                                        {"head": pr["head"]})]
            if t["status"] == "READY_TO_MERGE" and rv["verdict"] == "APPROVE" and (not pr.get("ciGreen") or pr.get("draft")):
                why = "checks are not green" if not pr.get("ciGreen") else "the PR is a draft again"
                work = {"gate": None, "gate_reason": None} if w["gate"] == "merge" else {}
                return {"status": "IN_REVIEW"}, work, [("pipeline.not_ready", f"back to review: {why}", {})]
            if t["status"] == "READY_TO_MERGE" and rv["verdict"] == "APPROVE" and pr.get("head") == rv["head"] \
                    and not w["gate"] and self._gate_due(t, w, rv["head"]) \
                    and not self._owed(tid, t, head=rv["head"]) and not self._approval_predates_scope(tid, w) \
                    and not self.security_owed(tid, t, rv["head"]):     # CC-193: no merge gate for an unsigned row
                # Ready before the rules changed (or before auto-merge was switched off): the merge gate that
                # `_ready` opens only on the IN_REVIEW → READY_TO_MERGE move is opened now, so it is in Needs Jay.
                none = bool(pr.get("ciNone"))
                return {}, {"gate": "merge", "gate_reason": f"PR {pr.get('ref') or ''} approved and "
                                                            f"{'has no CI checks' if none else 'green'}".strip()}, \
                    [("pipeline.gate_opened", "merge gate", {"gate": "merge"})]
            if t["status"] == "IN_REVIEW" and self._spent(tid, w):
                # A row old code already returned from Verifying on a spent approval: not promoted again. A fresh
                # APPROVE (a new review event) makes it ordinary again.
                return {}, {}, []
            # CC-104 c8: not here but in _ready's review caller: the review event is not written yet at that point,
            # so only the poll (an approval already on record) can ask whether a scope edit is newer than it.
            if self._approval_predates_scope(tid, w):
                return {}, {}, []
            return self._ready(t, w, pr)
        t = self.ts.get(key)
        if t["status"] not in ("IN_REVIEW", "READY_TO_MERGE"):
            return t, [], []
        return self._tx(key, "system:automation", fn)

    def merge_candidates(self, project):
        """Keys of the project's tickets ccd's auto-merge should look at: READY_TO_MERGE, no gate open, an
        approving review recorded, Jay's `merge:<head>` decision not given, and nothing recorded yet for that
        reviewed head (a hold, a merge or a failure is final for a head: only a new head, which needs a new review,
        makes it a candidate again)."""
        out = []
        for key, tid, head, confirmed in self.db.execute(
                "SELECT t.key, t.id, w.review_head, w.confirmed FROM tickets t JOIN ticket_work w ON w.ticket_id=t.id "
                "WHERE t.project=? AND t.status='READY_TO_MERGE' AND t.archived=0 AND w.gate IS NULL "
                "AND w.review_verdict='APPROVE' AND w.review_head IS NOT NULL ORDER BY t.id", (project,)).fetchall():
            if _merge_ok(json.loads(confirmed) if confirmed else [], head):
                continue    # Jay already decided about this head (he closed a merge gate): ccd does not second-guess
            if not self.auto_merge_marked(tid, head):
                out.append(key)
        return out

    def auto_merge_marked(self, tid, head):
        """True when the latest auto-merge event on this ticket (held, merged or failed) is for this head."""
        marks = ",".join("?" * len(AUTO_MERGE_KINDS))
        r = self.db.execute(f"SELECT data FROM ticket_events WHERE ticket_id=? AND kind IN ({marks}) "
                            "ORDER BY id DESC LIMIT 1", (tid, *AUTO_MERGE_KINDS)).fetchone()
        return bool(r) and json.loads(r[0] or "{}").get("head") == head

    def hold_merge(self, key, head, reason, failed=False):
        """ccd's auto-merge would not (or could not) merge this ticket's PR at `head`: open a merge gate in Needs
        Jay with the reason and record why. Never reopens a gate that is already open, and does nothing when
        `head` is not the reviewed head any more or the ticket has left READY_TO_MERGE."""
        reason = _text(re.sub(r"[\x00-\x1f\x7f]+", " ", str(reason or "")).strip()[:280], 280, "reason",
                       multiline=False) or "no reason given"
        kind = "pipeline.auto_merge_failed" if failed else "pipeline.auto_merge_held"
        said = "auto-merge failed" if failed else "auto-merge held"

        def fn(tid, t, w, at):
            if t["status"] != "READY_TO_MERGE" or w["gate"] or w["review"]["head"] != head:
                return {}, {}, []
            return {}, {"gate": "merge", "gate_reason": f"{said}: {reason}"[:300]}, \
                [(kind, f"{said} at {str(head)[:7]}: {reason}", {"head": head, "reason": reason}),
                 ("pipeline.gate_opened", "merge gate", {"gate": "merge"})]
        return self._tx(key, "system:auto-merge", fn)

    def auto_merged(self, key, head, pr_ref, ci):
        """ccd merged the PR (gh succeeded). Records it; the ticket moves to VERIFYING when the GitHub poll sees the
        merge, through `merged()` as for any merge. `ci` is "none" or "green": the text never says green for none."""
        checks = "no CI checks" if ci == "none" else "CI green"
        return self._tx(key, "system:auto-merge", lambda tid, t, w, at: (
            {}, {}, [("pipeline.auto_merged", f"{pr_ref} merged by ccd at {str(head)[:7]} ({checks})",
                      {"head": head, "pr": pr_ref, "ci": ci})]))

    def branch_updated(self, key, pr_ref, head):
        """CC-204: Jay pressed Update from main and GitHub accepted it. One timeline note and nothing else: no status,
        review, gate or confirmation changes here. What happens to the records is the base-merge carry's decision once
        the merge commit's CI is green (CC-192)."""
        return self._tx(key, "jay", lambda tid, t, w, at: (
            {}, {}, [("pipeline.branch_updated",
                      f"main merge into {pr_ref} requested at {str(head)[:7]} by Jay; the base-merge carry decides once CI is green",
                      {"pr": pr_ref, "head": head})]))

    def approved_at_head(self, key, head, pr_ref):
        """CC-110: "approved" for the base-change alert (tech review, round 2): the ticket's recorded review is APPROVE
        for this PR (review.pr) at this head, the same test pin_merged makes."""
        if not isinstance(head, str) or not head or not pr_ref:
            return False
        rev = (self.work(key) or {}).get("review") or {}
        return (rev.get("verdict") == "APPROVE" and str(rev.get("head") or "").lower() == head.lower()
                and str(rev.get("pr") or "").lower() == str(pr_ref).lower())

    def base_changed(self, key, pr_ref, base, target, stage):
        """CC-110: a delivery PR (approved or pinned) has a base other than the project branch. Written by the GitHub
        poll only, once per (PR, base, stage). The merge decision is not touched here."""
        # CC-110 review: a repeat poll is a no-op that never opens the write transaction. Going through _tx would
        # touch the ticket's updated_at (and settle) on every poll, and insert a work row, for nothing.
        tid = self.ts._id_of(key)
        for (d,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind='pipeline.base_changed'",
                                    (tid,)).fetchall():
            x = json.loads(d or "{}")
            if x.get("pr") == pr_ref and x.get("base") == base and x.get("stage") == stage:
                return self.ts.get(key), [], []
        def fn(tid, t, w, at):
            where = "before it merged" if stage == "before_merge" else "after it merged"
            return {}, {}, [("pipeline.base_changed", f"{pr_ref} base is {base}, not {target}, {where}",
                             {"pr": pr_ref, "base": base, "target": target, "stage": stage})]
        return self._tx(key, "system:automation", fn)

    @staticmethod
    def _live_releases(events):
        """CC-140: each release receipt on the ticket, newest release first (the first is the headline)."""
        out = []
        for _at, _actor, kind, _f, _a, _b, data in events:
            if kind != "pipeline.live_release":
                continue
            try:
                d = json.loads(data or "{}") if isinstance(data, str) else (data or {})
            except ValueError:
                continue
            out.append({"sha": d.get("sha"), "build": d.get("build"), "releasedAt": d.get("releasedAt"),
                        "to": d.get("to")})
        return sorted(out, key=lambda r: str(r["releasedAt"] or ""), reverse=True)

    def receipt_facts(self):
        """(merges, have, mark) for the receipt pass: every recorded merge, the receipts already written, and the
        highest merge event id (the pass re-runs only when the log or that id changed)."""
        from . import receipts
        mark = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM ticket_events WHERE kind='pipeline.merged'").fetchone()[0]
        return receipts.merge_candidates(self.db), receipts.existing(self.db), mark

    def receipt_shas(self):
        from . import receipts
        return {s for _k, s in receipts.existing(self.db) if s}

    def live_release(self, key, sha, build, released_at, to):
        """CC-140: this ticket's merge `sha` first shipped in healthy Go Live build `build` at `released_at` (UTC).
        An append-only event, one per (ticket, sha); it changes no status, gate, approval or deploy field. A replay
        is a no-op that never opens the write transaction (so it does not touch updated_at)."""
        def have(tid):
            for (d,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND "
                                        "kind='pipeline.live_release'", (tid,)).fetchall():
                if json.loads(d or "{}").get("sha") == sha:
                    return True
            return False
        if have(self.ts._id_of(key)):
            return self.ts.get(key), [], []

        def fn(tid, t, w, at):
            if have(tid):
                return {}, {}, []
            return {}, {}, [("pipeline.live_release", f"shipped in build {build}",
                             {"sha": sha, "build": build, "releasedAt": released_at, "to": to})]
        return self._tx(key, "system:automation", fn)

    def _merge_allowed_by(self, tid, w, pr_ref, head):
        """CC-117: who allowed this merge, from records only Jay (`confirm`) or ccd (`auto_merged`) can write; an
        evidence note, which any agent can write, is never read. `jay:<via>` needs Jay's live OK for this head (J1),
        a recorded APPROVE of this PR at this head (J2) and Jay's stamped confirm naming this PR at this head (J3):
        merge:<head> names a head only, so without J3 one PR's OK would pass for another PR at the same head.
        A confirm written before CC-117 has no stamp and gives `nobody`: a false `jay:` is the harmful error."""
        if not head:
            return "unknown"
        pr_l, head_l = str(pr_ref).lower(), head.lower()
        rv = w["review"]
        if _merge_ok(w["confirmed"], head) and rv["verdict"] == "APPROVE" \
                and str(rv.get("pr") or "").lower() == pr_l and str(rv.get("head") or "").lower() == head_l:
            for (d,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND actor='jay' AND "
                                        "kind='pipeline.gate_confirmed' ORDER BY id DESC", (tid,)):
                x = json.loads(d or "{}")
                if x.get("gate") == "merge" and "head" in x and str(x["head"]).lower() == head_l:
                    if str(x.get("pr") or "").lower() == pr_l:
                        return f"jay:{x.get('via') or 'ui'}"
                    break
        for (d,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND "
                                    "kind='pipeline.auto_merged'", (tid,)):
            x = json.loads(d or "{}")
            if str(x.get("pr") or "").lower() == pr_l and str(x.get("head") or "").lower() == head_l:
                return "ccd:low-risk"
        return "nobody"

    def _merge_flagged(self, tid, pr, head):
        """CC-117: this (PR, head) already has its unreviewed-merge warning, whatever the case of either and whichever
        path (ordinary, pinned, non-moving) wrote it. One warning per merge, not per path."""
        pr_l, head_l = str(pr).lower(), str(head or "").lower()
        for (d,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND "
                                    "kind='pipeline.unreviewed_merge'", (tid,)):
            x = json.loads(d or "{}")
            if str(x.get("pr")).lower() == pr_l and str(x.get("head") or "").lower() == head_l:
                return True
        return False

    def merged(self, key, pr_ref, sha=None, head=None):
        """A linked PR merged (the GitHub poll moved the ticket to VERIFYING): record it, close the merge gate.
        CC-117: `head` is the PR head GitHub reports (not the merge commit `sha`); the row and the event record it
        with who allowed the merge, and a merge nobody allowed gets one warning."""
        head = head.lower() if isinstance(head, str) and SHA_RE.fullmatch(head.lower()) else None

        def fn(tid, t, w, at):
            rv = w["review"]
            # CC-075: a reviewed delivery PR becomes the anchor; a stray unreviewed merge never replaces it.
            anchor = self._anchor(w)
            reviewed = rv["verdict"] == "APPROVE" and str(rv.get("pr") or "").lower() == str(pr_ref).lower()
            allowed = self._merge_allowed_by(tid, w, pr_ref, head)
            merge = {"pr": pr_ref, "sha": sha, "at": at, "reviewed": reviewed,
                     "reviewedPr": pr_ref if reviewed else anchor, "head": head, "allowedBy": allowed}
            work = {"merge": merge}
            if w["gate"] == "merge":
                work.update(gate=None, gate_reason=None)
            events = [("pipeline.merged", f"{pr_ref} merged", {"pr": pr_ref, "sha": sha, "head": head, "allowedBy": allowed})]
            missing = []
            plan_open = w["gate"] == "plan"
            if plan_open:
                missing.append("while Jay's plan gate was open (it stays open)")
            if rv["verdict"] != "APPROVE":
                missing.append("without a recorded approval")
            if allowed == "nobody":
                missing.append("with no recorded Jay OK for that PR at that head")
            elif allowed == "unknown":
                missing.append("with no head from GitHub, so Jay's OK could not be checked")
            if missing and not self._merge_flagged(tid, pr_ref, head):
                events.append(("pipeline.unreviewed_merge", f"{pr_ref} merged " + " and ".join(missing),
                               dict({"pr": pr_ref, "head": head, "allowedBy": allowed, "reviewed": reviewed},
                                    **({"planGate": True} if plan_open else {}))))
            return {}, work, events
        t = self.ts.get(key)
        tid = self.ts._id_of(key)
        # CC-117: the same PR in another case is the same merge (the reviewed test above already lowers both).
        if t["status"] != "VERIFYING" or str(((self._row(tid) or {}).get("merge") or {}).get("pr") or "").lower() \
                == str(pr_ref).lower():
            return t, [], []
        return self._tx(key, "system:automation", fn)

    def pin_merged(self, key, ref, head, sha=None):
        """CC-071: the PR a ticket is pinned to merged. The ticket moves to VERIFYING only when that PR is its pin,
        the recorded review approved this very PR at the head that merged, and this merge is not already recorded.
        One transaction. A merge nobody approved leaves the status alone and writes one note per PR (the lead
        moves it by hand); a merge replayed after a reopen, or seen without its head (data stored before this
        field was fetched), is ignored."""
        if not isinstance(head, str) or not SHA_RE.fullmatch(head):
            return self.ts.get(key), [], []

        def fn(tid, t, w, at):
            pin = self._pin_of(tid)
            if not pin or pin.lower() != str(ref).lower() or self.pins().get(pin.lower()) != t["key"] \
                    or t["status"] not in ("IN_PROGRESS", "IN_REVIEW", "READY_TO_MERGE") \
                    or (w["merge"] or {}).get("pr") == pin:
                return {}, {}, []
            rv = w["review"]
            # CC-071: a PR first seen already merged while the ticket is still IN_PROGRESS must never advance it,
            # but the lead still gets the unreviewed-merge note.
            # CC-104: a merge that happened while the ticket's user check was still owed (a pass with no proof, a
            # scope edit) was not covered by a check that counts, so only Jay moves it. The row is left exactly as it is.
            owed = self._owed(tid, t, head=head) if t["status"] != "IN_PROGRESS" else None
            if t["status"] == "IN_PROGRESS" or rv["verdict"] != "APPROVE" or str(rv.get("pr") or "").lower() != pin.lower() or rv["head"] != head or owed:
                # CC-117: once per (PR, head), any case: another head is its own merge, another case is the same one.
                if self._merge_flagged(tid, pin, head):
                    return {}, {}, []
                why = (f"while its user check was owed ({flow_mod.OWED.get(owed, owed)})" if owed
                       else "without an approval of that PR at that head")
                plan_open = w["gate"] == "plan"
                if plan_open:
                    why += " while Jay's plan gate was open (it stays open)"
                # CC-104 plan step 6: a merge that outran an owed check is Jay's to move, not the lead's.
                who = "only Jay moves" if owed else "the lead moves"
                return {}, {}, [("pipeline.unreviewed_merge",
                                 f"{pin} merged at {head[:7]} {why}; {who} {t['key']} by hand",
                                 {"pr": pin, "head": head, "allowedBy": self._merge_allowed_by(tid, w, pin, head),
                                  "reviewed": str(rv.get("pr") or "").lower() == pin.lower() and rv["head"] == head
                                  and rv["verdict"] == "APPROVE", **({"planGate": True} if plan_open else {})})]
            # CC-075: this merge was approved at this head, so it becomes the anchor (a later reviewed fix replaces an older one).
            allowed = self._merge_allowed_by(tid, w, pin, head)
            work = {"merge": {"pr": pin, "sha": sha, "at": at, "reviewed": True,
                              "reviewedPr": pin, "head": head, "allowedBy": allowed}}
            if w["gate"] == "merge":
                work.update(gate=None, gate_reason=None)
            events = [("pipeline.merged", f"{pin} merged", {"pr": pin, "sha": sha, "head": head, "allowedBy": allowed})]
            plan_open = w["gate"] == "plan"
            if (allowed == "nobody" or plan_open) and not self._merge_flagged(tid, pin, head):
                note = " ".join(x for x in (
                    "with no recorded Jay OK for that PR at that head" if allowed == "nobody" else "",
                    "while Jay's plan gate was open (it stays open)" if plan_open else "") if x)
                events.append(("pipeline.unreviewed_merge", f"{pin} merged at {head[:7]} {note}",
                               dict({"pr": pin, "head": head, "allowedBy": allowed, "reviewed": True},
                                    **({"planGate": True} if plan_open else {}))))
            return {"status": "VERIFYING"}, work, events
        return self._tx(key, "system:automation", fn)

    def verify(self, key, result, evidence, actor, model=None, session=None, developer=False):
        if result not in ("pass", "fail"):
            raise TaskError(400, "result must be pass or fail")
        evidence = _text(evidence, 2000, "evidence")
        if not evidence:
            raise TaskError(400, "say what was verified")

        def fn(tid, t, w, at):
            self._need(t, ("VERIFYING",), "verification")
            # CC-234 c1: a verification is written under the verifier's own seat session, so no other seat, and no
            # request with no actor header, records "verified".
            self._seat_write(tid, t, actor, session, developer, "verify")
            ev = evidence
            auto = (w.get("deploy") or {}).get("auto") or {}
            if result == "pass" and auto.get("policy"):
                # CC-128 c4: a verification of an automatic deploy record names the policy and the release it came from.
                tag = f" [policy {auto['policy']}; release {str(auto.get('to') or '')[:12]}]"
                ev = evidence[:2000 - len(tag)] + tag
            work = {"verification": {"result": result, "evidence": ev, "at": at, "by": actor},
                    "roles": self._role(w, "verifier", model, session, at)}
            if result == "fail":
                reason = f"verification failed: {evidence}"[:300]
                work.update(gate="failure", gate_reason=reason, blocked=_keep_plan_gate(w, {"stage": "VERIFY", "reason": reason, "at": at}))
                # CC-075: verify="fail" is what lets a fix PR on this ticket through the post-merge guard.
                return {"status": "BLOCKED"}, work, [("pipeline.blocked", reason, {"stage": "VERIFY", "verify": "fail"})]
            status, more, events = self._after_verify(t, w)
            work.update(more)
            return status, work, [("pipeline.verified", "verification passed", {"verify": "pass"})] + events
        return self._tx(key, actor, fn)

    def _auto_deploy_ok(self, w):
        """CC-128: the deploy record in `w` is a policy pass and the policy is on, under the same enable, right now.
        Only then does it stand in for Jay's deploy gate. Off (or off and on again) means the gate opens as usual."""
        d = w.get("deploy") or {}
        a = d.get("auto") or {}
        if d.get("result") != "pass" or not a.get("policy") or self.auto_authority is None:
            return False
        try:
            cur = self.auto_authority()
        except Exception:  # noqa: BLE001 — an unreadable switch is off
            return False
        return bool(cur.get("on")) and cur.get("auditId") is not None and cur.get("auditId") == a.get("enableAuditId")

    def auto_deployed(self, key, result, release, audit=None):
        """CC-128: record one automatic deployed pass or fail for a ticket the release carried, as system:auto-deploy.
        One transaction (F5): the switch is read, eligibility is rechecked, the ticket is written and the system
        audit row (`audit(ticket, kind, text)`) is written, all under the same write lock. Never overwrites an existing
        deploy result; a closed ticket keeps its status and gates; only commandcenter tickets whose merge commit is
        in `release["shas"]` and only while the policy is on under `release["enableAuditId"]`."""
        if result not in ("pass", "fail"):
            raise TaskError(400, "result must be pass or fail")

        def fn(tid, t, w, at):
            if t["project"] != "commandcenter":
                raise TaskError(409, f"{t['key']} is not a commandcenter ticket")
            cur = self.auto_authority() if self.auto_authority is not None else {"on": False}
            if not cur.get("on") or cur.get("auditId") != release.get("enableAuditId"):
                raise TaskError(409, "auto-deploy is off, or was switched again since this release began")
            sha = (w.get("merge") or {}).get("sha")
            if not sha or sha not in release["shas"]:
                raise TaskError(409, f"{t['key']} has no merge commit in this release")
            d = w.get("deploy") or {}
            if d.get("result"):
                raise TaskError(409, f"{t['key']} already has a deploy result")
            closed = t["status"] in CLOSED_STATUSES
            if not closed and t["status"] != "VERIFYING":
                raise TaskError(409, f"{t['key']} is {t['status']}, not VERIFYING or closed")
            policy_id = release["policy"]
            auto = {"policy": policy_id, "enableAuditId": release["enableAuditId"], "from": release["from"],
                    "to": release["to"], "web": release["web"], "ci": release.get("ci"),
                    "releasedAt": release.get("releasedAt"), "outsideWindow": bool(release.get("outsideWindow"))}
            evidence = (f"automatic: policy {policy_id} (enabled by audit row {release['enableAuditId']}); release "
                        f"{release['from'][:12]}..{release['to'][:12]}, web {release['web']}; the release check "
                        f"{'passed' if result == 'pass' else 'failed'}"
                        + (f"; CI run {release['ci']['run']} attempt {release['ci']['attempt']}" if release.get("ci") else "")
                        + ("; released outside the weekly window" if release.get("outsideWindow") else ""))
            # CC-128 review (P1): build a clean live record. A pending preview/dev request carries approvedAt and
            # approvedBy="policy"; inheriting them would let a manual live pass after Off ride on that approval.
            # Only an existing LIVE request keeps its own request and approval (Jay's, for that request).
            keep = {k: v for k, v in d.items() if k in ("what", "verification", "requestedAt", "requestedBy",
                                                         "approvedAt", "approvedBy", "urgent")} if d.get("env") == "live" else {}
            d = dict(keep, env="live", result=result, evidence=evidence, deployedAt=at, deployedBy="system:auto-deploy",
                     auto=auto)
            self.db.execute("INSERT INTO ticket_evidence(ticket_id, at, actor, stage, kind, ref, note) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (tid, at, "system:auto-deploy", "VERIFY", "deploy", f"live deployment {result} (automatic)",
                             evidence))
            events = [("pipeline.auto_deployed", f"automatic live deployment {result} by policy {policy_id}",
                       {"policy": policy_id, "result": result, "to": release["to"]})]
            if audit is not None:
                for kind, text, _data in events:
                    audit(t, kind, text)
            if closed:
                return {}, {"deploy": d}, events
            if result == "fail":
                work = {"deploy": dict(d, approvedAt=None)}
                reason = f"live deployment failed: {evidence}"[:300]
                work.update(gate="failure", gate_reason=reason, blocked=_keep_plan_gate(w, {"stage": "VERIFY", "reason": reason, "at": at}))
                return {"status": "BLOCKED"}, work, events + [("pipeline.blocked", reason, {"stage": "VERIFY"})]
            work = {"deploy": d}
            # CC-128 review (P2): a stored deploy gate (opened by verify or by a live request) is satisfied by this
            # pass whatever order they came in; clear only that gate (a ui gate or another hold is kept).
            if w["gate"] == "deploy":
                work.update(gate=None, gate_reason=None)
            if (w["verification"] or {}).get("result") == "pass":
                status, more, ev = self._after_verify(t, dict(w, deploy=d, gate=None if w["gate"] == "deploy" else w["gate"]))
                work.update(more)
                return status, work, events + ev
            return {}, work, events
        return self._tx(key, "system:auto-deploy", fn)

    def _after_verify(self, t, w):
        # CC-187: Jay's plan gate is still owed (CC-179 raise after review). A verify, deployed or automatic pass must
        # not replace it with a ui/deploy gate or close the ticket; confirm(plan) runs this once he answers.
        if w["gate"] == "plan":
            return {}, {}, []
        pol = policy(t)
        f = self._flow(t["id"])
        risky = f["size"] in flow_mod.SIZES and flow_mod.effective_size(f["size"], pol) == "risky"
        for g, on in (("ui", pol["ui"]), ("deploy", pol["deploy"] or risky)):
            if g == "deploy" and on and self._auto_deploy_ok(w):
                continue    # CC-128: Jay's standing policy, on right now under the enable that recorded this pass
            if on and g not in w["confirmed"]:
                return {}, {"gate": g, "gate_reason": "verified; owner check left"}, \
                    [("pipeline.gate_opened", f"{g} gate", {"gate": g})]
        d = w.get("deploy") or {}
        if d.get("result") == "fail" or (d.get("requestedAt") and d.get("result") != "pass"):
            # CC-128 review (P1): an automatic failure has no requestedAt, yet a failed live release must never close
            # as DONE; it needs a successful replacement deployment first.
            # A live deployment was asked for: the ticket closes only once it is deployed and verified live.
            # Its deploy gate (if Jay has not approved yet) stays open.
            return {}, {}, []
        if self._children(t["id"])["open"]:
            return {}, {}, []       # children first: the parent waits in VERIFYING for the lead's close
        if f["size"] in flow_mod.SIZES and flow_mod.effective_size(f["size"], pol) != "small" and not f["closing"]:
            return {}, {}, []       # standard / risky: the lead's closing note finishes it (`close`)
        return {"status": "DONE"}, {"gate": None, "gate_reason": None}, [("pipeline.done", "done", {})]

    def release_items(self, project, start, cutoff, since, now, pulled=(), urgent_after=None):
        """Read-only (CC-078): what the release digest for the window starting at `start` lists, from one read of
        ticket_work. scheduled: a live deploy waiting for this window, or an open merged ticket whose merge is on or
        before the window's cutoff and has no live deploy request yet (Go Live ships main as it is). verified: a live
        deploy that passed after `since`, closed tickets included. held: a live deploy waiting for a later window.
        Urgent deploys have no window and are not listed. Changes nothing.
        CC-088, for a correction email: keys in `pulled` (Jay pulled them by Slack reply) move from scheduled to held,
        marked "pulled"; with `urgent_after`, "urgent" lists the live deploys Jay approved as urgent after that
        time, whatever they did next (a deploy that passed seconds later, or a closed ticket, is still an urgent
        approval the correction email owes: CC-088 c3). With neither, the output is exactly the digest's."""
        out = {"scheduled": [], "verified": [], "held": []}
        if urgent_after is not None:
            out["urgent"] = []
        rows = self.db.execute(
            "SELECT t.key, t.title, t.status, w.merge, w.deploy FROM tickets t JOIN ticket_work w ON w.ticket_id=t.id "
            "WHERE t.project=?", (project,)).fetchall()
        for key, title, status, merge, deploy in rows:
            m = json.loads(merge) if merge else {}
            d = json.loads(deploy) if deploy else {}
            row = {"key": key, "title": title}
            live = d.get("env") == "live"
            # Tracked on its own, before the deployment's result or the ticket's status can drop it (CC-088 c3).
            if urgent_after is not None and d.get("urgent") and live and (d.get("approvedAt") or 0) > urgent_after:
                out["urgent"].append(dict(row))
            if live and d.get("result") == "pass":
                if (d.get("deployedAt") or 0) > since:
                    out["verified"].append(row)
                continue
            if status in CLOSED:
                continue
            if d.get("urgent"):
                continue
            this = out["scheduled"]
            if key in pulled:
                row["pulled"] = True
                this = out["held"]
            if live and d.get("requestedAt") and not d.get("result"):
                held = self._held({"project": project}, {"merge": m, "deploy": d}, now)
                if held == start:
                    this.append(row)
                elif held and held > start:
                    out["held"].append(row)
            elif m.get("at") is not None and m["at"] <= cutoff:
                this.append(row)
        for v in out.values():
            v.sort(key=lambda r: (r["key"].rsplit("-", 1)[0], int(r["key"].rsplit("-", 1)[-1])))
        return out

    def release_facts(self, project, keys, now, db=None):
        """Read-only (CC-081, the automatic-release dry run): items {key: {status, env, requested, result, urgent,
        verified, heldUntil, deployedAt}} for the `keys` found in `project`, and lastPass / lastFail, the newest live
        deploy recorded pass / fail on any of its tickets. One read of ticket_work, on `db` (the dry run's own
        connection, in its worker thread) or this store's. Changes nothing."""
        want = set(keys)
        items, last = {}, {"pass": None, "fail": None}
        for key, status, merge, deploy, verification in (db or self.db).execute(
                "SELECT t.key, t.status, w.merge, w.deploy, w.verification FROM tickets t "
                "LEFT JOIN ticket_work w ON w.ticket_id=t.id WHERE t.project=?", (project,)):
            d = json.loads(deploy) if deploy else {}
            if d.get("env") == "live" and d.get("result") in last:
                # one time check for everything the dry run reads (CC-081): an unreadable pass is ignored, an
                # unreadable fail counts as failing now, so a bad deployedAt can neither show health nor hide a fail
                t = autorelease_mod.read_time(d.get("deployedAt"))
                if t is None and d["result"] == "fail":
                    t = time.time()
                if t is not None:
                    last[d["result"]] = max(last[d["result"]] or 0, t)
            if key not in want:
                continue
            m = json.loads(merge) if merge else {}
            held = None
            if d.get("env") == "live" and d.get("requestedAt") and not d.get("result") and not d.get("urgent"):
                held = self._held({"project": project}, {"merge": m, "deploy": d}, now)
            items[key] = {"status": status, "env": d.get("env"), "requested": bool(d.get("requestedAt")),
                          "result": d.get("result"), "urgent": bool(d.get("urgent")),
                          "verified": (json.loads(verification) if verification else {}).get("result") == "pass",
                          "heldUntil": held, "deployedAt": d.get("deployedAt")}
        return {"items": items, "lastPass": last["pass"], "lastFail": last["fail"]}

    @staticmethod
    def release_dry_run(db, project, key, text, data, guard=None):
        """CC-081: one append-only `release.dry_run` event (actor system:auto-release) on `db`, the dry run's own
        connection, and nothing else: no status, gate, work row or updated_at. The kind is not pipeline.*, so
        idle/stale, Slack, the daily counts and the shadow engine never read it as a step (security review
        condition 3). Written only for a ticket of `project`, and at most once per ticket, window and phase, so a
        retry after a partial write never duplicates it. True when it wrote. `guard` is asked once the write lock is held,
        before the write and again before the commit: when it says no (the stop file appeared) nothing stays written
        and the result is None."""
        db.execute("BEGIN IMMEDIATE")
        try:
            if guard is not None and not guard():
                db.execute("ROLLBACK")
                return None
            row = db.execute("SELECT id FROM tickets WHERE key=? AND project=?", (key, project)).fetchone()
            done = row is None or db.execute(
                "SELECT 1 FROM ticket_events WHERE ticket_id=? AND kind='release.dry_run' "
                "AND json_extract(data, '$.window')=? AND json_extract(data, '$.phase')=? LIMIT 1",
                (row[0], data["window"], data["phase"])).fetchone() is not None
            if not done:
                db.execute("INSERT INTO ticket_events(ticket_id, at, actor, kind, trigger, data) VALUES (?,?,?,?,?,?)",
                           (row[0], _now(), "system:auto-release", "release.dry_run", str(text)[:300],
                            json.dumps(data)))
            if guard is not None and not guard():   # the stop file appeared during the write: undo it (CC-081)
                db.execute("ROLLBACK")
                return None
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return not done

    def _held(self, t, w, at):
        """The unix start of the release window this ticket's live deploy waits for, or None."""
        if self.releases is None:
            return None
        # A change with no recorded merge (a needs:deploy or config-only ticket) is placed by when its deploy was
        # asked for; with neither, by now (and an open window then lets it through: release.hold).
        when = (w.get("merge") or {}).get("at") or (w.get("deploy") or {}).get("requestedAt")
        return self.releases.hold(t["project"], when, at)

    def confirm(self, key, gate, actor, via=None, urgent=False, plan_digest_seen=None):
        """Jay closes an owner gate. Only `jay` (and the API also requires Developer Unlock). `via` marks a
        live-deploy approval whose message only asks Claude to PREPARE: "go-live" (Go Live) gives approvedBy
        "jay:go-live", "gate" (the ticket's deploy gate) gives "jay:gate". Either way the event says the deploy was
        approved for a PREPARED deploy that Jay confirms in the pane. "slack" (his reply in the Slack DM) gives
        "jay:slack": the agent records its plan (deploy_plan) and Jay confirms it from Slack (deploy_go), which
        `deployed --result pass` requires. The record is still a full live-deploy approval
        and permits `deployed` (it checks only approvedAt; the pane confirmation is Jay's, and nothing here can
        check it). `plan_digest_seen` (a plan approved from a Slack DM): the plan gate closes only if the plan is still
        the one Jay saw, checked in this transaction."""
        if actor != "jay":
            raise TaskError(403, "only Jay closes an owner gate")
        if gate not in GATES:
            raise TaskError(400, f"gate must be one of {', '.join(GATES)}")
        # CC-083: the deploy fallback below treats other sources as full live approvals.
        if via == "messages" and (gate not in {"plan", "failure", "ui"} or urgent
                                  or (gate == "plan" and not plan_digest_seen)):
            raise TaskError(403, "Messages approvals are limited to a shown plan, blocker or UI gate")
        by = f"{actor}:{via}" if via else actor
        said = ("approved for a prepared deploy (Jay confirms in the pane)" if via in ("go-live", "gate")
                else "approved for a prepared deploy (Jay confirms it from Slack)" if via == "slack"
                else "Jay approved the live deployment")

        def fn(tid, t, w, at):
            if w["gate"] != gate:
                raise TaskError(409, f"{t['key']} has no open {gate} gate")
            if plan_digest_seen is not None and (gate != "plan" or plan_digest(w["plan"]) != plan_digest_seen):
                raise TaskError(409, f"{t['key']}'s plan changed since Jay saw it; nothing was approved")
            if urgent:
                # Risky as the flow reads it: sized risky, or made risky by its labels / flags / type.
                if gate != "deploy" or flow_mod.effective_size(self._flow(tid)["size"], policy(t)) != "risky":
                    raise TaskError(409, "only a risky ticket's live deploy can be approved as urgent")
                if not (w["deploy"] or {}).get("requestedAt") and not policy(t)["deploy"]:
                    raise TaskError(409, "no live deploy is waiting: approve the release, then request the deploy")
                if (w["deploy"] or {}).get("requestedAt"):
                    w = dict(w, deploy=dict(w["deploy"], urgent=True, heldUntil=None))
            if gate == "merge":
                code = self._owed(tid, t, head=w["review"]["head"])
                if code:
                    raise TaskError(409, f"{t['key']} cannot be approved for merge: {self.owed_text(tid, t, code)}")
                # CC-118 c3: Jay's merge OK is never recorded for a head the security rule still holds.
                held = self.security_owed(tid, t, w["review"]["head"])
                if held:
                    raise TaskError(409, held)
            add = {f"merge:{w['review']['head']}"} if gate == "merge" else {gate} - {"failure"}
            confirmed = sorted(set(w["confirmed"]) | add)
            work = {"confirmed": confirmed, "gate": None, "gate_reason": None}
            events = [("pipeline.gate_confirmed", f"Jay confirmed the {gate} gate", {"gate": gate, "via": via or "ui"})]
            if via == "messages":
                events[0][2]["approvedBy"] = by
            if urgent:
                events.append(("pipeline.deploy_urgent", "Jay approved it as urgent: no release window", {}))
            if gate == "plan":
                work["plan_state"] = "accepted"
                if self._flow(tid)["reviewDue"] is not None:
                    self._flow_set(tid, at, review_due=None)
                # CC-179: a plan gate raised on a ticket already in build or review must not send it backwards.
                # Review finding: a merge outside Merge ready leaves VERIFYING with the gate open, so only the
                # statuses before a plan exists move to READY_TO_IMPLEMENT; any later status keeps itself.
                if t["status"] not in ("INBOX", "PROPOSED", "RESEARCHING"):
                    # CC-187: a ticket verified while the gate was open waits in VERIFYING; do what the pass skipped.
                    if t["status"] == "VERIFYING" and (w["verification"] or {}).get("result") == "pass":
                        status, more, ev = self._after_verify(t, dict(w, gate=None, confirmed=confirmed))
                        work.update(more)
                        return status, work, events + ev
                    return {}, work, events
                return {"status": "READY_TO_IMPLEMENT"}, work, events
            if gate == "failure":
                stage = (w["blocked"] or {}).get("stage") or "PLAN"
                work.update(blocked=None, review_cycles=0 if stage == "REVIEW" else w["review"]["cycles"])
                fs = (w["blocked"] or {}).get("flowStage")
                if fs in ("techReview", "userCheck"):
                    rounds = dict(self._flow(tid)["rounds"], **{fs: 0})
                    self._flow_set(tid, at, rounds=rounds)
                back = RESUME_STATUS.get(stage, "RESEARCHING")
                if (w["blocked"] or {}).get("planGate"):
                    # CC-179: the block replaced Jay's plan gate (one gate slot); his approval is still owed, so the
                    # gate comes back with the ticket, in the status it was in.
                    work.update(gate="plan", gate_reason=w["blocked"]["planGate"])
                    if (w["blocked"] or {}).get("fromStatus") in ("READY_TO_IMPLEMENT", "IN_PROGRESS", "IN_REVIEW"):
                        back = w["blocked"]["fromStatus"]
                # CC-099: a small ticket's route has no investigation, so RESEARCHING is a dead end (plan
                # refuses it, start needs READY_TO_IMPLEMENT). Only a ticket that WAS ready to implement when
                # block recorded it goes back there: size alone would skip intake (blocked in INBOX/PROPOSED)
                # or a pending plan review. No recorded status (older block): today's behaviour.
                if stage == "PLAN" and (w["blocked"] or {}).get("fromStatus") == "READY_TO_IMPLEMENT" \
                        and flow_mod.effective_size(self._flow(tid)["size"], policy(t)) == "small":
                    back = "READY_TO_IMPLEMENT"
                return {"status": back}, work, events
            if gate == "deploy" and not (w["deploy"] or {}).get("requestedAt") and not policy(t)["deploy"]:
                # A risky ticket's release approval (the flow): Jay approves the release; nothing is deployed and
                # no live deploy is requested by it. The ticket goes on as after any owner check.
                events.append(("pipeline.release_approved", "Jay approved the release", {}))
            elif gate == "deploy" and not (w["deploy"] or {}).get("requestedAt"):
                # The deploy gate came from the ticket's needs:deploy flag, with no request yet: Jay's
                # approval IS the request. Nothing is deployed by clicking — the agent deploys next, records
                # it with `deployed --env live`, and only then does the ticket close.
                work["deploy"] = {"env": "live", "what": t["title"], "verification": (w["verification"] or {}).get("evidence") or "",
                                  "requestedAt": at, "requestedBy": "policy:needs_deploy", "approvedAt": at,
                                  "approvedBy": by, "result": None, **({"urgent": True} if urgent else {})}
                events.append(("pipeline.deploy_approved", said, {}))
                return {}, work, events
            if gate == "deploy" and (w["deploy"] or {}).get("requestedAt") and not (w["deploy"] or {}).get("result"):
                # Jay approved a live deployment that has not happened yet: the agent deploys next and
                # records it with `deployed`; the ticket closes only after that, verified live.
                work["deploy"] = dict(w["deploy"], approvedAt=at, approvedBy=by)
                events.append(("pipeline.deploy_approved", said, {}))
                return {}, work, events
            if gate in ("ui", "deploy") and t["status"] == "VERIFYING" and (w["verification"] or {}).get("result") == "pass":
                status, more, ev = self._after_verify(t, dict(w, confirmed=confirmed))
                work.update(more)
                return status, work, events + ev
            if gate == "merge":
                # CC-117: merge:<head> names a head only. Naming the PR in this event is what lets a later merge
                # prove Jay OK'd this PR at this head; nothing else reads it, and no check above changes.
                events[0][2].update(pr=w["review"]["pr"], head=w["review"]["head"])
            return {}, work, events
        return self._tx(key, actor, fn)

    @staticmethod
    def handoff_pr_precheck(actor, body, project):
        """CC-194: the checks on a handoff's `pr` that need no GitHub data, run before the daemon's one read and again
        inside handoff. Returns (canonical ref, PR number) or None when the handoff names no PR. A pin decides which
        PR moves, is reviewed and merged, so (CC-073) only the implementer and the leads may write one this way."""
        pr = body.get("pr") if isinstance(body, dict) else None
        if pr is None:
            return None
        if actor != "agent:implementer" and actor not in LEADS:
            raise TaskError(403, "handoff --pr is the developer's or the lead's")
        if not isinstance(pr, str) or not PR_REF_RE.fullmatch(pr):
            raise TaskError(400, "pr must be owner/repo#N (N without a leading zero)")
        if body.get("head") is None:
            raise TaskError(400, "pr needs head: the PR head commit this handoff is about (--head)")
        own = registry.github_of(project)
        slug, _, num = pr.rpartition("#")
        # Limit a: a handoff pins only the ticket's own repository. Extra link_repos (jay-dev) stay link-only: a
        # cross-repo pin is the lead's decision (CC-071) and such a PR has no poll record to check it against.
        if not own or slug.lower() != own.lower():
            raise TaskError(400, f"{slug} is not {project}'s own repository ({own or 'none'}); "
                                 f"a handoff pins only a PR there, the lead pins others with link")
        return f"{own}#{num}", num

    def handoff(self, key, body, actor, pr_seen=None, linked=None, session=None, developer=False):
        if not isinstance(body, dict):
            raise TaskError(400, "handoff must be an object")
        h = {k: _text(body.get(k), 2000, k) for k in ("done", "decisions", "next", "blockers")}
        if not any(h.values()):
            raise TaskError(400, "a handoff says at least one of done, decisions, next, blockers")
        owner = clean_owner(body.get("owner"))
        if owner:
            h["owner"] = owner      # who takes `next`; with it a blocked ticket no longer needs triage
        # CC-164: the PR head this handoff is about, so a reworked ticket whose fix is already pushed can return to
        # review (new_head). Checked after the text rule: a head alone is not a handoff.
        head = body.get("head")
        if head is not None:
            if not isinstance(head, str) or not SHA_RE.fullmatch(head):
                raise TaskError(400, "head must be the full 40-character lowercase PR head commit SHA")
            h["head"] = head
        pr = body.get("pr")

        def fn(tid, t, w, at):
            # CC-234 c1: the handoff names its writer's own seat session (GYST-321); the record keeps seat and session.
            seat, who = self._seat_write(tid, t, actor, session, developer, "handoff")
            if w["gate"] == "plan":     # CC-179: nothing moves on until Jay approves the raised plan
                raise TaskError(409, f"{t['key']} waits for Jay's plan approval; a handoff comes after he confirms it")
            pinned = []
            if pr is None and head and linked:
                # CC-178: a handoff head that is not the linked PR's head used to be stored, and CC-164 then
                # returned a reworked ticket to review on a commit the PR does not have. Inside the transaction so
                # a refusal writes nothing. With `pr`, CC-194 limit b already compares the head with GitHub.
                if head not in {x.get("head") for x in linked}:
                    if len(linked) == 1:
                        what = f"{head[:7]} is not the head of {linked[0]['ref']} ({(linked[0].get('head') or 'unseen')[:7]})"
                    else:
                        what = f"{head[:7]} is not the head of any of the {len(linked)} open PRs linked to {t['key']}"
                    raise TaskError(409, f"{what}; nothing was written: if the head is right but the linked or pinned PR is the wrong one "
                                          f"(closed, or another ticket's), re-pin with handoff --pr naming the right PR; "
                                          f"otherwise push first, or hand off with the PR head")
            if pr is not None:
                # CC-194: a handoff that names its PR pins it in the same transaction, but only a PR that is provably
                # this ticket's. Any refusal refuses the whole handoff and _tx rolls everything back.
                canon, _num = self.handoff_pr_precheck(actor, body, t["project"])
                if not isinstance(pr_seen, dict):
                    raise TaskError(409, "handoff --pr needs the PR read from GitHub; none was given")
                if t["status"] not in PIN_STATUSES:
                    raise TaskError(409, f"{t['key']} is {t['status']}; its PR may already be linked: "
                                         f"hand off without --pr")
                # CC-217: a pin decides which PR moves, is reviewed and merged (CC-071). The lead's or Jay's pin is
                # theirs to change (link, or their own handoff --pr); a developer's handoff must not silently
                # replace it with another PR. Refused, not kept, so the handoff never records a PR that does not move.
                rec = self._pin_record(tid)
                if actor not in LEADS and rec and rec[1] in LEADS and rec[0].lower() != canon.lower():
                    raise TaskError(409, f"{t['key']} is pinned to {rec[0]} by the lead or Jay; hand off without "
                                         f"--pr, or the lead re-pins with link")
                self._check_pr_is_this_ticket(tid, t, canon, head, pr_seen)
                pinned = self._pin(tid, t, at, actor, canon)
            return {}, {"handoff": dict(h, at=at, by=actor, seat=seat, session=who)}, \
                pinned + [("pipeline.handoff", "handoff updated",
                           dict({"head": head} if head else {}, seat=seat, session=who))]
        return self._tx(key, actor, fn)

    def _check_pr_is_this_ticket(self, tid, t, canon, head, seen):
        """CC-194 limits b, c and d on the PR as GitHub reports it (the daemon's one `gh pr view`)."""
        if seen.get("state") != "OPEN" or seen.get("isCrossRepository") is not False:
            raise TaskError(409, f"{canon} is not an open PR from this repository's own branch")
        if seen.get("headRefOid") != head:      # b: the PR must be at the head this handoff is about
            raise TaskError(409, f"PR head is {str(seen.get('headRefOid'))[:12]}, handoff names {head[:12]}")
        branch, title = str(seen.get("headRefName") or ""), str(seen.get("title") or "")
        if t["key"] not in self.ts.pr_keys("", branch):     # c: the branch carries this ticket's key
            raise TaskError(409, f"branch {branch[:80]} does not carry {t['key']}")
        others = [k for k in self.ts.pr_keys(title, branch) if k != t["key"]]
        if not others:      # d: the poll would link a PR led by another key to that ticket
            row = self.db.execute("SELECT t.key FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id "
                                  "WHERE l.provider='github' AND l.kind='pr' AND lower(l.ref)=lower(?) "
                                  "AND t.archived=0 AND l.ticket_id<>? LIMIT 1", (canon, tid)).fetchone()
            others = [row[0]] if row else []
        if others:
            raise TaskError(409, f"{canon} belongs to {others[0]}; one PR belongs to one ticket")

    EXPLAIN = ("what", "why", "action", "impact", "technical")

    @staticmethod
    def triage_needed(status, blocked, handoff, open_questions):
        """CC-076 (c20, c8): a BLOCKED ticket with no open question must name its next step AND who owns it, in the
        block itself or in a later handoff. One check for the work-mode line, GET /api/tasks and `pipeline_cli tasks`, so
        they never disagree. Auto-blocks (send-backs, failed checks) name neither."""
        if status != "BLOCKED" or open_questions:
            return False
        b, h = blocked or {}, handoff or {}
        if b.get("action") and b.get("owner"):
            return False
        return not (h.get("next") and h.get("owner") and (h.get("at") or 0) > (b.get("at") or 0))

    def needs_triage(self, t, w):
        return self.triage_needed(t["status"], w.get("blocked"), w.get("handoff"), w.get("openQuestions", 0))

    def block(self, key, reason, actor, explain=None, owner=None):
        """Blocked, explained for a manager first (what happened, why it matters, recommended action,
        estimated impact) with the technical details kept underneath."""
        reason = _text(reason, 300, "reason", multiline=False)
        if not reason:
            raise TaskError(400, "say why it is blocked")
        if explain is not None and not isinstance(explain, dict):
            raise TaskError(400, "explain must be an object")
        more = {k: _text((explain or {}).get(k), 4000 if k == "technical" else 2000, k) for k in self.EXPLAIN}
        more = {k: v for k, v in more.items() if v}
        owner = clean_owner(owner)
        if owner:
            more["owner"] = owner       # next to `action`: who takes the recommended next step

        def fn(tid, t, w, at):
            stage = stage_of(t["status"])
            if not stage or stage == "DONE":
                raise TaskError(409, f"{t['key']} is {t['status']}; nothing to block")
            return {"status": "BLOCKED"}, {"gate": "failure", "gate_reason": reason,
                                           "blocked": _keep_plan_gate(w, dict(more, stage=stage, reason=reason, at=at,
                                                                              fromStatus=t["status"]))}, \
                [("pipeline.blocked", reason, {"stage": stage})]
        return self._tx(key, actor, fn)

    def role(self, key, role, actor, model=None, session=None, developer=False):
        if role not in ROLE_NAMES:
            raise TaskError(400, f"role must be one of {', '.join(ROLE_NAMES)}")
        # CC-167: the sign-off role is its own to write, and it may write no other seat's role (the self-review
        # checks read roles.implementer and roles.planner sessions).
        if (role == "security-engineer") != (actor == SECURITY_ENGINEER):
            raise TaskError(403, "only agent:security-engineer writes the security-engineer role, and only that role")
        # CC-234 c1: a seat is recorded by its own agent:<role> (or Jay with Developer Unlock), never by another seat:
        # agent:coordinator could write role implementer and so make a lead's session the developer's (GYST-321).
        if actor == "jay":
            self.agent_seat_actor("role", actor, developer)
        elif actor != f"agent:{role}":
            raise TaskError(403, f"a seat's role step is written as agent:{role}, by that seat")
        seen = _trim(session) if isinstance(session, str) else None      # compared trimmed, stored as given (CC-072)

        def fn(tid, t, w, at):
            if role != "coordinator" and seen:
                # No seat but the coordinator's takes the ticket key (it is the start seed, not a session) or a session
                # that ever held coordinator, now or in the role history: the lead's session cannot become the developer.
                if seen in (t["key"], t["key"].lower()):
                    raise TaskError(409, f"the ticket key is no seat session; pass your own --session for {role}")
                if seen in {s for r, s in self._seat_sessions(tid, w) if r == "coordinator"}:
                    raise TaskError(409, f"{seen} held the coordinator seat on {t['key']}; a lead's session never "
                                         f"becomes the {role}: start a fresh session for that seat")
            return {}, {"roles": self._role(w, role, model, session, at)}, \
                [("pipeline.role", f"{role} reported", {"role": role, "session": _meta(session, "session")})]
        return self._tx(key, actor, fn)

    @staticmethod
    def _finding(f):
        if not isinstance(f, dict):
            raise TaskError(400, "each finding is an object")
        scope = f.get("scope", "in")
        cat = f.get("category") or "general"
        if scope not in ("in", "out") or not isinstance(cat, str) or not CATEGORY_RE.match(cat):
            raise TaskError(400, "finding scope is in|out; category is a short lowercase word")
        summary = _text(f.get("summary"), 2000, "summary")
        if not summary:
            raise TaskError(400, "a finding needs a summary")
        return {"scope": scope, "category": cat, "summary": summary}

    def finding(self, key, f, actor, source="review"):
        if source not in ("review", "owner", "verifier"):
            raise TaskError(400, "source must be review, owner or verifier")
        if actor == SECURITY_ENGINEER and source != "review":
            raise TaskError(403, "the security engineer files findings with source review only")
        row = self._finding(f)

        def fn(tid, t, w, at):
            self.db.execute("INSERT INTO ticket_findings(ticket_id, at, source, scope, category, summary) "
                            "VALUES (?,?,?,?,?,?)", (tid, at, source, row["scope"], row["category"], row["summary"]))
            return {}, {}, [("pipeline.finding", f"{source} finding ({row['scope']} scope)", {"category": row["category"]})]
        return self._tx(key, actor, fn)

    # ---------- the control room (plans/COMMAND-CENTER-CONTROL-ROOM.md) ----------

    QUESTION_KINDS = ("text", "choice", "yesno")
    EVIDENCE_KINDS = ("screenshot", "image", "link", "file", "test", "pr", "ci", "deploy", "note")
    WRITERS = ("claude", "codex", "jay", "none")
    DEPLOY_ENVS = ("live", "preview", "dev")
    DEPLOY_PLAN_LINES = 40   # a deploy plan Jay confirms from Slack is shown whole there
    MAX_QUESTIONS = 10

    def _open(self, t, op):
        if t["status"] in CLOSED_STATUSES:
            raise TaskError(409, f"{t['key']} is {t['status']}; {op} needs an open ticket")

    def ask(self, key, questions, actor):
        """Claude needs answers: one batch of structured questions. Waiting never ends the task session."""
        if isinstance(questions, (str, dict)):
            questions = [questions]
        if not isinstance(questions, list) or not 1 <= len(questions) <= self.MAX_QUESTIONS:
            raise TaskError(400, f"questions must be a list of 1–{self.MAX_QUESTIONS}")
        rows = []
        for q in questions:
            q = {"text": q} if isinstance(q, str) else q
            if not isinstance(q, dict):
                raise TaskError(400, "each question is text or {text, kind, options}")
            text = _text(q.get("text"), 1000, "question")
            kind = q.get("kind") or ("choice" if q.get("options") else "text")
            if not text or kind not in self.QUESTION_KINDS:
                raise TaskError(400, "a question needs text; kind is text, choice or yesno")
            options = _list(q.get("options"), "options", 8, 200) if kind == "choice" else []
            if kind == "choice" and len(options) < 2:
                raise TaskError(400, "a choice question needs at least two options")
            rows.append((text, kind, options, self._recommendation(q, kind, options)))

        def fn(tid, t, w, at):
            self._open(t, "a question")
            batch = (self.db.execute("SELECT MAX(batch) FROM ticket_questions WHERE ticket_id=?", (tid,)).fetchone()[0]
                     or 0) + 1
            for i, (text, kind, options, _rec) in enumerate(rows):
                self.db.execute("INSERT INTO ticket_questions(ticket_id, batch, position, text, kind, options, asked_at, "
                                "asked_by) VALUES (?,?,?,?,?,?,?,?)", (tid, batch, i, text, kind, json.dumps(options), at, actor))
            n = len(rows)
            data = {"batch": batch, "count": n}
            # The recommendation lives in this append-only event (no schema change): position -> {index, why}.
            rec = {str(i): r for i, (*_, r) in enumerate(rows) if r}
            if rec:
                data["recommended"] = rec
            return {}, {}, [("pipeline.questions", f"Claude needs {n} answer{'s' if n > 1 else ''}", data)]
        return self._tx(key, actor, fn)

    @staticmethod
    def _recommendation(q, kind, options):
        """{index, why} for a choice question that recommends one of its options, else None. The rule for agents is
        2 or 3 options, one recommended, with why; ccd enforces only that a recommendation is well formed."""
        idx, why = q.get("recommended"), q.get("why")
        if idx is None:
            if why not in (None, ""):
                raise TaskError(400, "why explains a recommended option; set recommended too")
            return None
        if kind != "choice":
            raise TaskError(400, "only a choice question recommends an option")
        if isinstance(idx, bool) or not isinstance(idx, int):
            raise TaskError(400, "recommended is the index of an option (0 is the first)")
        if len(options) != len(q.get("options") or []):
            raise TaskError(400, "options cannot be empty when one is recommended")
        if not 0 <= idx < len(options):
            raise TaskError(400, f"recommended must be 0–{len(options) - 1}")
        why = _text(why, 300, "why", multiline=False)
        if not why:
            raise TaskError(400, "say why that option is recommended (why, at most 300 characters)")
        return {"index": idx, "why": why}

    def ui_review(self, key, value, actor, session=None):
        """CC-163: the lead turns the needs:ui-review label on or off for a ticket (GYST-269 needs it before its screen
        work). Only the lead (on) or Jay (on and off); any other seat is refused with the reason. The flag change is audited by the
        task store; the extra event keeps the seat and session, which that row does not hold."""
        self._lead(actor, "setting needs:ui-review")
        if value not in ("on", "off"):
            raise TaskError(400, "value is on or off")
        # Review of CC-163: turning it off drops a gate, and flags on a ticket in the pipeline are Jay's
        # (daemon.update locks them), so the lead may only add the label.
        if value == "off" and actor != "jay":
            raise TaskError(403, "only Jay turns needs:ui-review off; the lead can only turn it on")
        sess = _text(session, 100, "session", multiline=False) or "unknown"

        def fn(tid, t, w, at):
            self._open(t, "needs:ui-review")
            return {"needs_ui_review": value == "on"}, {}, [
                ("pipeline.ui_review_set", f"needs:ui-review {value}",
                 {"value": value, "seat": actor, "session": sess})]
        return self._tx(key, actor, fn)

    def stale(self, key, reason, actor):
        """The task check: Claude thinks this task is no longer needed. Jay gets one question — Cancel it or
        Keep it — and only his answer changes anything (daemon.task_answers cancels on "Cancel it")."""
        reason = _text(reason, 300, "reason", multiline=False)
        if not reason:
            raise TaskError(400, "reason required: why this task is stale (what replaced it, or that it is done)")

        def fn(tid, t, w, at):
            self._open(t, "a stale proposal")
            if self.db.execute("SELECT 1 FROM ticket_questions WHERE ticket_id=? AND purpose='stale' "
                               "AND answered_at IS NULL", (tid,)).fetchone():
                raise TaskError(409, f"{t['key']} already has an open stale proposal for Jay")
            batch = (self.db.execute("SELECT MAX(batch) FROM ticket_questions WHERE ticket_id=?", (tid,)).fetchone()[0]
                     or 0) + 1
            self.db.execute("INSERT INTO ticket_questions(ticket_id, batch, position, text, kind, options, asked_at, "
                            "asked_by, purpose) VALUES (?,?,0,?,'choice',?,?,?,'stale')",
                            (tid, batch, f"Task check: Claude thinks this task is no longer needed — {reason}",
                             json.dumps(list(STALE_OPTIONS)), at, actor))
            return {}, {}, [("pipeline.stale", f"proposed as stale: {reason}", {"batch": batch})]
        return self._tx(key, actor, fn)

    def answer(self, key, answers, actor, via=None):
        """Jay's answers. Only Jay; each question once. Returns (ticket, changes, events). `via` ("slack") is kept
        with the answer (answered_by "jay:slack") and on the event."""
        if actor != "jay":
            raise TaskError(403, "only Jay answers questions")
        if not isinstance(answers, list) or len(answers) > 50:
            raise TaskError(400, "answers must be a list of {id, answer}")
        clean = []
        for a in answers:
            if not isinstance(a, dict) or not isinstance(a.get("id"), int):
                raise TaskError(400, "each answer is {id, answer}")
            text = _text(a.get("answer"), 4000, "answer")
            if not text:
                raise TaskError(400, "an answer cannot be empty")
            clean.append((a["id"], text))

        def fn(tid, t, w, at):
            self._open(t, "an answer")
            for qid, text in clean:
                row = self.db.execute("SELECT kind, options, answered_at FROM ticket_questions WHERE id=? AND ticket_id=?",
                                      (qid, tid)).fetchone()
                if not row:
                    raise TaskError(404, f"no question {qid} on {t['key']}")
                if row[2] is not None:
                    raise TaskError(409, f"question {qid} is already answered")
                if row[0] == "yesno" and text.lower() not in ("yes", "no") and not text.lower().startswith("other:"):
                    raise TaskError(400, f"question {qid} is yes / no (or Other: …)")
                self.db.execute("UPDATE ticket_questions SET answer=?, answered_at=?, answered_by=? WHERE id=?",
                                (text, at, f"{actor}:{via}" if via else actor, qid))
            left = self.db.execute("SELECT COUNT(*) FROM ticket_questions WHERE ticket_id=? AND answered_at IS NULL",
                                   (tid,)).fetchone()[0]
            ev = [("pipeline.answered", f"Jay answered {len(clean)} question{'s' if len(clean) != 1 else ''}"
                   + ("" if left else " — all answered"), dict({"count": len(clean), "left": left}, **({"via": via} if via else {})))] if clean else []
            return {}, {}, ev
        return self._tx(key, actor, fn)

    def replan(self, key, reason, actor):
        """Back to Planning: invalid assumptions, architecture, security or a major scope change.
        The approval, any merge authorisation and the accepted plan go; Jay accepts before the merge."""
        reason = _text(reason, 300, "reason", multiline=False)
        if not reason:
            raise TaskError(400, "say why it goes back to planning")

        def fn(tid, t, w, at):
            self._open(t, "a re-plan")
            confirmed = sorted(set(_no_merge(w["confirmed"])) - {"plan", "ui", "deploy"} | {"owner:accept"})
            work = {"plan_state": "proposed", "review_verdict": None, "confirmed": confirmed, "blocked": None,
                    "gate": None, "gate_reason": None, "verification": None, "deploy": None}
            status = {"status": "RESEARCHING"} if t["status"] != "RESEARCHING" else {}
            f = self._flow(tid)
            if f["size"] in flow_mod.SIZES:
                # A ticket that needs re-planning was not small: it goes through investigation and review now.
                self._flow_set(tid, at, review_due=None, plan_review=None, user_check=None,
                               size="standard" if f["size"] == "small" else f["size"])
            return status, work, [("pipeline.replan", f"back to planning: {reason}", {"from": t["status"]})]
        return self._tx(key, actor, fn)

    def rework(self, key, reason, actor, open_prs=()):
        """Back to Implementation: an ordinary defect found in review, UI testing or verification.

        `open_prs` ({ref, head} of the ticket's open PRs, from ccd's last GitHub poll) goes into the rework
        event: those PRs are what the rework was about, so only a different head or PR returns the ticket to review."""
        prs = [{"ref": str(p.get("ref")), "head": str(p.get("head") or "")} for p in open_prs or ()
               if isinstance(p, dict) and p.get("ref")]
        reason = _text(reason, 300, "reason", multiline=False)
        if not reason:
            raise TaskError(400, "say what needs fixing")

        def fn(tid, t, w, at):
            self._need(t, ("IN_REVIEW", "READY_TO_MERGE", "VERIFYING", "BLOCKED"), "rework")
            if w["planState"] != "accepted" and self._flow(tid)["size"] != "small":
                raise TaskError(409, f"{t['key']} has no accepted plan; re-plan instead")
            # The change is being rewritten: an approval, a verification, a UI acceptance or a live-deploy
            # approval was for the old one, and an open UI / deploy / merge / failure gate no longer applies.
            work = {"review_verdict": None, "confirmed": [g for g in _no_merge(w["confirmed"]) if g not in ("ui", "deploy")],
                    "blocked": None, "verification": None, "deploy": None}
            if w["gate"] in ("merge", "failure", "ui", "deploy"):
                work.update(gate=None, gate_reason=None)
            if (w["blocked"] or {}).get("planGate"):
                # CC-179: rework clears the block, and with it the record of Jay's plan gate that the block
                # replaced; his approval is still owed, so the gate returns (as confirm(failure) does).
                work.update(gate="plan", gate_reason=w["blocked"]["planGate"])
            if self._flow(tid)["userCheck"]:
                self._flow_set(tid, at, user_check=None)
            return {"status": "IN_PROGRESS"}, work, [("pipeline.rework", f"back to implementation: {reason}",
                                                      {"from": t["status"], "prs": prs})]
        return self._tx(key, actor, fn)

    def evidence(self, key, kind, ref, note, actor, stage=None, session=None, head=None, result=None, developer=False):
        if kind not in self.EVIDENCE_KINDS:
            raise TaskError(400, f"kind must be one of {', '.join(self.EVIDENCE_KINDS)}")
        ref = _text(ref, 500, "ref", multiline=False)
        note = _text(note, 2000, "note") or None
        if not ref:
            raise TaskError(400, "evidence needs a ref (a link, a file name, a test name …)")
        if stage is not None and stage not in STAGES:
            raise TaskError(400, f"stage must be one of {', '.join(STAGES)}")
        signoff = actor == SECURITY_ENGINEER
        if signoff:
            if kind != "note":
                raise TaskError(400, "a security sign-off is evidence of kind note")
            # Sign-offs are kept for good (events are append-only): refuse text the secret filter would hide.
            for field, val in (("session", session), ("note", note)):
                if field == "note" and val:
                    val = _APPROVED_PROSE_RE.sub("reviewed", str(val))
                # CC-237: the note uses the board check (prose about tokens passes); the session keeps the strict filter.
                if val and (board_hides(str(val)) if field == "note" else redact(str(val))[1]):
                    raise TaskError(400, f"the {field} has text the secret filter would hide: reword it")
            # CC-193: a sign-off counts only for the head it names, and its pass or fail is the explicit result: the
            # seat template's note "pass|fail: ..." would read as a pass to any regex on the note.
            if head is not None and not (isinstance(head, str) and SHA_RE.fullmatch(head)):
                raise TaskError(400, "head must be the PR head commit SHA")
            if (head is not None or result is not None) and result not in ("pass", "fail"):
                raise TaskError(400, "a security sign-off with a head needs --result pass or --result fail")
            # CC-202: a --result with no --head was stored as a plain note that counts for nothing (the CC-193
            # security review, LOW 2); refuse it so the seat learns at once that its pass or fail was not recorded.
            if result is not None and head is None:
                raise TaskError(400, "a security sign-off with --result needs --head: a result counts only for the "
                                     "PR head it names")

        def fn(tid, t, w, at):
            st = stage or stage_of(t["status"]) or (w.get("blocked") or {}).get("stage")
            data = {"kind": kind, "stage": st}
            sess = None
            if signoff:
                roles = w["roles"]
                sess = _meta(_trim(session) or (roles.get("security-engineer") or {}).get("session"), "session")
                if not sess:
                    raise TaskError(400, "a security sign-off needs its own session: record the role step with --session")
                # A sign-off by a session that holds any other seat on the ticket is no independent sign-off. CC-201:
                # this was only the planner and implementer, so the lead's or a reviewer's session could sign off.
                # The role is self-declared, so this narrows the gate and does not authenticate it.
                barred = {t["key"], t["key"].lower()} | {
                    _trim((r or {}).get("session")) for name, r in roles.items() if name != "security-engineer"}
                barred -= {None, ""}
                if _trim(sess) in barred:
                    raise TaskError(409, "the security engineer cannot sign off under the session of another seat on "
                                         "the ticket (lead, planner, developer, reviewer) or the ticket's own; "
                                         "a fresh session must")
            cur = self.db.execute("INSERT INTO ticket_evidence(ticket_id, at, actor, stage, kind, ref, note) VALUES (?,?,?,?,?,?,?)",
                                  (tid, at, actor, st, kind, ref, note))
            # CC-234: every evidence event names its row (CC-235 labels read it); a row written as Jay says it had unlock.
            data["evidence"] = cur.lastrowid
            if actor == "jay":
                data["unlock"] = bool(developer)
            if signoff:
                data.update(seat="security-engineer", session=sess)
                if head is not None:
                    data.update(head=head, result=result)
            return {}, {}, [("pipeline.evidence", f"{kind} evidence: {ref}"[:200], data)]
        return self._tx(key, actor, fn)

    CHECKPOINT_TEXT = ("reason", "branch", "worktree", "dirty", "tests", "decisions", "blocker", "remaining")

    def _checkpoint(self, raw):
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise TaskError(400, "checkpoint must be an object")
        cp = {k: _text(raw.get(k), 2000, k) for k in self.CHECKPOINT_TEXT}
        commit = raw.get("commit")
        # CC-224: fullmatch, because "$" also matched before a final newline.
        if commit not in (None, "") and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{7,40}", commit)):
            raise TaskError(400, "checkpoint commit must be a SHA")
        cp["commit"] = commit or ""
        cp["changed"] = _list(raw.get("changed"), "changed", 200, 300)
        if not (cp["remaining"] or cp["reason"]):
            raise TaskError(400, "a checkpoint says why it was taken and what remains")
        return cp

    def writer(self, key, owner, actor, checkpoint=None):
        """Only ONE writer owns a worktree. Handing it over from another writer needs a checkpoint, so the
        next one (Claude after a Codex limit) resumes from the current state instead of starting again."""
        if owner not in self.WRITERS:
            raise TaskError(400, f"writer must be one of {', '.join(self.WRITERS)}")
        cp = self._checkpoint(checkpoint)

        def fn(tid, t, w, at):
            self._open(t, "a writer change")
            cur = w.get("writer")
            if cur and cur != owner and owner != "none" and cp is None:
                raise TaskError(409, f"{cur} owns the worktree; hand it over with a checkpoint")
            work = {"writer": None if owner == "none" else owner}
            text = f"{owner} owns the worktree" if owner != "none" else "worktree released"
            if cp is not None:
                work["checkpoint"] = dict(cp, at=at, by=actor, frm=cur, to=owner)
                text += f" (checkpoint from {cur or 'no writer'})"
            return {}, work, [("pipeline.writer", text, {"from": cur, "to": owner, "checkpoint": cp is not None})]
        return self._tx(key, actor, fn)

    def deploy_request(self, key, env, what, verification, actor):
        """Ask before deploying. A LIVE deployment opens the deploy gate: Jay is told and approves first."""
        if env not in self.DEPLOY_ENVS:
            raise TaskError(400, f"env must be one of {', '.join(self.DEPLOY_ENVS)}")
        what = _text(what, 2000, "what")
        verification = _text(verification, 2000, "verification")
        if not what:
            raise TaskError(400, "say what will go live")

        def fn(tid, t, w, at):
            self._need(t, ("VERIFYING",), "a deployment (after the merge)")
            if w["gate"] not in (None, "deploy"):
                raise TaskError(409, f"{t['key']} has an open {w['gate']} gate")
            cur = w.get("deploy") or {}
            if cur.get("env") == "live" and cur.get("requestedAt") and not cur.get("result") and env != "live":
                raise TaskError(409, "a live deployment is waiting for Jay; it cannot be replaced by a "
                                     f"{env} request")
            if (t["project"] == "commandcenter" and cur.get("env") == "live" and cur.get("result") == "fail"
                    and cur.get("auto") and env != "live"):
                # CC-128 review (P1): an automatic live failure is replaced only by a live record; a preview or dev
                # pass must not let the ticket close without a successful live redeploy. Scoped to what CC-128 writes:
                # other projects (P2) and a failure recorded by hand keep their old rules.
                raise TaskError(409, "the live deployment failed; only a new live request can replace it")
            d = {"env": env, "what": what, "verification": verification, "requestedAt": at, "requestedBy": actor,
                 "approvedAt": None, "result": None}
            held = self._held(t, w, at) if env == "live" else None
            if held:
                d["heldUntil"] = held
            if env != "live":   # preview / dev follow the configured automation
                d.update(approvedAt=at, approvedBy="policy")
                return {}, {"deploy": d}, [("pipeline.deploy_requested", f"{env} deployment requested", {"env": env})]
            work = {"deploy": d, "gate": "deploy", "gate_reason": "Ready for live deployment",
                    "confirmed": [g for g in w["confirmed"] if g != "deploy"]}
            return {}, work, [("pipeline.deploy_requested", "live deployment waiting for Jay"
                               + (" and the release window" if held else ""), {"env": env, "heldUntil": held}),
                              ("pipeline.gate_opened", "deploy gate", {"gate": "deploy"})]
        return self._tx(key, actor, fn)

    def reply(self, key, text, actor):
        """The task session answers a question Jay asked back from Slack about its open questions (notify.ask_back).
        Recorded on the ticket; ccd posts it in his Slack thread (Daemon.task_work_op_async). Changes nothing else."""
        text = _text(text, 2000, "text")
        if not text:
            raise TaskError(400, "say what to tell Jay (--text)")

        def fn(tid, t, w, at):
            self._open(t, "a reply")
            return {}, {}, [("pipeline.replied", f"answered Jay: {text[:200]}", {"count": len(text)})]
        return self._tx(key, actor, fn)

    def deploy_plan(self, key, summary, actor):
        """A live deploy Jay approved from Slack was PREPARED: the agent records its plan (steps, migrations, checks,
        rollback) and ccd sends it to Jay's Slack DM. Nothing deploys until he confirms it there (deploy_go)."""
        summary = _text(summary, 2000, "summary")
        if not summary:
            raise TaskError(400, "say what the deploy will do (--summary)")
        # Jay's "deploy" approves the whole plan, so the DM must show all of it (notify.send_deploy_plan): no more lines
        # than it shows, nothing Slack's secret filter would hide, no character Slack would not draw.
        if len(summary.splitlines()) > self.DEPLOY_PLAN_LINES:
            raise TaskError(400, f"keep the deploy plan to {self.DEPLOY_PLAN_LINES} lines: Jay reads all of it in Slack")
        if redact(summary)[1]:
            raise TaskError(400, "the deploy plan has text Slack's secret filter would hide (a key, token, password or "
                                 "connection string, or a word like token or secret followed by a value): reword it so "
                                 "Jay can read all of it")
        ch = unshown(summary) or next((c for c in summary if c != " " and unicodedata.category(c) == "Zs"), None)
        if ch:
            raise TaskError(400, f"the deploy plan has a character Slack would not show plainly (U+{ord(ch):04X}): use "
                                 "plain text, so Jay can read all of it")
        if "```" in summary or re.search(r" {20,}", summary):
            # The DM shows the plan in a code block (notify.send_deploy_plan); ``` would end it, and a long run of
            # spaces pushes the rest of a line out of sight.
            raise TaskError(400, "the deploy plan cannot contain ``` or 20 spaces in a row")

        def fn(tid, t, w, at):
            self._need(t, ("VERIFYING",), "a deploy plan")
            d = w.get("deploy") or {}
            if d.get("env") != "live" or not d.get("approvedAt") or d.get("result"):
                raise TaskError(409, f"{t['key']} has no approved live deployment waiting")
            if not str(d.get("approvedBy") or "").endswith(":slack"):
                raise TaskError(409, f"{t['key']}'s deploy was approved in CommandCenter: Jay confirms it in the pane, "
                                     "not from Slack")
            if d.get("goAt"):
                raise TaskError(409, f"Jay already confirmed {t['key']}'s deploy; deploy it as planned")
            d = dict(d, plan={"summary": summary, "at": at, "by": actor})
            return {}, {"deploy": d}, [("pipeline.deploy_prepared", "deploy plan ready for Jay", {})]
        return self._tx(key, actor, fn)

    def deploy_go(self, key, actor, via, plan_digest_seen):
        """Jay confirms a prepared live deploy from Slack: the plan he saw (its digest), approved and not yet done.
        `deployed --result pass` is refused for a Slack-approved deploy until this is recorded."""
        if actor != "jay":
            raise TaskError(403, "only Jay confirms a deploy")

        def fn(tid, t, w, at):
            d = w.get("deploy") or {}
            if d.get("env") != "live" or not d.get("approvedAt") or d.get("result"):
                raise TaskError(409, f"{t['key']} has no approved live deployment waiting")
            if d.get("goAt"):
                raise TaskError(409, f"{t['key']}'s deploy was already confirmed")
            if not d.get("plan") or plan_digest(d["plan"]) != plan_digest_seen:
                raise TaskError(409, f"{t['key']}'s deploy plan changed since Jay saw it; nothing was confirmed")
            if not d.get("urgent"):
                # The same release window `deployed` holds a pass to: a go before it opens is refused, not queued.
                held = self._held(t, w, at)
                if held:
                    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(held))
                    raise TaskError(409, f"{t['project']} is live: this deploy waits for the release window ({when}); "
                                         "nothing was confirmed")
            d = dict(d, goAt=at, goBy=f"{actor}:{via}")
            return {}, {"deploy": d}, [("pipeline.deploy_confirmed", "Jay confirmed the deploy", {"via": via})]
        return self._tx(key, actor, fn)

    def deployed(self, key, env, result, evidence, actor):
        """The deployment happened. A live one only after Jay approved it; then verify live, then close."""
        if result not in ("pass", "fail"):
            raise TaskError(400, "result must be pass or fail")
        evidence = _text(evidence, 2000, "evidence")
        if not evidence:
            raise TaskError(400, "say how the deployment was verified")

        def fn(tid, t, w, at):
            self._need(t, ("VERIFYING",), "a deployment record")
            d = w.get("deploy") or {}
            if not d.get("requestedAt") or d.get("env") != env:
                raise TaskError(409, f"no {env} deployment was requested for {t['key']}")
            if not d.get("approvedAt"):
                raise TaskError(409, "Jay has not approved this live deployment")
            if result == "pass" and str(d.get("approvedBy") or "").endswith(":slack") and not d.get("goAt"):
                # Approved from Slack: that approval only asked for a plan; Jay's "deploy" reply is the go.
                raise TaskError(409, "Jay approved this from Slack and has not confirmed the deploy yet: record the "
                                     "plan with deploy-plan and wait for his reply")
            if env == "live" and not d.get("urgent") and result == "pass":
                # A failure is always recorded (it happened); a pass before the window is refused.
                held = self._held(t, w, at)
                if held:
                    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(held))
                    raise TaskError(409, f"{t['project']} is live: this deploy waits for the release window ({when})")
            # CC-128 review: a manual record never keeps the automatic one's policy provenance.
            d = dict({k: v for k, v in d.items() if k != "auto"}, result=result, evidence=evidence, deployedAt=at,
                     deployedBy=actor)
            self.db.execute("INSERT INTO ticket_evidence(ticket_id, at, actor, stage, kind, ref, note) VALUES (?,?,?,?,?,?,?)",
                            (tid, at, actor, "VERIFY", "deploy", f"{env} deployment {result}", evidence))
            work = {"deploy": d}
            if result == "fail":
                # A failed deployment needs a fresh request and, for live, Jay's fresh approval for the next try.
                work["deploy"] = dict(d, approvedAt=None)
                reason = f"{env} deployment failed: {evidence}"[:300]
                work.update(gate="failure", gate_reason=reason, blocked=_keep_plan_gate(w, {"stage": "VERIFY", "reason": reason, "at": at}))
                return {"status": "BLOCKED"}, work, [("pipeline.blocked", reason, {"stage": "VERIFY"})]
            events = [("pipeline.deployed", f"{env} deployment done and verified", {"env": env})]
            if (w["verification"] or {}).get("result") == "pass":
                status, more, ev = self._after_verify(t, dict(w, deploy=d))
                work.update(more)
                return status, work, events + ev
            return {}, work, events
        return self._tx(key, actor, fn)

    def release(self, key, summary, actor="system:automation"):
        """The ticket closed: record what was released (sessions, writer). The worktree is not deleted here;
        ccd's git poll removes it later when it is clean and fully pushed (ccd/worktree_cleanup.py)."""
        def fn(tid, t, w, at):
            if w.get("released"):
                return {}, {}, []
            return {}, {"writer": None, "released": dict(summary, at=at)}, [
                ("pipeline.released", "task sessions released", {k: summary.get(k) for k in ("ptys", "claude")})]
        return self._tx(key, actor, fn)

    # ---------- the delivery flow (ccd/flow.py; the shared flow contract, sections 2-4) ----------

    @staticmethod
    def _lead(actor, op):
        if actor not in LEADS:
            raise TaskError(403, f"{op} is the lead's (agent:coordinator) or Jay's")

    def intake(self, key, size, criteria, actor, requirements=None, parent=None, priority=None, due=None):
        """Intake: the lead sizes the ticket, gives it a priority and writes its acceptance criteria, then sends it
        on (small to build, standard and risky to investigation). Refused without a description, a size, a priority
        (given now or already on the ticket) and one criterion. The due date is the one given, else the one already
        on the ticket (even a past one: the ticket is overdue, and saying so is the point), else DUE_DAYS[size] from
        today."""
        self._lead(actor, "intake")
        if size not in flow_mod.SIZES:
            raise TaskError(400, f"size must be one of {', '.join(flow_mod.SIZES)}")
        if priority is not None:
            clean_priority(priority)
        crit = clean_criteria(criteria)
        reqs = _list(requirements, "requirements", flow_mod.MAX_REQUIREMENTS, 500)
        if not crit:
            raise TaskError(400, "intake needs at least one acceptance criterion")
        if parent is not None and not isinstance(parent, str):
            raise TaskError(400, "parent is a ticket key")

        def fn(tid, t, w, at):
            self._need(t, ("INBOX", "PROPOSED"), "intake")
            if not (t.get("description") or "").strip():
                raise TaskError(409, f"{t['key']} has no description; write what is asked and why first")
            pol = policy(t)
            eff = "risky" if pol["plan"] == "owner" else size
            if eff == "small" and pol["tiers"]:
                # A small ticket skips technical review, so no tier is ever recorded and it would reach Build before
                # Jay's plan gate. Refuse small for the Tier 2 triggers visible at intake (CC-082, Codex round 1).
                trig = _small_tier2_trigger(t)
                if trig:
                    raise TaskError(409, f"{t['key']} cannot be small: {trig} is Tier 2 and needs technical review "
                                         "and Jay's plan gate; size it standard or risky")
            prio = priority or (t["priority"] if t["priority"] in PRIORITY_SET else None)
            if prio is None:
                raise TaskError(400, f"intake needs a priority: {', '.join(PRIORITY_SET)}")
            due_at = clean_due(due, at) if due is not None else (t["dueAt"] or due_by_size(eff, at))
            to = "build" if eff == "small" else "investigate"
            fields = {"status": "READY_TO_IMPLEMENT" if eff == "small" else "RESEARCHING", "priority": prio,
                      "dueAt": due_at}
            if parent:
                fields["parent"] = parent
            # CC-100: criteria can be edited before intake. Number from what is already there and from every id an
            # earlier edit retired, and record the ids this intake drops, so no id ever means two criteria.
            old = self._flow(tid)["criteria"]
            crit = clean_criteria(criteria, old, floor=self._highest_removed(tid))
            dropped = [c["id"] for c in old if c["id"] not in {n["id"] for n in crit}]
            self._flow_set(tid, at, size=eff, criteria=crit, requirements=reqs, review_due=None)
            said = f"intake: {eff}" + (" (the policy makes it risky)" if eff != size else "")
            return fields, {}, [("pipeline.intake", said, {"size": eff, "asked": size, "to": to,
                                                           "criteria": len(crit), "priority": prio,
                                                           "due": due_at, **({"removed": dropped} if dropped else {})})]
        return self._tx(key, actor, fn, defer_work_init=True)

    def _highest_removed(self, tid):
        """The highest criterion number any earlier edit removed (its event data names the removed ids): the floor for
        new ids, so an id is never reused (CC-100). No schema change: the events already carry it."""
        top = 0
        for (data,) in self.db.execute("SELECT data FROM ticket_events WHERE ticket_id=? AND kind IN ('pipeline.criteria', 'pipeline.intake') "
                                       "AND data LIKE '%\"removed\"%'", (tid,)):
            try:
                for cid in json.loads(data or "{}").get("removed") or []:
                    if isinstance(cid, str) and CRITERION_HISTORY_ID_RE.fullmatch(cid):
                        top = max(top, int(cid[1:]))
            except (ValueError, TypeError, AttributeError):
                continue
        return top

    @staticmethod
    def _clean_base(base):
        """CC-100: the optional values a draft started from. Anything malformed is refused before a transaction opens,
        so a bad base can never write a thing."""
        if base is None:
            return None
        if not isinstance(base, dict) or not base or set(base) - {"criteria", "requirements", "size", "due"}:
            raise TaskError(400, "base is {criteria?, requirements?, size?, due?}")
        out = {}
        if "criteria" in base:
            raw = base["criteria"]
            if (not isinstance(raw, list) or len(raw) > flow_mod.MAX_CRITERIA
                    or not all(isinstance(c, dict) and set(c) == {"id", "text"} and isinstance(c["text"], str)
                               and isinstance(c["id"], str) and CRITERION_HISTORY_ID_RE.fullmatch(c["id"]) for c in raw)):
                raise TaskError(400, "base.criteria is a list of {id, text}")
            out["criteria"] = [(c["id"], c["text"]) for c in raw]
        if "requirements" in base:
            raw = base["requirements"]
            if (not isinstance(raw, list) or len(raw) > flow_mod.MAX_REQUIREMENTS
                    or not all(isinstance(r, str) for r in raw)):
                raise TaskError(400, "base.requirements is a list of text")
            out["requirements"] = list(raw)
        if "size" in base:
            if base["size"] not in (None, "", *flow_mod.SIZES):
                raise TaskError(400, f"base.size is empty or one of {', '.join(flow_mod.SIZES)}")
            out["size"] = base["size"] or ""
        if "due" in base:
            d = base["due"]
            if d not in (None, ""):
                if not isinstance(d, str) or not DATE_RE.match(d):
                    raise TaskError(400, "base.due is a date, YYYY-MM-DD, or empty")
                try:
                    datetime.date.fromisoformat(d)
                except ValueError:
                    raise TaskError(400, "base.due is a date, YYYY-MM-DD, or empty")
            out["due"] = d or ""
        return out

    def define(self, key, actor, criteria=None, requirements=None, size=None, developer=False, priority=None,
               due=None, base=None):
        """Edit the acceptance criteria, requirements or size. The lead while the ticket is in intake or
        investigation (CC-190: and the criteria alone of a small ticket still untouched at Ready to Implement); Jay at
        any time while it is open. An edited criterion is open again. A size goes up freely;
        only Jay lowers a risky ticket, and a ticket the policy makes risky stays risky. Priority and due date change
        no scope: the lead sets them at any stage while the ticket is open (so older tickets get them too).

        CC-100: `base` is what the caller's draft started from. Inside this same transaction (the write lock is held
        from _tx's begin), every field the save changes and the base names is compared with the stored value (a changed field the base
        leaves out is written uncompared), and one that moved since the draft refuses the whole save with nothing
        written. Without a base nothing is compared (pipeline_cli, the
        lead, older clients). Only fields the save changes are compared: saving criteria while someone moves the
        due date is fine, because the save does not touch the due date."""
        self._lead(actor, "editing the criteria")
        base = self._clean_base(base)
        if size is not None and size not in flow_mod.SIZES:
            raise TaskError(400, f"size must be one of {', '.join(flow_mod.SIZES)}")
        if priority is not None:
            clean_priority(priority)
        if criteria is None and requirements is None and size is None and priority is None and due is None:
            raise TaskError(400, "say what changes: criteria, requirements, size, priority or due")
        scope = criteria is not None or requirements is not None or size is not None

        def fn(tid, t, w, at):
            self._open(t, "editing the criteria")
            f = self._flow(tid)
            pol = policy(t)
            early = t["status"] in ("INBOX", "PROPOSED") or (t["status"] == "RESEARCHING" and not f["reviewDue"]
                                                              and w["gate"] != "plan")
            # CC-179: the lead may raise (never lower) the size alone until Ready to Merge. A size raise is the lead's
            # safety brake: a ticket found risky after its technical review must not wait for Jay to notice it.
            size_only = size is not None and criteria is None and requirements is None
            # CC-190: intake sends a small ticket straight to READY_TO_IMPLEMENT, so "early" never held for it. Its
            # criteria stay the lead's until anything is planned, reviewed or started; "early" itself is left alone
            # because it also drives the size and empty-criteria rules. Jay's 403 below is unchanged on purpose.
            fresh_small = (t["status"] == "READY_TO_IMPLEMENT" and f["size"] == "small"
                           and flow_mod.effective_size(f["size"], pol) == "small" and not w["plan"]
                           and not f["planReview"] and not f["reviewDue"] and not w["gate"] and not w["worktree"]
                           and not t.get("branch")
                           # The tech reviewer's narrowing: a pin or PR link, a recorded user check, or a review head
                           # or verdict means the work is already being judged against these criteria, so only Jay
                           # (with Developer Unlock) may move them. Without this a lead could pin a small ticket to a PR
                           # at Ready to Implement and still rewrite its criteria.
                           and not self._pin_of(tid) and not f["userCheck"]
                           and not w["review"]["verdict"] and not w["review"]["head"]
                           and not self.db.execute("SELECT 1 FROM ticket_links WHERE ticket_id=? AND kind='pr'",
                                                   (tid,)).fetchone())
            lead_criteria = (fresh_small and actor != "jay" and criteria is not None and requirements is None
                             and size is None)
            if (scope and actor != "jay" and not early and not lead_criteria
                    and not (size_only and t["status"] in RAISE_STATUSES)):
                raise TaskError(409, f"{t['key']} is past investigation; only Jay edits its criteria now")
            if scope and actor == "jay" and not early and not developer:
                raise TaskError(403, "Developer Unlock required: changing a ticket past investigation is Jay's")
            if base is not None:
                stored = {"criteria": [(c["id"], c["text"]) for c in f["criteria"]],
                          "requirements": list(f["requirements"]), "size": f["size"] or "",
                          "due": (datetime.datetime.fromtimestamp(t["dueAt"], DUE_TZ).date().isoformat()
                                  if t["dueAt"] else "")}
                for name, changing in (("criteria", criteria is not None), ("requirements", requirements is not None),
                                       ("size", size is not None), ("due", due is not None)):
                    if changing and name in base and base[name] != stored[name]:
                        raise TaskError(409, f"{t['key']}: the {name} changed since your draft; nothing was saved")
            cols, said, fields, ids_changed, gate_work = {}, [], {}, {}, {}
            if priority is not None:
                fields["priority"] = priority
                said.append(f"priority {priority.lower()}")
            if due is not None:
                fields["dueAt"] = clean_due(due, at)
                said.append(f"due {due}")
            if criteria is not None:
                crit = clean_criteria(criteria, f["criteria"], floor=self._highest_removed(tid))
                old_by = {c["id"]: c for c in f["criteria"]}
                new_by = {c["id"]: c for c in crit}
                ids_changed = {"added": [i for i in new_by if i not in old_by],
                               "edited": [i for i in new_by if i in old_by and new_by[i]["text"] != old_by[i]["text"]],
                               "removed": [i for i in old_by if i not in new_by]}
                if not crit and t["status"] not in ("INBOX", "PROPOSED") and f["size"]:
                    raise TaskError(400, "a sized ticket keeps at least one acceptance criterion")
                cols["criteria"] = crit
                # CC-100: say which criteria changed, by id (never text: ticket_events is append-only, CC-066).
                moved = [f"{i} {k}" for k in ("edited", "added", "removed") for i in ids_changed[k]]
                said.append(", ".join(moved) if moved else f"{len(crit)} criteria")
            if requirements is not None:
                cols["requirements"] = _list(requirements, "requirements", flow_mod.MAX_REQUIREMENTS, 500)
                said.append(f"{len(cols['requirements'])} requirements")
            if size is not None:
                new = "risky" if pol["plan"] == "owner" else size
                old = f["size"]
                order = {s: i for i, s in enumerate(flow_mod.SIZES)}
                if old == "risky" and new != "risky" and not (actor == "jay" and developer):
                    raise TaskError(403, "only Jay lowers a risky ticket (with Developer Unlock)")
                if old in flow_mod.SIZES and order[new] < order[old] and not early and actor != "jay":
                    raise TaskError(403, "only Jay lowers a size after investigation")
                if old in flow_mod.SIZES and order[new] > order[old] and not early:
                    if t["status"] == "BLOCKED":       # one gate slot: a plan gate must not replace the block
                        raise TaskError(409, f"{t['key']} is blocked; clear the block first, then raise the size")
                    if old == "small":      # a small route has no technical review to keep: plan it again instead
                        raise TaskError(409, f"{t['key']} is small and past intake; replan it "
                                             f"(pipeline_cli replan {t['key']}) so a new plan is sized and reviewed")
                if new != old:
                    if new == "small" and t["status"] not in ("INBOX", "PROPOSED"):
                        raise TaskError(409, f"{t['key']} is past intake; it cannot become small now")
                    cols["size"] = new
                    said.append(f"size {new}")
                    # CC-179: effective sizes, so a ticket the policy already made risky opens nothing new. In
                    # RESEARCHING no gate is written: plan_review opens it as it does today.
                    if t["status"] in RAISE_STATUSES and t["status"] != "RESEARCHING" and w["gate"] != "plan" \
                            and flow_mod.effective_size(old, pol) != "risky" \
                            and flow_mod.effective_size(new, pol) == "risky":
                        # CC-191 c4: a legacy ticket (plan accepted unsized) has no review; the reason must not claim one.
                        reviewed = (f["planReview"] or {}).get("verdict") == "APPROVE"
                        reason = ("size raised to risky after technical review: Jay approves the plan" if reviewed else
                                  "size raised to risky with no technical review on record: Jay approves the plan")
                        # planReview and plan_state stay: the review still counts and the ticket keeps its stage.
                        # "owner:plan" is sticky, like plan() and plan_review write it.
                        gate_work = {"gate": "plan", "gate_reason": reason,
                                     "confirmed": sorted((set(w["confirmed"]) - {"plan"}) | {"owner:plan"})}
                    # CC-199 (CTO decision: keep the gate inside `blocked`, as CC-179 does for a gate a block
                    # replaced). An unsized BLOCKED ticket skips the sized-only refusal above, so Jay's raise to
                    # risky would otherwise be written with no plan gate owed. The failure gate keeps the single slot
                    # and no gate_opened event is emitted (autonomy acts on it, and nothing is open yet);
                    # confirm(failure) and rework reopen blocked.planGate when the block clears. Every key blocked
                    # already has stays (stage and fromStatus tell confirm where to resume).
                    elif t["status"] == "BLOCKED" and flow_mod.effective_size(old, pol) != "risky" \
                            and flow_mod.effective_size(new, pol) == "risky":
                        b = w["blocked"]
                        if w["gate"] != "failure" or not isinstance(b, dict):
                            # A hand-moved BLOCKED ticket owes no failure gate to carry the plan gate in.
                            raise TaskError(409, f"{t['key']} is blocked with no failure gate; clear the block "
                                                 f"first, then raise the size")
                        resume = b.get("fromStatus") or RESUME_STATUS.get(b.get("stage"))
                        if not b.get("planGate") and resume in RAISE_STATUSES and resume != "RESEARCHING":
                            reason = "size raised to risky while blocked: Jay approves the plan when the block clears"
                            gate_work = {"blocked": dict(b, planGate=reason),
                                         "confirmed": sorted((set(w["confirmed"]) - {"plan"}) | {"owner:plan"})}
                            said.append("plan gate owed after the block")
            if cols:
                self._flow_set(tid, at, **cols)
            data = {k: (len(v) if isinstance(v, list) else v) for k, v in cols.items()}
            data.update({k: v for k, v in fields.items()})
            # CC-104 c8: which scope parts really changed (a resubmitted or reordered list is no change), so the
            # legacy-approval check can tell this event from a no-op. Events written before this key have none.
            now = {"criteria": cols.get("criteria", f["criteria"]), "requirements": cols.get("requirements", f["requirements"])}
            data["changed"] = [n for n, a_, b_ in zip(("criteria", "requirements"), flow_mod.scope_parts(f),
                                                      flow_mod.scope_parts(now)) if a_ != b_] \
                + (["size"] if cols.get("size", f["size"]) != f["size"] else [])
            if ids_changed:     # new keys beside data.criteria (still the count), so existing readers do not break
                data.update({k: v for k, v in ids_changed.items() if v})
            # A priority or due date alone is no scope change, and the activity line says what it was.
            events = [("pipeline.criteria", ("criteria updated: " if scope else "updated: ") + ", ".join(said), data)]
            if gate_work.get("gate"):       # CC-199: a plan gate owed after a block opens nothing yet
                events.append(("pipeline.gate_opened", "plan gate: " + gate_work["gate_reason"], {"gate": "plan"}))
            return fields, gate_work, events
        return self._tx(key, actor, fn, defer_work_init=True)

    def plan_review(self, key, verdict, actor, note, blast=None, tests=None, size=None, model=None, session=None,
                    tier=None, tier_reason=None):
        """The technical reviewer reads the investigator's plan: APPROVE sends it to build (a risky ticket opens the
        plan gate for Jay first); SEND_BACK returns it to investigation. Never the planner's own session.
        CC-082: on a project with approval tiers APPROVE also records a tier. Tier 2 (or no tier) opens Jay's plan
        gate; Tier 1 goes to build. A tier never lowers a size or closes a gate that size, labels or flags open."""
        if actor != "agent:tech-reviewer":
            raise TaskError(403, "a plan review is the technical reviewer's (--role tech-reviewer)")
        if verdict not in ("APPROVE", "SEND_BACK"):
            raise TaskError(400, "verdict must be APPROVE or SEND_BACK")
        note = _text(note, 2000, "note")
        blast = _text(blast, 2000, "blast")
        tests = _list(tests, "tests")
        if not note:
            raise TaskError(400, "say what the review found (--note)")
        if size is not None and size not in flow_mod.SIZES:
            raise TaskError(400, f"size must be one of {', '.join(flow_mod.SIZES)}")
        if not session:
            raise TaskError(400, "say which reviewer session reviews the plan (--session)")
        _meta(session, "session")
        raw_tier = None if tier is None else str(tier).strip().lower()
        if raw_tier is not None and raw_tier not in _TIER_TIERS:
            raise TaskError(400, "tier must be 1, 2 or unsure")
        tier_reason = _text(tier_reason, 300, "tierReason", multiline=False)
        # CC-066: the review text now goes into ticket_events, which is append-only, so a secret could never be
        # removed again (ticket_flow.plan_review is overwritten by the next review). Refuse before anything is written.
        for field, val in (("session", session), ("note", note), ("blast", blast), ("tierReason", tier_reason),
                           *[("tests", x) for x in tests]):
            # CC-237: the session keeps the strict filter; the text fields use the board check.
            if val and (redact(val)[1] if field == "session" else board_hides(val)):
                raise TaskError(400, f"the {field} has text the secret filter would hide (a key, token, password or "
                                     "connection string): reword it, plan reviews are kept for good")

        def fn(tid, t, w, at):
            self._need(t, ("RESEARCHING",), "a plan review")
            f = self._flow(tid)
            pol = policy(t)
            if "techReview" not in flow_mod.route(f["size"], pol) or f["size"] not in flow_mod.SIZES:
                raise TaskError(409, f"{t['key']}'s route has no technical review")
            if not f["reviewDue"] or w["gate"] == "plan":
                raise TaskError(409, f"{t['key']} has no plan waiting for technical review")
            planner = (w["roles"].get("planner") or {}).get("session")
            if planner and session == planner:
                raise TaskError(409, "the investigator cannot review its own plan; a fresh session must")
            if raw_tier is not None and not pol["tiers"]:
                raise TaskError(400, f"{t['key']}'s project has no approval tiers; leave out --tier")
            tier_no, tier_why = None, None
            if pol["tiers"] and verdict == "APPROVE":
                tier_no = _TIER_TIERS.get(raw_tier)
                if tier_no == 1:
                    if not tier_reason:
                        raise TaskError(400, "a Tier 1 approval needs its reason (--tier-reason)")
                    refusal = self._tier1_refusal(t, w)
                    if refusal:
                        raise TaskError(409, f"not Tier 1: {refusal}")
                    tier_why = tier_reason
                elif tier_no is None:       # no tier, or "unsure": unclear is Tier 2 (c4)
                    tier_no = 2
                    tier_why = "unclear: treated as Tier 2" + (f": {tier_reason}" if tier_reason else "")
                else:
                    tier_why = tier_reason or "Tier 2"
            order = {s: i for i, s in enumerate(flow_mod.SIZES)}
            cur = flow_mod.effective_size(f["size"], pol)
            new = cur
            if size is not None:
                if order[size] < order[cur]:
                    raise TaskError(403, "the technical reviewer can raise a size, not lower it")
                new = size
            review = {"verdict": verdict, "by": actor, "session": session, "at": at, "note": note, "blast": blast,
                      "tests": tests}
            if tier_no:
                review.update(tier=tier_no, tierReason=tier_why)
            # CC-066: every verdict's text also rides on its event, so work().planReviews keeps reviews that
            # ticket_flow.plan_review loses when a new plan clears it.
            kept = {"session": session, "note": note, "blast": blast, "tests": tests}
            if tier_no:
                kept.update(tier=tier_no, tierReason=tier_why)
            work = {"roles": self._role(w, "tech-reviewer", model, session, at)}
            cols = {"plan_review": review}
            if new != f["size"]:
                cols["size"] = new
            if verdict == "SEND_BACK":
                rounds = dict(f["rounds"])
                rounds["techReview"] = int(rounds.get("techReview") or 0) + 1
                cols.update(rounds=rounds, review_due=None)
                self._flow_set(tid, at, **cols)
                if rounds["techReview"] >= MAX_REVIEW_CYCLES:
                    reason = f"{rounds['techReview']} technical reviews sent the plan back"
                    work.update(gate="failure", gate_reason=reason,
                                blocked={"stage": "PLAN", "flowStage": "techReview", "reason": reason, "at": at})
                    return {"status": "BLOCKED"}, work, [
                        ("pipeline.plan_reviewed", f"plan sent back (round {rounds['techReview']})",
                         dict(kept, verdict=verdict, rounds=rounds["techReview"], blocked=True)),
                        ("pipeline.blocked", reason, {"stage": "PLAN"})]
                return {}, work, [("pipeline.plan_reviewed", f"plan sent back (round {rounds['techReview']})",
                                   dict(kept, verdict=verdict, rounds=rounds["techReview"]))]
            # CC-207: "owner:plan" is sticky on sized tickets too, as plan() keeps it on unsized ones. Without this
            # Jay could clear the label, lower the size (Developer Unlock) and get a new plan past the gate with no press.
            sticky = "owner:plan" in w["confirmed"]
            if new == "risky" or tier_no == 2 or sticky:
                # The existing plan gate: Jay approves a risky plan, or a Tier 2 plan (CC-082), after the technical
                # review. Tier 2 changes no size and adds no stage: the same gate, nothing after it.
                self._flow_set(tid, at, **cols)
                if new == "risky":
                    reason = "technical review approved; risky: " + (", ".join(pol["planReasons"]) or "sized risky")
                    if tier_no == 2:
                        reason += f" · Tier 2: {tier_why}"
                elif tier_no == 2:
                    reason = f"Tier 2: {tier_why}"
                else:
                    reason = "technical review approved; this ticket's plan needed Jay before"
                work.update(gate="plan", gate_reason=reason[:300], plan_state="proposed",
                            confirmed=sorted(set(w["confirmed"]) | {"owner:plan"}))
                # CC-207: the sticky mark alone adds a new gate reason ("needed Jay before", above) and a matching
                # event text, so the log explains a gate on a ticket that is no longer risky. The risky and Tier 2
                # reason wording is unchanged.
                why = ("plan approved; Jay approves risky and Tier 2 plans"
                       if new == "risky" or tier_no == 2
                       else "plan approved; the sticky owner:plan mark (a plan that needed Jay before) opened the plan gate")
                return {}, work, [("pipeline.plan_reviewed", why,
                                   dict(kept, verdict=verdict, gate=True)),
                                  ("pipeline.gate_opened", "plan gate: " + reason[:200], {"gate": "plan"})]
            cols["review_due"] = None
            self._flow_set(tid, at, **cols)
            work.update(plan_state="accepted", gate=None, gate_reason=None)
            return {"status": "READY_TO_IMPLEMENT"}, work, [("pipeline.plan_reviewed", "plan approved",
                                                             dict(kept, verdict=verdict, gate=False))]
        return self._tx(key, actor, fn)

    @staticmethod
    def _tier1_refusal(t, w):
        """Why this ticket cannot be Tier 1 (CC-082), or None. The tech reviewer's judgement decides between Tier 1 and
        2; this only refuses what a path, the ticket type or its history already rules out."""
        plan = w.get("plan") or {}
        raw = plan.get("affectedRaw")        # a plan recorded before this key existed has none: Tier 2
        why = tier1_refusal_paths(t["project"], raw, tier1_exts_of(t["project"]), tier2_paths_of(t["project"]),
                                   *tier1_folders_of(t["project"]))
        if why:
            return why
        # The same floor that bars "small" at intake applies here: a reviewer may raise a tier, never lower it below
        # what the ticket's type or labels already make Tier 2 (CC-082, question 250).
        floor = _small_tier2_trigger(t)
        if floor:
            return f"{floor} is Tier 2"
        if "owner:plan" in w["confirmed"]:      # same stickiness as plan(): a plan that needed Jay keeps needing him
            return "this ticket's plan needed Jay before"
        return None

    @staticmethod
    def _marks(raw):
        """({criterion id: "pass" | "fail"}, {criterion id: what the reviewer did and saw}) from a dict, a list of
        {id, state, seen} or a list of "ID=state[:what you did and saw]". The observation is the reviewer's own
        sentence (CC-104 c3): it is stored apart from proof and is never proof."""
        if raw is None:
            return {}, {}
        if isinstance(raw, dict):
            items = [(k, v, None) for k, v in raw.items()]
        elif isinstance(raw, list):
            items = []
            for m in raw:
                if isinstance(m, str) and "=" in m:
                    cid, _, rest = m.partition("=")
                    state, _, seen = rest.partition(":")
                    items.append((cid, state.strip(), seen))
                elif isinstance(m, dict):
                    items.append((m.get("id"), m.get("state"), m.get("seen")))
                else:
                    raise TaskError(400, "mark a criterion as ID=pass or ID=fail")
        else:
            raise TaskError(400, "criteria marks are {id: pass|fail}")
        out, seen_by = {}, {}
        for cid, state, seen in items:
            if isinstance(state, str) and ":" in state and seen is None:
                state, _, seen = state.partition(":")
            if not isinstance(cid, str) or not CRITERION_ID_RE.match(cid.strip()) or state not in ("pass", "fail"):
                raise TaskError(400, "mark a criterion as ID=pass or ID=fail (ids look like c1)")
            if cid.strip() in out:     # CC-116: today the last one wins, so ["c1=fail", "c1=pass"] was a pass
                raise TaskError(400, f"criterion {cid.strip()} is marked twice in one call")
            out[cid.strip()] = state
            if seen is not None and str(seen).strip():
                text = " ".join(str(seen).split())
                if len(text) > 500:
                    raise TaskError(400, f"the observation for {cid.strip()} is longer than 500 characters")
                seen_by[cid.strip()] = text
        return out, seen_by

    SEEN_MIN = 15          # long enough to say what was done and what happened, e.g. "Clicked Export; 3 rows"
    evidence_root = None   # config evidence_root, set by the daemon; tests point it at a temp folder

    def _proof_reuse(self, tid, head, items):
        """Under the transaction: a proof file's bytes (sha256) were never another ticket's proof, and a same-ticket
        reuse at an earlier head is marked sameAs (a screenshot of an unchanged screen, reviewed again)."""
        for i in items:
            rows = self.db.execute("SELECT ticket_id, ref FROM ticket_evidence WHERE kind IN ('file','screenshot') "
                                   "AND note LIKE ?", (f"user check proof%sha256 {i['sha256']};%",)).fetchall()
            if any(r[0] != tid for r in rows):
                raise TaskError(409, f"proof {i['ref']} is another ticket's proof file (same bytes); each ticket's "
                                     f"proof is made for its own change")
            earlier = [r[1].split("/", 1)[0] for r in rows if not r[1].startswith(head + "/")]
            if earlier:
                i["sameAs"] = earlier[-1]

    def user_check(self, key, result, head, actor, note, marks=None, pr=None, open_prs=(), model=None, session=None,
                   proof=None):
        """The user reviewer tries the change on the PR's current head against the acceptance criteria. pass needs
        every criterion passed on that head, one distinct observation per criterion, and proof files ccd opens itself
        (CC-104); fail sends it back to build (a rework) and spends the only round."""
        if actor not in USER_REVIEWERS:
            raise TaskError(403, "a user check is the user reviewer's (--role user-reviewer or design-reviewer)")
        if result not in ("pass", "fail"):
            raise TaskError(400, "result must be pass or fail")
        if not isinstance(head, str) or not SHA_RE.fullmatch(head):
            raise TaskError(400, "head must be the PR head commit SHA")
        note = _text(note, 2000, "note")
        if not note:
            raise TaskError(400, "say what was checked (--note)")
        if not session:
            raise TaskError(400, "say which session ran the user check (--session)")
        _meta(session, "session")
        marks, seen_by = self._marks(marks)
        # CC-203 (QA report): a fail carries its proof files too; CC-181's "ccd ignores proof on a fail" left failure
        # evidence without files. A fail needs none (refs may be empty); a pass still does.
        refs = evidence_mod.parse(proof)
        prs = [{"ref": str(p.get("ref")), "head": str(p.get("head") or "")} for p in open_prs or ()
               if isinstance(p, dict) and p.get("ref")]
        # CC-104: the files are opened BEFORE the transaction (a slow disk must not hold the write lock) and every
        # condition they were read under is rechecked inside it. A refusal here is held until the cheaper checks in
        # fn have spoken, so their messages and order stay as they were.
        items, pre_err, pre_scope = None, None, None
        if result == "pass" or refs:
            try:
                tid0 = self.ts._id_of(key)
                t0 = self.ts.get(key)
                pre_scope = flow_mod.scope_digest(self._flow(tid0))
                items = evidence_mod.open_proofs(self.evidence_root, t0["project"], t0["key"], head, refs)
            except TaskError as e:
                pre_err = e

        def fn(tid, t, w, at):
            # CC-161 c2: a Ready to Merge ticket whose check is owed (a label added after approval, a row promoted
            # before the file rule) had no way to get it: the seat was refused "needs IN_REVIEW" and only Jay's HQ
            # move helped. It is accepted there; every other status, and a Ready ticket whose check counts, keeps the
            # refusal. The route is read after the surface store below, so it is the one for this head.
            if t["status"] != "READY_TO_MERGE":
                self._need(t, ("IN_REVIEW",), "a user check")
            self._one_pr(tid, t, pr, head)
            self._post_merge_guard(t, w, pr)
            if pr and pr.get("head") == head:
                self._surface_store(tid, pr, at)       # CC-112, as in review()
            f = self._flow(tid)
            if t["status"] == "READY_TO_MERGE" and (
                    "userCheck" not in flow_mod.route(f["size"], self._pol(t, f), head=head)
                    or self._owed(tid, t, head=head) is None):
                self._need(t, ("IN_REVIEW",), "a user check")
            if "userCheck" not in flow_mod.route(f["size"], self._pol(t, f), head=head):
                raise TaskError(409, f"{t['key']}'s route has no user check")
            if not pr or not pr.get("head"):
                raise TaskError(409, f"{t['key']} has no open PR ccd can see; one PR per user check (if its PR is "
                                     f"closed or gone, the lead runs rework)")
            if pr["head"] != head:
                raise TaskError(409, f"{head[:7]} is not the PR's current head ({pr['head'][:7]})")
            impl = (w["roles"].get("implementer") or {})
            own = {x for x in (impl.get("session"), t["key"].lower(), t["key"]) if x}
            if session in own:
                raise TaskError(409, "the developer cannot check its own work; a fresh session must")
            crit = [dict(c) for c in f["criteria"]]
            ids = {c["id"] for c in crit}
            unknown = sorted(set(marks) - ids)
            if unknown:
                raise TaskError(400, f"no criterion {unknown[0]} on {t['key']}")
            for c in crit:
                if c["id"] in marks:
                    c.update(state=marks[c["id"]], by=actor, at=at, head=head)
            ui = False
            if result == "pass":
                # CC-116: a pass marks every criterion in THIS call; marks stored by an earlier call or an earlier
                # pass never count (an old pass with no marks, or after a requirements edit, was accepted).
                if not crit:
                    raise TaskError(409, f"{t['key']} has no acceptance criteria to pass; the lead replans it "
                                         f"(pipeline_cli replan) and adds one")
                left = [c["id"] for c in crit if marks.get(c["id"]) != "pass"]
                if left:
                    raise TaskError(409, f"pass needs every criterion marked pass in this call at {head[:7]}: "
                                         f"{', '.join(left[:10])} not yet")
                # CC-104 c3: one observation per criterion, each long enough to say something and no two the same.
                # A refusal writes nothing and spends no round.
                short = [c["id"] for c in crit if len(seen_by.get(c["id"], "")) < self.SEEN_MIN]
                if short:
                    raise TaskError(409, f"pass needs what you did and saw for each criterion "
                                         f"(ID=pass:what you did and saw, at least {self.SEEN_MIN} characters): "
                                         f"{', '.join(short[:10])} has none")
                norm = [flow_mod.norm_seen(seen_by[c["id"]]) for c in crit]
                if len(set(norm)) != len(norm):
                    raise TaskError(409, "two criteria have the same observation; say what you did and saw for "
                                         "each one")
                # CC-104 c7: whether this is UI work comes from the label or flag, the design reviewer, or the PR's
                # files at THIS head (any rename or copy counts). Metadata that is missing, cut short or for another
                # head never lowers the requirement: the pass waits for a poll that has it.
                pol = policy(t)
                by_label = bool(pol.get("ui")) or actor == "agent:design-reviewer"
                changed = flow_mod.ui_change(pr, head)
                if not by_label and changed is None:
                    raise TaskError(409, f"ccd has not read a complete list of {t['key']}'s changed files at "
                                         f"{head[:7]}; wait for the next GitHub poll (or put the ui label on it) and "
                                         f"run the check again")
                ui = by_label or changed is True
                if pre_err is not None:
                    # CC-171: the proof refusal was worded before ccd knew the change has no screen; say only
                    # "--proof PATH" there, and keep the PNG wording for a change with a screen.
                    code = getattr(pre_err, "code", None)
                    if not ui and code in ("no_proof", "view_not_png"):
                        raise TaskError(409, evidence_mod.no_screen_text(code, t["key"], head,
                                                                         getattr(pre_err, "label", "")))
                    raise pre_err
                if flow_mod.scope_digest(f) != pre_scope:
                    raise TaskError(409, f"{t['key']}'s criteria or requirements changed while ccd read the proof; "
                                         f"run the check again")
                evidence_mod.require_views(items, ui, t["project"])
            elif refs:
                # CC-203: a fail's files are kept as given; a refused file refuses the record (nothing written, no
                # round spent), and the screen-view rule is a pass rule only.
                if pre_err is not None:
                    raise pre_err
                if flow_mod.scope_digest(f) != pre_scope:
                    raise TaskError(409, f"{t['key']}'s criteria or requirements changed while ccd read the proof; "
                                         f"run the check again")
            if items:
                self._proof_reuse(tid, head, items)
            check = {"result": result, "head": head, "pr": pr.get("ref"), "by": actor, "session": session, "at": at,
                     "note": note}
            if result == "pass":
                check["scope"] = flow_mod.scope_digest({"criteria": crit, "requirements": f["requirements"]})
                check["ui"] = ui
                check["proof"] = items
                check["observations"] = {c["id"]: seen_by[c["id"]] for c in crit}
            elif seen_by:
                check["observations"] = seen_by
            if items:
                if result != "pass":
                    check["proof"] = items       # CC-203
                for i in items:
                    dims = f"; {i['width']}x{i['height']}" if "width" in i else ""
                    self.db.execute("INSERT INTO ticket_evidence(ticket_id, at, actor, stage, kind, ref, note) "
                                    "VALUES (?,?,?,?,?,?,?)",
                                    (tid, at, actor, stage_of(t["status"]), i["kind"], f"{head}/{i['ref']}",
                                     f"user check proof at {head[:7]}{' (' + i['view'] + ')' if i['view'] else ''}; "
                                     f"sha256 {i['sha256']}; {i['bytes']} bytes{dims}"))
            seat = "design-reviewer" if actor == "agent:design-reviewer" else "user-reviewer"
            work = {"roles": self._role(w, seat, model, session, at)}
            if result == "pass":
                self._flow_set(tid, at, criteria=crit, user_check=check)
                return {}, work, [("pipeline.user_checked", f"user check passed at {head[:7]}",
                                   {"result": "pass", "head": head, "from": t["status"], "session": session})]
            rounds = dict(f["rounds"])
            rounds["userCheck"] = int(rounds.get("userCheck") or 0) + 1
            self._flow_set(tid, at, criteria=crit, user_check=check, rounds=rounds)
            work.update(review_verdict=None,
                        confirmed=[g for g in _no_merge(w["confirmed"]) if g not in ("ui", "deploy")],
                        verification=None, deploy=None)
            if w["gate"] in ("merge", "ui", "deploy"):
                work.update(gate=None, gate_reason=None)
            events = [("pipeline.user_checked", f"user check failed at {head[:7]} (round {rounds['userCheck']})",
                       {"result": "fail", "head": head, "rounds": rounds["userCheck"],
                        "blocked": rounds["userCheck"] >= MAX_REVIEW_CYCLES, "session": session})]
            if rounds["userCheck"] >= MAX_REVIEW_CYCLES:
                reason = f"{rounds['userCheck']} user checks failed"
                work.update(gate="failure", gate_reason=reason,
                            blocked=_keep_plan_gate(w, {"stage": "BUILD", "flowStage": "userCheck",
                                                        "reason": reason, "at": at}))
                return {"status": "BLOCKED"}, work, events + [("pipeline.blocked", reason, {"stage": "BUILD"})]
            # The PRs this rework is about (rework_prs / new_head): only a new head returns it to review.
            return {"status": "IN_PROGRESS"}, work, events + [
                ("pipeline.rework", "back to implementation: the user check failed",
                 {"from": t["status"], "prs": prs, "via": "userCheck"})]
        return self._tx(key, actor, fn)

    def close(self, key, note, actor):
        """The lead's closing note: what was done and anything the next person should know. On a standard or risky
        ticket, a verified ticket waits for it in VERIFYING; recording it finishes the ticket (when nothing else,
        such as an open child, a gate or a live deploy, is left)."""
        self._lead(actor, "the closing note")
        note = _text(note, 4000, "note")
        if not note:
            raise TaskError(400, "a closing note says what was done (--note)")

        def fn(tid, t, w, at):
            self._need(t, ("VERIFYING", "DONE"), "a closing note")
            if t["status"] == "VERIFYING" and (w["verification"] or {}).get("result") != "pass":
                raise TaskError(409, f"{t['key']} has not passed verification yet")
            kids = self._children(tid)["open"]
            if kids and t["status"] == "VERIFYING":
                raise TaskError(409, f"{t['key']} has open children: {', '.join(kids[:10])}; finish them first")
            self._flow_set(tid, at, closing={"note": note, "by": actor, "at": at})
            events = [("pipeline.closed_note", "closing note recorded", {})]
            if t["status"] == "DONE" or w["gate"]:      # an open owner check stays as it is
                return {}, {}, events
            status, work, ev = self._after_verify(t, w)
            return status, work, events + ev
        return self._tx(key, actor, fn)

    def sweep_stale(self, now=None):
        """Mark tickets that have had no pipeline step for 48 hours in stages 2-6: one pipeline.flow_stale event per
        quiet spell (a later step starts a new one). Returns [(ticket, changes, events)] for the daemon to announce."""
        now = _now() if now is None else now
        out = []
        # The very first sweep (no stale mark was ever made) marks what is already quiet without events, so
        # turning the flow on does not flood the briefing with every old ticket.
        first = not self.db.execute("SELECT 1 FROM ticket_flow WHERE stale_at IS NOT NULL LIMIT 1").fetchone()
        for (key, tid) in self.db.execute(
                "SELECT key, id FROM tickets WHERE archived=0 AND status IN "
                "('RESEARCHING','READY_TO_IMPLEMENT','IN_PROGRESS','IN_REVIEW') ORDER BY id").fetchall():
            fl, _h = self.flow_of(key, now=now)
            if not fl["stale"]:
                continue
            marked = self._flow(tid)["staleAt"]
            if marked is not None and marked >= fl["idleSince"]:
                continue

            def fn(tid, t, w, at):
                self._flow_set(tid, at, stale_at=at)
                return {}, {}, ([] if first else [(flow_mod.STALE_KIND, "no step recorded for 48 hours", {})])
            out.append(self._tx(key, "system:automation", fn))
        return out

    def quiet_tickets(self, now=None):
        """CC-085: open tickets with no recorded progress in SWEEP_QUIET, as [{key, status, days}], oldest first. Reads
        only and returns no title (a title is agent-written text). Progress is what ccd itself records on the ticket
        (Jay's answer 457): any pipeline step (handoffs and Jay's answers included) or a status change, the same rule as
        the 48-hour idle clock; PR pushes are not watched. A push counts only through a step or status move ccd records
        for it. Skipped: a ticket Jay is already being asked about, one at a gate, and one of a paused project."""
        now = _now() if now is None else now
        out = []
        for key, tid, project, status, created, gate in self.db.execute(
                "SELECT t.key, t.id, t.project, t.status, t.created_at, w.gate FROM tickets t LEFT JOIN ticket_work w "
                "ON w.ticket_id=t.id WHERE t.archived=0 AND t.status NOT IN (?,?,?) ORDER BY t.id",
                CLOSED_STATUSES).fetchall():
            if gate or registry.paused(project) or self.db.execute(
                    "SELECT 1 FROM ticket_questions WHERE ticket_id=? AND answered_at IS NULL", (tid,)).fetchone():
                continue
            last = self.db.execute(
                "SELECT MAX(at) FROM ticket_events WHERE ticket_id=? AND kind != ? AND "
                "(kind LIKE 'pipeline.%' OR field = 'status')", (tid, flow_mod.STALE_KIND)).fetchone()[0]
            since = max(last or 0, created or 0)
            if now - since >= SWEEP_QUIET:
                out.append((since, tid, {"key": key, "status": status, "days": int((now - since) // 86400)}))
        return [t for _, _, t in sorted(out, key=lambda x: x[:2])]
