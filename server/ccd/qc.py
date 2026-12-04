"""HQ QC section (CC-122): one card per feature shipped to live, newest first.

Cards come from existing records only: the released tickets (their release record and version), the lines of
docs/jay/UI_TESTS.md (steps and expected result, read only), and Jay's pass or fail on the card. A card missing its
UI_TESTS line or its release record still renders, with the gaps said plainly. A pass is stored as a ticket event, so
a passed card stays closed after a reload or restart; a fail routes to the project's lead through the existing
lead path, once, with the ticket link.
"""
import re

MAX_NOTE = 500          # a feedback note is short; a longer one is refused, not cut (CC-122)
LINE_RE = re.compile(r"^- \[ \] (?P<ticket>\S+) · (?P<what>[^·]+?)(?: · (?P<link>\S+))?\s*$")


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

    shipped: [{key, title, version, shippedAt, changed, link}] from the release records (synthetic in tests).
    ui_lines: ui_test_lines(...) output. verdicts: {key: {result: 'pass'|'fail', note, at}} from the ticket events.
    A pass closes the card (it is still listed, marked closed). A fail stays open with its note.
    """
    by_ticket = {}
    for line in ui_lines or []:
        by_ticket.setdefault(line["ticket"], line)
    cards = []
    for s in sorted(shipped or [], key=lambda x: x.get("shippedAt") or "", reverse=True):
        key = s.get("key")
        ui = by_ticket.get(key)
        verdict = (verdicts or {}).get(key) or {}
        cards.append({
            "key": key,
            "title": s.get("title") or "",
            "version": s.get("version") or "",
            "link": s.get("link") or (ui or {}).get("link") or "",
            "changed": s.get("changed") or "",
            "shippedAt": s.get("shippedAt") or "",
            # The card still renders without its UI_TESTS line: the gap is said, not hidden.
            "steps": (ui or {}).get("what") or "No UI_TESTS line for this ticket yet.",
            "expected": "See the steps." if ui else "",
            "evidence": {"userCheck": s.get("userCheck") or USER_CHECK_NONE, "screenshots": s.get("screenshots") or []},
            "result": verdict.get("result") or "open",
            "note": verdict.get("note") or "",
            "closed": verdict.get("result") == "pass",
        })
    return cards


def fail_message(card):
    """What the project's lead is sent on a fail: the ticket, the version, the note and the link. Written once per
    fail; the caller sends it through the existing lead path (leadchat.deliver_to_lead)."""
    return (f"QC fail on {card['key']} ({card.get('version') or 'version unknown'}): {card.get('title') or ''}. "
            f"Feedback: {card.get('note') or '(no note)'}. Ticket and evidence: {card.get('link') or 'no link'}.")


# ---- live release and shipped-to-live (CC-122, cto's decision) ----
# A ticket is shipped to live when its PR's merge commit is an ancestor of the commit the live release serves.
# The live release is the name web/current points at: releases/<stamp>-<short sha> (scripts/deploy-web.sh). Its
# release time is the stamp; a ticket's release time is the earliest release that contains its merge commit.

import os
import re
import subprocess
from pathlib import Path

SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")   # a hex commit only: never a git option, never a ref name
USER_CHECK_NONE = "no user check recorded"


def live_release(web_current):
    """(stamp, sha) of the release that web/current serves, or (None, None) if it is not a release."""
    try:
        target = os.readlink(web_current)
    except OSError:
        return None, None
    stamp, _, sha = Path(target).name.rpartition("-")
    if not stamp or not SHA_RE.match(sha or ""):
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
        stamp, _, sha = name.rpartition("-")
        if stamp and SHA_RE.match(sha or ""):
            out.append((stamp, sha))
    return sorted(out)


def is_ancestor(repo, commit, of):
    """True if `commit` is an ancestor of `of`. Both must be hex; anything else is False, never a git call."""
    if not (SHA_RE.match(commit or "") and SHA_RE.match(of or "")):
        return False
    try:
        r = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, of],
                           capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def shipped_records(repo, merges, releases, live_sha):
    """The tickets shipped to live, newest release first. merges: [{key, title, sha, version, link, ...}];
    releases: release_names() output. A ticket is shipped if its merge is in the live release; its shippedAt is the
    earliest release that contains it (the release time). Tickets not in the live release are left out."""
    out = []
    for m in merges or []:
        sha = m.get("sha") or ""
        if not is_ancestor(repo, sha, live_sha):
            continue
        first = None
        for stamp, rel_sha in releases or []:
            if is_ancestor(repo, sha, rel_sha):
                first = stamp
                break
        out.append(dict(m, shippedAt=first or "", userCheck=m.get("userCheck") or USER_CHECK_NONE))
    return out
