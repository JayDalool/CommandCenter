"""The delivery flow: nine stages, three sizes, seats and hand-offs (docs/flow, the shared flow contract).

This module only READS. It derives where a ticket is in the nine-stage flow from what the pipeline already
records (the canonical status, `ticket_work`, the new `ticket_flow` row and the ticket's events). The ops that move
a ticket live in pipeline.py, as before; there is no second status set.

    #  stage        seat            canonical status while in it
    1  intake       lead            INBOX, PROPOSED
    2  investigate  investigator    RESEARCHING, no plan waiting for review
    3  techReview   techReviewer    RESEARCHING, plan recorded and waiting for (or approved by) the technical reviewer
    4  build        developer       READY_TO_IMPLEMENT, IN_PROGRESS
    5  userCheck    userReviewer    IN_REVIEW, user check not passed on the current head
    6  codeReview   codeReviewer    IN_REVIEW, user check passed (or not on the route)
    7  merge        jay             READY_TO_MERGE
    8  release      verifier        VERIFYING
    9  done         lead            DONE

Routes by size. A ticket nobody has sized yet ("Not sized") keeps the steps it had before the flow existed: no
technical review, no user check; technical review still shows as owed (todo) and the ticket cannot start until it
is sized and its plan approved (CC-138). Sizing it (intake, or the `criteria` op) puts it on its route.

    small     intake > build > codeReview > merge > release > done      (+ userCheck when policy().ui, or when the
                                                                         PR's changed files are not all docs, tests or server code outside the user-visible list, CC-112)
    standard  all nine
    risky     all nine; Jay approves the plan after techReview and approves the release
"""
import hashlib
import json
import re
import time

STAGES = ("intake", "investigate", "techReview", "build", "userCheck", "codeReview", "merge", "release", "done")
SIZES = ("small", "standard", "risky")
SEATS = ("lead", "investigator", "techReviewer", "developer", "userReviewer", "designReviewer", "codeReviewer",
         "verifier")
SEAT_OF = {"intake": "lead", "investigate": "investigator", "techReview": "techReviewer", "build": "developer",
           "userCheck": "userReviewer", "codeReview": "codeReviewer", "merge": "jay", "release": "verifier",
           "done": "lead"}
# Each seat is a pipeline role (pipeline.ROLE_NAMES); an agent takes a seat with `pipeline_cli role KEY --role R`.
ROLE_OF = {"lead": "coordinator", "investigator": "planner", "techReviewer": "tech-reviewer",
           "developer": "implementer", "userReviewer": "user-reviewer", "designReviewer": "design-reviewer",
           "codeReviewer": "reviewer", "verifier": "verifier"}
SEAT_OF_ROLE = {r: s for s, r in ROLE_OF.items()}
REVIEW_STAGES = ("techReview", "userCheck", "codeReview")
WORK_STAGES = ("investigate", "techReview", "build", "userCheck", "codeReview")     # stages 2-6: these go stale
STALE_AFTER = 48 * 3600
MAX_CRITERIA = 20
MAX_REQUIREMENTS = 20
STALE_KIND = "pipeline.flow_stale"
LEGACY_ROUTE = ("intake", "investigate", "build", "codeReview", "merge", "release", "done")
CLOSED = ("DONE", "DENIED", "CANCELLED")


def _now():
    return time.time()


def effective_size(size, pol):
    """The size the route uses. A ticket whose labels/flags/type open the plan gate (policy().plan == "owner") is
    risky whatever was typed; a ticket nobody sized reads as standard."""
    if pol.get("plan") == "owner":
        return "risky"
    return size if size in SIZES else "standard"


def shown_size(size, pol):
    """`size` / `flow.size` as the API returns them: null while nobody has sized the ticket (the UI says "Not sized"),
    except that a ticket the policy makes risky always says so."""
    if pol.get("plan") == "owner":
        return "risky"
    return size if size in SIZES else None


def route(size, pol, head=None):
    """The stages this ticket goes through, in order. `size` is the stored size (None = not sized). `head` is the PR
    head the caller is deciding for (approval, readiness, merge); a surface read at another head never exempts it."""
    if size not in SIZES:       # not sized: today's steps (a risky-by-policy ticket still has its plan gate)
        return LEGACY_ROUTE
    eff = effective_size(size, pol)
    if eff == "small":
        check = bool(pol.get("ui")) or surface_owed(pol.get("surface"), head)
        out = ["intake", "build"] + (["userCheck"] if check else []) + ["codeReview", "merge", "release", "done"]
        return tuple(out)
    return STAGES


