"""HQ QC section (CC-122): one card per feature shipped to live, newest first.

Cards come from existing records only: the tickets whose UI_TESTS line Jay must check (docs/jay/UI_TESTS.md, read only),
their merged PR (ticket_work.merge), the plan summary, the recorded user check and evidence, and Jay's pass or fail on the
card. A pass is stored as a ticket event, so a passed card stays closed after a reload or restart; a fail is stored the
same way, and goes to the project's lead through the existing lead path (leadchat.deliver_to_lead), with its delivery
result kept so a fail that did not reach the lead can be sent again.
"""
import os
import re
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path

MAX_NOTE = 500          # a feedback note is short; a longer one is refused, not cut (CC-122)
LINE_RE = re.compile(r"^- \[ \] (?P<ticket>\S+) · (?P<what>[^·]+?)(?: · (?P<link>\S+))?\s*$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")   # a hex commit only: never a git option, never a ref name
USER_CHECK_NONE = "no user check recorded"
# Lead delivery results that mean Jay's words reached the lead; lead-offline and lead-paused do not (leadchat).
DELIVERED = ("nudged", "queued")
_REACH_MAX = 64
_reach = OrderedDict()   # commit -> frozenset of every commit it contains; a commit's history never changes
# qc_state runs on worker threads (api.py), so two reads can touch the cache at once; the lock keeps the LRU order intact.
_reach_lock = threading.Lock()


def ui_test_lines(text):
    """The checkbox lines of docs/jay/UI_TESTS.md: [{ticket, what, link}]. Anything that is not a checkbox line is
    ignored (the heading and the prose). Read only; this never writes the file."""
    out = []
    for raw in (text or "").splitlines():
        m = LINE_RE.match(raw.strip())
        if m:
            out.append({"ticket": m.group("ticket"), "what": m.group("what").strip(),
                        "link": m.group("link") or ""})
    return out


def check_note(note):
    """The feedback note: a string of at most MAX_NOTE characters, stripped. Overlong is refused (ValueError), never cut."""
    text = " ".join(str(note or "").split())
    if len(text) > MAX_NOTE:
        raise ValueError(f"the note is {len(text)} characters; the limit is {MAX_NOTE}")
    return text


def build_cards(shipped, ui_lines, verdicts):
    """Cards, newest first.

    shipped: [{key, title, version, shippedAt, changed, link, userCheck, screenshots}] (see shipped_records).
    ui_lines: ui_test_lines(...) output. verdicts: {key: {result: 'pass'|'fail', note, sent}} from the ticket events.
    A pass closes the card (it is still listed, marked closed). A fail stays open with its note.
    """
    by_ticket = {}
    for line in ui_lines or []:
        by_ticket.setdefault(line["ticket"], line)
    cards = []
    # Newest release first; a stable tiebreak on the key, so cards in one release keep their order between loads.
    for s in sorted(shipped or [], key=lambda x: (x.get("shippedAt") or "", x.get("key") or ""), reverse=True):
        key = s.get("key")
        ui = by_ticket.get(key)
        verdict = (verdicts or {}).get(key) or {}
        cards.append({
            "key": key,
            "title": s.get("title") or "",
            "version": s.get("version") or "",
            # The feature link is the UI_TESTS line's (what Jay opens to check); the ticket link stays separate.
            "link": (ui or {}).get("link") or f"#/tasks/{key}",
            "ticketLink": f"#/tasks/{key}",
            "changed": s.get("changed") or "",
            # "shippedAt" is the release stamp; a ticket older than the kept releases says so in "releaseNote".
            "shippedAt": s.get("shippedAt") or "",
            "releaseNote": s.get("releaseNote") or "",
            # The card still renders without its UI_TESTS line: the gap is said, not hidden.
            "steps": (ui or {}).get("what") or "No UI_TESTS line for this ticket yet.",
            "uiLink": (ui or {}).get("link") or "",
            # The expected result: the ticket's acceptance criteria (qc_state reads them); none recorded is said plainly.
            "expected": s.get("expected") or "No acceptance criteria recorded on the ticket.",
            "evidence": {"userCheck": s.get("userCheck") or USER_CHECK_NONE, "screenshots": s.get("screenshots") or []},
            "result": verdict.get("result") or "open",
            "note": verdict.get("note") or "",
            "sent": bool(verdict.get("sent")),
            "closed": verdict.get("result") == "pass",
        })
    return cards


def fail_message(card):
    """What the project's lead is sent on a fail: the ticket, the version, the note and the link. Written once per
    fail; the caller sends it through the existing lead path (leadchat.deliver_to_lead)."""
    return (f"QC fail on {card['key']} ({card.get('version') or 'version unknown'}): {card.get('title') or ''}. "
            f"Feedback: {card.get('note') or '(no note)'}. Ticket: {card.get('ticketLink') or card.get('link') or 'no link'}. "
            f"Feature: {card.get('link') or 'no link'}.")


# ---- live release and shipped-to-live (CC-122, cto's decision) ----
# A ticket is shipped to live when its PR's merge commit is an ancestor of the commit the live release serves.
# The live release is the name web/current points at: releases/<stamp>-<short sha>[-dirty] (scripts/deploy-web.sh).
# Its release time is the stamp; a ticket's release time is the earliest kept release that contains its merge commit.

def live_release(web_current):
    """(stamp, sha) of the release that web/current serves, or (None, None) if it is not a release. A dirty build
    (`<stamp>-<sha>-dirty`) is the same commit with uncommitted changes, so its sha is used."""
    try:
        target = os.readlink(web_current)
    except OSError:
        return None, None
    name = Path(target).name
    if name.endswith("-dirty"):
        name = name[: -len("-dirty")]
    stamp, _, sha = name.rpartition("-")
    # CC-232: fullmatch, not match: $ matches before a final newline.
    if not stamp or not SHA_RE.fullmatch(sha or ""):
        return None, None
    return stamp, sha


def release_names(web_releases):
    """[(stamp, sha)] for every release folder that has the release-name shape, oldest first."""
    out = []
    try:
        names = os.listdir(web_releases)
    except OSError:
        return out
    for name in names:
        if name.endswith("-dirty"):
            name = name[: -len("-dirty")]
        stamp, _, sha = name.rpartition("-")
        # CC-232: fullmatch (see reachable): $ matches before a final newline.
        if stamp and SHA_RE.fullmatch(sha or ""):
            out.append((stamp, sha))
    return sorted(set(out))


def reachable(repo, sha):
    """Every commit that `sha` contains, as a frozenset of full hashes (one `git rev-list` per commit, cached: a commit's
    history never changes). None if the commit is not a hex commit or git cannot read it."""
    # CC-232: fullmatch, not match: "<sha>\n" must not reach git rev-list.
    if not SHA_RE.fullmatch(sha or ""):
        return None
    with _reach_lock:
        if sha in _reach:
            _reach.move_to_end(sha)
            return _reach[sha]
    try:
        r = subprocess.run(["git", "-C", str(repo), "rev-list", sha], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    full = frozenset(r.stdout.split())
    with _reach_lock:
        _reach[sha] = full
        if len(_reach) > _REACH_MAX:
            _reach.popitem(last=False)
    return full


def is_ancestor(repo, commit, of):
    """True if `commit` is an ancestor of `of` (both hex; anything else is False)."""
    contained = reachable(repo, of)
    return bool(contained) and commit in contained


def shipped_records(repo, merges, releases, live_sha):
    """The tickets shipped to live, newest release first. merges: [{key, title, sha, ...}]; releases: release_names()
    output (oldest first). A ticket is shipped if its merge commit is in the live release (set membership, one git call
    per release). shippedAt is the earliest kept release that contains it. A ticket that is only in the oldest kept
    release is older than the kept window: its date is said as "on or before <stamp>", not invented."""
    live = reachable(repo, live_sha)
    if not live:
        return []
    rel_sets = []
    for stamp, rel_sha in releases or []:
        rs = reachable(repo, rel_sha)
        if rs is not None:
            rel_sets.append((stamp, rs))
    out = []
    for m in merges or []:
        sha = m.get("sha") or ""
        if sha not in live:
            continue
        first = next((stamp for stamp, rs in rel_sets if sha in rs), "")
        oldest = rel_sets[0][0] if rel_sets else ""
        note = f"on or before {oldest}" if first and first == oldest else ""
        out.append(dict(m, shippedAt="" if note else first, releaseNote=note,
                        userCheck=m.get("userCheck") or USER_CHECK_NONE))
    return out