# CC-112: a label (docs, tests, chore) says nothing about what a PR changes, so a small ticket is exempt from the user
# check only when ccd has read the PR's complete changed-file list at the head being decided and every file is a doc,
# a test, or server code that shows nothing to a person. A missing, partial or older-head list, a rename or copy (the
# old path is unknown), a served file and any other file owe the check. Cheaper to over-ask a person than to merge an
# unseen change to the app.
DOC_FILES = re.compile(r"\.(md|rst)$", re.IGNORECASE)
DOC_DIRS = re.compile(r"^docs?/", re.IGNORECASE)
# Prose only: a script or page under docs/ (docs/cli.py, docs/serve.sh) is code, not a doc.
DOC_PROSE = re.compile(r"\.(md|rst|txt|adoc)$", re.IGNORECASE)
# Files a browser is served as-is, even when they sit in a tests directory or are named like a test.
SERVED_PATHS = re.compile(r"(^|/)(public|static|templates)/", re.IGNORECASE)
# Server code: a .py file directly in server/, server/ccd/ or server/scripts/. It owes no screen check unless USER_VISIBLE
# names it. Repo scripts outside server/ are not matched here and owe the check.
SERVER_CODE = re.compile(r"^server/(ccd|scripts)/[^/]+\.py$|^server/[^/]+\.py$", re.IGNORECASE)
# Each module writes text a person reads outside the web screens: notify (Slack and ntfy posts), leadchat (Messages
# replies), releasemail (release emails), chat (the Messages thread the screens show), hq (HQ data a screen renders),
# daemon (posts to Messages through chat.add), autodeploy (posts the release-record notice through chat.add), budgets
# (the budget alert text posted to Messages), release_check (the "Release check FAILED" message posted to Messages),
# pipeline (the deploy-plan DM text; any change to pipeline.py therefore owes a user check). api.py is
# not listed: its JSON is read only by web/**, which already owes the check, and a change to api.py alone shows no text.
USER_VISIBLE = re.compile(r"^server/ccd/(notify|leadchat|releasemail|chat|hq|daemon|autodeploy|budgets|release_check|pipeline)\.py$",
                          re.IGNORECASE)
# Test files for the exemption: a test directory or a test suffix. A bare test_*.py is not enough (server/ccd/test_mode.py
# is a server module).
# CC-186: build-image files by file name at any depth (Dockerfile, Dockerfile.prod, app.Dockerfile, .dockerignore).
BUILD_FILES = re.compile(r"(^|/)(Dockerfile(\.[\w.-]+)?|[\w.-]+\.Dockerfile|\.dockerignore)$")
SURFACE_TESTS = re.compile(r"^(tests?/.*|.*/tests?/.*|.*/e2e/.*|.*\.(test|spec)\.[jt]sx?|.*_test\.(py|go))$")


def surface_read(pr):
    """What ccd read of one PR's changed files, to store with the ticket: {head, ref, owed, why}. `owed` is False only
    for a complete list of docs, tests and server code outside the user-visible list at that head."""
    pr = pr or {}
    head, files = pr.get("head"), pr.get("files")
    rec = {"head": head, "ref": pr.get("ref"), "owed": True}
    if not head:
        return None
    if not isinstance(files, list) or not files or pr.get("filesComplete") is not True:
        rec["why"] = "ccd has not read a complete list of the PR's changed files at this head"
        rec["unread"] = True
        return rec
    for x in files:
        path, change = (x.get("path"), x.get("changeType")) if isinstance(x, dict) else (x, None)
        if not isinstance(path, str) or not path:
            rec["why"] = "a changed file has no readable path"
            return rec
        if change in ("RENAMED", "COPIED"):
            rec["why"] = f"{path} was renamed or copied and its old path is unknown"
            return rec
        # A served file is UI before any test or doc rule (web/app/public/tests/banner.png, public/live.test.js).
        if SERVED_PATHS.search(path):
            rec["why"] = f"{path} is served to people"
            return rec
        if SURFACE_TESTS.match(path):
            continue
        # CC-186: a Dockerfile or .dockerignore changes how the image is built, not a screen, so it owes no 1280/375
        # PNGs unless the ticket says ui=true (pol["ui"] still forces the check in route()). A UI path named like a
        # build file (web/app/src/Dockerfile.tsx, frontend/Dockerfile.js) is still UI and still owes it (security FAIL).
        if BUILD_FILES.search(path) and not UI_PATHS.search(path):
            continue
        # A .md under web/ is content, not a doc; under docs/ only prose counts, not a script or a page.
        if not UI_PATHS.search(path) and (DOC_FILES.search(path) or (DOC_DIRS.match(path) and DOC_PROSE.search(path))):
            continue
        # Server code that writes nothing a person reads owes no screen check: it needs its functional tests and an
        # independent review. Output a person reads is declared in USER_VISIBLE.
        if SERVER_CODE.match(path) and not USER_VISIBLE.search(path):
            continue
        if USER_VISIBLE.search(path):
            rec["why"] = f"{path} writes text a person reads (a declared user-visible server module)"
            return rec
        rec["why"] = f"{path} is not a doc or a test"
        return rec
    rec["owed"] = False
    rec["why"] = "every changed file is a doc, a test or server code that shows nothing to a person"
    return rec


def surface_owed(surface, head=None):
    """True when the stored surface read does not exempt the PR at `head`. No record, a malformed one, an `owed` that
    is not exactly False, or a read for another head all owe the check."""
    if not isinstance(surface, dict) or surface.get("owed") is not False or not surface.get("head"):
        return True
    return head is not None and surface.get("head") != head


def scope_parts(f):
    """(criteria digest, requirements digest) of what a user check looked at. Ids and texts only, sorted: marks,
    order and who edited them are not scope, so a mark or a reorder never costs a ticket its check (CC-116)."""
    f = f or {}
    crit = sorted([str(c.get("id")), str(c.get("text"))] for c in (f.get("criteria") or []) if isinstance(c, dict))
    reqs = sorted(str(r) for r in (f.get("requirements") or []))
    h = lambda v: hashlib.sha256(json.dumps(v, ensure_ascii=True).encode()).hexdigest()  # noqa: E731
    return h(crit), h(reqs)


def scope_digest(f):
    return hashlib.sha256("".join(scope_parts(f)).encode()).hexdigest()


# One sentence per refusal code of user_check_owed, for the 409s and the merge reasons.
OWED = {
    "none": "the user check has not passed",
    "head": "the user check was for another commit",
    "pin": "the user check was not on the pinned PR",
    "scope": "the criteria, requirements or size changed after the user check",
    "criteria": "the user check did not mark every criterion",
    # CC-104: a check counts only with proof files ccd opened and an observation per criterion, kept apart.
    "proof": "the user check has no proof files ccd opened at the reviewed head",
    "observations": "the user check has no distinct observation for every criterion",
}

# CC-104 c7: what makes a change something a person sees. Tests are not UI; any rename or copy is (a moved file can
# hide a UI change from a path check, review 2). Unknown metadata never lowers the requirement.
UI_PATHS = re.compile(r"(^|/)(web|static|public|templates|frontend|ui)/|\.(tsx|jsx|ts|js|mjs|cjs|css|scss|sass|less|"
                      r"html?|svg|vue|svelte)$", re.IGNORECASE)
TEST_PATHS = re.compile(r"^(tests?/.*|.*/tests?/.*|.*/e2e/.*|.*\.(test|spec)\.[jt]sx?|.*_test\.(py|go)|test_[^/]*\.py"
                        r"|.*/test_[^/]*\.py)$")


def norm_seen(text):
    """An observation with case, spacing and punctuation folded, so two criteria cannot share one sentence."""
    return re.sub(r"[\W_]+", " ", str(text or "").casefold()).strip()


def ui_change(pr, head):
    """True when the PR's files at `head` show UI work, False when they show none, None when ccd cannot tell (no list,
    the list is for another head, or it is cut short): then no lower proof requirement may be assumed."""
    pr = pr or {}
    files = pr.get("files")
    if pr.get("head") != head or not isinstance(files, list) or not files or pr.get("filesComplete") is not True:
        return None
    for x in files:
        path, change = (x.get("path"), x.get("changeType")) if isinstance(x, dict) else (x, None)
        if not isinstance(path, str):
            return None
        if change in ("RENAMED", "COPIED"):
            return True
        # CC-112 round 4: a served file is UI even under a tests path (web/app/public/tests/banner.png), the same
        # precedence the owe rule uses, so a text-only proof cannot satisfy the proof rule for it.
        if SERVED_PATHS.search(path) or (UI_PATHS.search(path) and not TEST_PATHS.match(path)):
            return True
    return False


def _proof_owed(uc, ui):
    """True when the stored pass lacks proof of the shape ccd's reader produces. Only the stored record is read; the
    files are not reopened for eligibility (CC-104). `ui` is the requirement now (labels may have changed since the
    pass); the pass's own `ui` says what it was given for."""
    p = uc.get("proof")
    if not isinstance(p, list) or not p or len(p) > 10:
        return True
    for i in p:
        if not (isinstance(i, dict) and isinstance(i.get("ref"), str) and isinstance(i.get("bytes"), int)
                and i["bytes"] > 0 and isinstance(i.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", i["sha256"])
                and i.get("view") in (None, "desktop", "phone")):
            return True
    if len({i["sha256"] for i in p}) != len(p):
        return True
    if ui or uc.get("ui"):
        views = {i["view"]: i for i in p if i.get("view")}
        if set(views) != {"desktop", "phone"}:
            return True
    return False


def _observations_owed(uc, crit):
    obs = uc.get("observations")
    if not isinstance(obs, dict):
        return True
    seen = []
    for c in crit:
        n = norm_seen(obs.get(c.get("id")))
        if not n or n in seen:
            return True
        seen.append(n)
    return False


def user_check_owed(f, rt=None, head=None, pin=None, ui=None):
    """CC-116: the one place that says whether a ticket's user check counts. None = it counts (or, when `rt` is
    given, the route has no user check); else the code of the first reason it does not, in this order: none (no
    pass), head (`head` given and not the checked one; an empty head never matches), pin (`pin` given and the check
    was on another PR), scope (the criteria/requirements digest stored with the pass differs), criteria (a scoped
    pass whose criteria are not all passed at its head, or there are none).

    CC-104 adds two codes after those, for every pass: proof (no stored proof files of the shape ccd's reader writes,
    or a UI requirement without a desktop and a phone view) and observations (a scoped pass without a distinct
    observation per criterion). `ui` is the requirement now, from the caller's ticket; the pass carries the one it
    was given. A pass stored before CC-116 has no `scope` key and keeps its scope compatibility (answer 291: nothing
    is rewritten or demoted at the upgrade), but it has no proof either, so it is held here until a fresh check
    with proof; its record is untouched. A `scope` key that is present but not the current digest never counts,
    whatever it holds (null, a number)."""
    if rt is not None and "userCheck" not in rt:
        return None
    uc = (f or {}).get("userCheck")
    if not isinstance(uc, dict) or uc.get("result") != "pass":
        return "none"
    if head is not None and uc.get("head") != head:
        return "head"
    if pin and str(uc.get("pr") or "").lower() != str(pin).lower():
        return "pin"
    if "scope" in uc:
        if uc["scope"] != scope_digest(f):
            return "scope"
        crit = (f or {}).get("criteria") or []
        if not crit or any(not isinstance(c, dict) or c.get("state") != "pass" or c.get("head") != uc.get("head")
                           for c in crit):
            return "criteria"
    if _proof_owed(uc, ui):
        return "proof"
    if "scope" in uc and _observations_owed(uc, (f or {}).get("criteria") or []):
        return "observations"
    return None


def polled_head(surface, uc):
    """CC-198: the head of ccd's last poll of the check's PR, or None when that read says nothing about it (no read,
    no head, or a read of another PR). The CC-192 base-merge hold keeps a pass at the old head on purpose, so the
    stage must be judged against this head, not left to the stored pass alone."""
    if not isinstance(surface, dict) or not surface.get("head"):
        return None
    pr = (uc or {}).get("pr")
    if pr and str(surface.get("ref") or "").lower() != str(pr).lower():
        return None
    return surface["head"]


def current(t, w, f, rt, head=None):
    """The stage key the ticket is in now (or was in when it got blocked), or None for DENIED / CANCELLED.
    `head` (CC-198) is the last polled head of the PR; None keeps the answer that ignores the head."""
    st = t["status"]
    if st in ("DENIED", "CANCELLED"):
        return None
    if st == "BLOCKED":
        b = w.get("blocked") or {}
        if b.get("flowStage") in STAGES:
            return b["flowStage"]
        return {"PLAN": "techReview" if (f or {}).get("reviewDue") and "techReview" in rt else "investigate",
                "BUILD": "build", "REVIEW": "codeReview", "MERGE": "merge", "VERIFY": "release"}.get(b.get("stage"),
                                                                                                    "investigate")
    if st in ("INBOX", "PROPOSED"):
        return "intake"
    if st == "RESEARCHING":
        if "techReview" in rt and ((f or {}).get("reviewDue") or w.get("gate") == "plan"):
            return "techReview"
        return "investigate"
    if st in ("READY_TO_IMPLEMENT", "IN_PROGRESS"):
        return "build"
    if st == "IN_REVIEW":
        return "userCheck" if user_check_owed(f, rt, head=head) else "codeReview"
    return {"READY_TO_MERGE": "merge", "VERIFYING": "release", "DONE": "done"}.get(st)


def _coarse(status):
    return {"INBOX": "intake", "PROPOSED": "intake", "RESEARCHING": "investigate", "READY_TO_IMPLEMENT": "build",
            "IN_PROGRESS": "build", "IN_REVIEW": "codeReview", "READY_TO_MERGE": "merge", "VERIFYING": "release",
            "DONE": "done"}.get(status)


# ccd's own words for each step. `note` never carries agent text (that stays in plan, findings and evidence).
NOTES = {
    "intake": "Sized and sent on", "plan_review": "Plan recorded for technical review", "plan_accepted": "Plan accepted",
    "plan_gate": "Plan waits for Jay", "approved": "Technical review approved the plan",
    "plan_sent_back": "Technical review sent the plan back", "jay_plan": "Jay approved the plan",
    "started": "Implementation started", "to_review": "Pull request in review", "user_pass": "User check passed",
    "user_fail": "User check failed", "user_stale": "New commits: the user check runs again",
    "changes": "Code review asked for changes", "ready": "Code review approved; ready to merge",
    "not_ready": "Back to code review", "merged": "Merged", "done": "Closed", "blocked": "Blocked",
    "resumed": "Jay cleared the blocker", "rework": "Back to build", "replan": "Back to investigation",
    "security_owed": "Approved; held for a security sign-off at this head (protected paths changed)",
    "security_owed_risky": "Approved; held for a security sign-off at this head (risky ticket)",
    "moved": "Moved by hand", "carried": "Base merged in, PR diff unchanged: checks carried to the new head",
    "scope_changed": "Scope changed: checked and reviewed again",
}


def handoffs(events, rt, created_at=None):
    """[{at, stage, kind, from, to, by, note}] oldest first, from the ticket's events
    ([(at, actor, kind, field, from_value, to_value, data)] in id order). Also returns, per stage, when the ticket
    last entered it ({stage: at}) and who/when last moved it on ({stage: (by, at)})."""
    out, entered, left = [], {"intake": created_at}, {}
    cur = "intake"
    def _data(raw):
        try:
            d = json.loads(raw or "{}") if isinstance(raw, str) else (raw or {})
        except ValueError:
            return {}
        return d if isinstance(d, dict) else {}

    # CC-116: a "spent approval" drop (pipeline.not_ready, spent) shares its moment with the hand move that caused it.
    # It must not hide that move (the one row Jay's drag deserves), and the status row the settle itself wrote
    # (system:automation, same moment, same target) is not a second move.
    spent = [(e[0], _data(e[6])) for e in events if e[2] == "pipeline.not_ready" and _data(e[6]).get("spent")]
    spent_to = {(at, d.get("to")) for at, d in spent}
    pipeline_at = {e[0] for e in events if str(e[2]).startswith("pipeline.")
                   and not (e[2] == "pipeline.not_ready" and _data(e[6]).get("spent"))}

    def seat(stage):
        return SEAT_OF.get(stage) if stage else None

    def add(at, kind, to, by, note, frm_stage=None):
        nonlocal cur
        frm_stage = frm_stage or cur
        if kind == "advanced" and frm_stage:
            left[frm_stage] = (by, at)
        out.append({"at": at, "stage": frm_stage, "kind": kind, "from": seat(frm_stage),
                    "to": seat(to) if kind != "blocked" else None, "by": by, "note": NOTES[note]})
        if to:
            if to != frm_stage or kind in ("sentBack", "resumed"):
                entered[to] = at
            cur = to

    for at, actor, kind, field, frm, to, data in events:
        try:
            d = json.loads(data or "{}") if isinstance(data, str) else (data or {})
        except ValueError:
            d = {}
        if kind == "pipeline.intake":
            add(at, "advanced", d.get("to") or "investigate", actor, "intake")
        elif kind == "pipeline.plan" and d.get("review"):
            add(at, "advanced", "techReview", actor, "plan_review")
        elif kind == "pipeline.plan_accepted":
            add(at, "advanced", "build", actor, "plan_accepted")
        elif kind == "pipeline.plan_reviewed":
            if d.get("verdict") == "APPROVE":
                if d.get("gate"):
                    out.append({"at": at, "stage": "techReview", "kind": "advanced", "from": "techReviewer",
                                "to": "jay", "by": actor, "note": NOTES["plan_gate"]})
                    left["techReview"] = (actor, at)
                else:
                    add(at, "advanced", "build", actor, "approved")
            elif not d.get("blocked"):
                add(at, "sentBack", "investigate", actor, "plan_sent_back")
        elif kind == "pipeline.gate_opened" and d.get("gate") == "plan" and cur != "techReview":
            out.append({"at": at, "stage": cur, "kind": "advanced", "from": seat(cur), "to": "jay", "by": actor,
                        "note": NOTES["plan_gate"]})
        elif kind == "pipeline.gate_confirmed" and d.get("gate") == "plan":
            if cur in ("intake", "investigate", "techReview"):
                add(at, "advanced", "build", actor, "jay_plan")
            else:
                # CC-191 c5: a plan gate raised in build or review (CC-179) does not move the ticket: the entry
                # names the stage it is in, not "advanced to build".
                add(at, "resumed", cur, actor, "jay_plan")
        elif kind == "pipeline.gate_confirmed" and d.get("gate") == "failure":
            add(at, "resumed", cur, actor, "resumed")
        elif kind == "pipeline.started":
            out.append({"at": at, "stage": "build", "kind": "advanced", "from": "lead", "to": "developer",
                        "by": actor, "note": NOTES["started"]})
            entered["build"] = entered.get("build") or at
            cur = "build"
        elif kind == "pipeline.user_checked":
            if d.get("result") == "pass" and d.get("from") == "READY_TO_MERGE":
                # CC-161: a check passed while the ticket waits at Ready to Merge is a merge-stage event; "advanced
                # to codeReview" would end the history at code review while flow.stage says merge.
                out.append({"at": at, "stage": "merge", "kind": "advanced", "from": seat("merge"),
                            "to": seat("merge"), "by": actor, "note": NOTES["user_pass"]})
            elif d.get("result") == "pass":
                add(at, "advanced", "codeReview", actor, "user_pass", "userCheck")
            elif not d.get("blocked"):
                add(at, "sentBack", "build", actor, "user_fail", "userCheck")
        elif kind == "pipeline.user_check_stale":
            add(at, "sentBack", "userCheck", actor, "user_stale")
        elif kind == "pipeline.review_carried":
            # CC-192: the stage does not change (nothing was sent back), so the note stands at the current stage, as
            # CC-161's user pass at Ready to Merge does.
            out.append({"at": at, "stage": cur, "kind": "advanced", "from": seat(cur), "to": seat(cur), "by": actor,
                        "note": NOTES["carried"]})
        elif kind == "pipeline.review" and d.get("verdict") == "REQUEST_CHANGES" and not d.get("blocked"):
            out.append({"at": at, "stage": "codeReview", "kind": "sentBack", "from": "codeReviewer",
                        "to": "developer", "by": actor, "note": NOTES["changes"]})
        elif kind == "pipeline.ready_to_merge":
            add(at, "advanced", "merge", actor, "ready")
        elif kind == "pipeline.security_owed":
            # CC-193: the stage stays code review; this row only says why the approval has not moved it on.
            # CC-118: a risky ticket is held for its size, not only for the files it changed.
            add(at, "blocked", None, actor, "security_owed_risky" if d.get("risky") else "security_owed", "codeReview")
        elif kind == "pipeline.not_ready" and d.get("spent"):
            continue
        elif kind == "pipeline.not_ready" and d.get("scope"):
            if d.get("from") in ("IN_REVIEW", "READY_TO_MERGE"):
                add(at, "sentBack", "userCheck" if "userCheck" in rt and d.get("userCheck") else "codeReview", actor,
                    "scope_changed")
        elif kind in ("pipeline.review_stale", "pipeline.not_ready"):
            add(at, "sentBack", "userCheck" if "userCheck" in rt and d.get("userCheck") else "codeReview", actor,
                "not_ready")
        elif kind == "pipeline.merged" and cur != "release":     # the poll's status move may have said it
            add(at, "advanced", "release", actor, "merged")
        elif kind == "pipeline.done":
            add(at, "advanced", "done", actor, "done")
        elif kind == "pipeline.blocked":
            add(at, "blocked", None, actor, "blocked")
        elif kind == "pipeline.rework" and d.get("via") != "userCheck":     # a failed user check said it already
            add(at, "sentBack", "build", actor, "rework")
        elif kind == "pipeline.replan":
            add(at, "sentBack", "investigate", actor, "replan")
        elif field == "status" and kind == "status" and at not in pipeline_at \
                and not (actor == "system:automation" and (at, to) in spent_to):
            # A move nobody recorded as a pipeline step: the GitHub poll (a PR opened, merged) or Jay by hand.
            if frm == "IN_PROGRESS" and to == "IN_REVIEW":
                add(at, "advanced", "userCheck" if "userCheck" in rt else "codeReview", actor, "to_review")
            elif to == "VERIFYING" and frm in ("IN_REVIEW", "READY_TO_MERGE"):
                add(at, "advanced", "release", actor, "merged")
            elif to == "BLOCKED":
                add(at, "blocked", None, actor, "blocked")
            elif to in ("DENIED", "CANCELLED"):
                continue
            else:
                a, b = _coarse(frm), _coarse(to)
                if b is None:
                    continue
                if a is None:          # out of BLOCKED by hand
                    add(at, "resumed", b, actor, "resumed")
                elif STAGES.index(b) > STAGES.index(a):
                    add(at, "advanced", b, actor, "moved", a)
                elif STAGES.index(b) < STAGES.index(a):
                    add(at, "sentBack", b, actor, "moved", a)
    return out, entered, left


def holder(stage, roles, since):
    """Who has the ticket now: the agent that took the stage's seat after the ticket entered the stage."""
    s = SEAT_OF.get(stage)
    role = ROLE_OF.get(s)
    r = (roles or {}).get(role) if role else None
    if not isinstance(r, dict) or not r.get("at"):
        return None
    if since is not None and r["at"] < since:
        return None
    return {"seat": s, "session": r.get("session"), "since": r["at"]}


def view(t, w, f, events, pol, open_children=0, now=None):
    """The `flow` object of GET /api/tasks/{key}/work, and the `handoffs` list."""
    now = _now() if now is None else now
    f = f or {}
    # CC-112: the route for the head of the stored file read, as list_marks shows it, so the stage shown here is the one
    # user_check accepts after a new head was polled (a review head from an older commit must not decide it).
    rt = route(f.get("size"), pol)
    hs, entered, left = handoffs(events, rt, t.get("createdAt"))
    uc = f.get("userCheck")
    head = polled_head((f.get("rounds") or {}).get("surface"), uc)
    cur = current(t, w, f, rt, head)
    since = entered.get(cur) if cur else None
    if cur and since is None:
        since = t.get("createdAt")
    # CC-198: owed only because the PR moved on (a CC-192 hold keeps the old pass). The user-reviewer role was written
    # in the same op as that pass, so it must not read as holding the new head: only a seat taken after it does.
    held = cur == "userCheck" and user_check_owed(f, rt) is None and isinstance(uc, dict)
    if held and uc.get("at") is not None:
        since = max(since or 0, uc["at"])
    hold = holder(cur, w.get("roles"), since) if cur and t["status"] not in ("BLOCKED",) + CLOSED else None
    if held and hold and uc.get("at") is not None and hold["since"] <= uc["at"]:
        hold = None
    gate = w.get("gate")
    v = w.get("verification") or {}
    d = w.get("deploy") or {}
    waiting = None
    if gate or w.get("openQuestions"):
        waiting = "jay"
    elif t["status"] == "VERIFYING" and v.get("result") == "pass" and not (d.get("requestedAt") and d.get("result") != "pass"):
        waiting = "lead"    # verified: the lead writes the closing note (or children are still open)
    elif cur == "intake":
        waiting = "lead"
    elif f.get("size") not in SIZES and w.get("planState") == "proposed" and t["status"] in ("INBOX", "PROPOSED", "RESEARCHING"):
        waiting = "lead"    # CC-191: a plan is recorded on an unsized ticket; only the lead can size it
    elif cur in REVIEW_STAGES and hold is None and t["status"] != "BLOCKED":
        waiting = "reviewer"
    stages = []
    at_i = STAGES.index(cur) if cur in STAGES else -1
    roles = w.get("roles") or {}
    for i, s in enumerate(STAGES):
        seat = SEAT_OF[s]
        sess = (roles.get(ROLE_OF.get(seat)) or {}).get("session") if ROLE_OF.get(seat) else None
        if s not in rt:
            # CC-138: only a small ticket skips technical review. An unsized ticket keeps its old route but
            # owes the review (start refuses it until it has one), so it is drawn as todo, never skipped.
            state = "todo" if s == "techReview" and f.get("size") != "small" else "skipped"
        elif t["status"] == "DONE" or i < at_i:
            state = "done"
        elif i == at_i:
            state = "blocked" if t["status"] == "BLOCKED" else ("done" if s == "done" else "active")
        else:
            state = "todo"
        by, at = None, None
        if state == "done" and s in left:
            by, at = left[s]
        elif state in ("active", "blocked"):
            at = since
            if hold:
                by = hold["session"]
        stages.append({"stage": s, "state": state, "seat": seat, "by": by,
                       "session": sess if state in ("done", "active", "blocked") else None, "at": at})
    nxt = None
    if cur in rt and cur != "done":
        n = rt[rt.index(cur) + 1]
        nxt = {"stage": n, "seat": SEAT_OF[n]}
    rounds = 0
    if cur == "techReview":
        rounds = int((f.get("rounds") or {}).get("techReview") or 0)
    elif cur == "userCheck":
        rounds = int((f.get("rounds") or {}).get("userCheck") or 0)
    elif cur == "codeReview":
        rounds = int((w.get("review") or {}).get("cycles") or 0)
    idle = idle_since(events, t.get("createdAt"))
    stale = is_stale(cur, t["status"], waiting, idle, now)
    out = {"size": shown_size(f.get("size"), pol), "stage": cur, "stages": stages, "holder": hold, "next": nxt,
           "waitingOn": waiting, "rounds": rounds, "idleSince": idle, "stale": stale,
           "route": list(rt), "openChildren": open_children}
    sf = pol.get("surface")
    if isinstance(sf, dict) and sf.get("why") and "userCheck" in rt and not pol.get("ui"):
        out["userCheckWhy"] = str(sf["why"])[:200]      # CC-112: why a small ticket owes a check (or says nothing)
    return out, [{k: h[k] for k in ("at", "stage", "kind", "from", "to", "by", "note")} for h in hs]


def idle_since(events, created_at=None):
    """The time of the ticket's last pipeline step or status move (ccd's own stale mark does not count)."""
    last = created_at
    for at, _actor, kind, field, *_ in events:
        if kind == STALE_KIND:
            continue
        if str(kind).startswith("pipeline.") or field == "status":
            last = at if last is None else max(last, at)
    return last


def is_stale(stage, status, waiting, idle, now):
    """Stale: in stages 2-6, nothing recorded for 48 hours, and not waiting on Jay (his queue is not idle work)."""
    return bool(stage in WORK_STAGES and status not in ("BLOCKED",) + CLOSED and waiting != "jay"
                and idle is not None and now - idle > STALE_AFTER)
