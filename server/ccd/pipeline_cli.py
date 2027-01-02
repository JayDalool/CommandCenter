"""How a pipeline agent records a stage result in Command Center.

    python -m ccd.pipeline_cli work     SV-056
    python -m ccd.pipeline_cli plan     SV-056 --role planner  --plan-file plan.json
    python -m ccd.pipeline_cli link     SV-087 --pr JayDalool/SamVisionAI#249     (lead: pin the ticket to its one PR)
    python -m ccd.pipeline_cli parent   SV-088 --parent SV-087     (lead: set an open ticket's parent after intake)
    python -m ccd.pipeline_cli start    SV-056 --role coordinator --branch SV-056-x --worktree /srv/…/SV-056
    python -m ccd.pipeline_cli review   SV-056 --role reviewer --session <fresh reviewer session> --verdict APPROVE --head <sha> [--findings-file f.json]
    python -m ccd.pipeline_cli verify   SV-056 --role verifier --result pass --evidence "…"
    python -m ccd.pipeline_cli handoff  SV-056 --role coordinator --done … --next … [--next-owner SEAT] [--decisions …] [--blockers …]
    python -m ccd.pipeline_cli block    SV-056 --role coordinator --reason "…" [--what … --why … --action … --next-owner SEAT --impact … --technical …]
    python -m ccd.pipeline_cli role     SV-056 --role implementer --model sonnet --session sv-056
    python -m ccd.pipeline_cli finding  SV-056 --role reviewer --scope out --category perf --summary "…"
    python -m ccd.pipeline_cli ask      SV-056 --role coordinator --question "Same layout on mobile?" --question "…"
    python -m ccd.pipeline_cli ask      SV-056 --role coordinator --question "Export format?" --option CSV --option XLSX \
                                        --option Both --recommend 2 --why "clients open it in Excel"
    python -m ccd.pipeline_cli replan   SV-056 --role coordinator --reason "the answer changes the auth model"
    python -m ccd.pipeline_cli rework   SV-056 --role coordinator --reason "buttons overlap on narrow screens"
    python -m ccd.pipeline_cli evidence SV-056 --role verifier --kind screenshot --ref mobile-375.png [--note …]
    python -m ccd.pipeline_cli evidence SV-056 --role security-engineer --kind note --ref security-signoff --note "scope, findings" --session S --head <sha> --result pass|fail   # CC-167/193 sign-off
    python -m ccd.pipeline_cli writer   SV-056 --role coordinator --owner claude [--checkpoint-file cp.json]
    python -m ccd.pipeline_cli deploy-request SV-056 --role coordinator --env live --what "…" --verification "…"
    python -m ccd.pipeline_cli deploy-plan SV-056 --role coordinator --summary "…"   (a deploy Jay approved from Slack)
    python -m ccd.pipeline_cli reply    SV-056 --role coordinator --text "…"   (answer Jay's question from Slack)
    python -m ccd.pipeline_cli deployed SV-056 --role coordinator --env live --result pass --evidence "…"
    python -m ccd.pipeline_cli stale    SV-056 --role coordinator --reason "superseded by SV-071 (plans/x.md)"
    python -m ccd.pipeline_cli tasks    samvision                  the project's open tasks (the task check)
    python -m ccd.pipeline_cli pr-body  SV-056 --met c1="how it is met" [--met c2=…] [--test "what you ran"]   (prints the PR body)

The delivery flow (docs/flow/FLOW.md). Each line runs as the seat named in brackets unless --role says otherwise:

    python -m ccd.pipeline_cli intake      SV-056 --size standard --priority HIGH [--due 2026-11-20] \
                                           --criterion "Comps table shows 5 rows" [--criterion …] \
                                           [--requirement "keep the CSV export"] [--parent SV-050]            [lead]
    python -m ccd.pipeline_cli criteria    SV-056 --criterion "…" [--criterion …] [--requirement …] [--size risky]  [lead]
    python -m ccd.pipeline_cli criteria    SV-056 --priority URGENT --due 2026-11-18     (any stage while open)  [lead]
    python -m ccd.pipeline_cli plan-review SV-056 APPROVE|SEND_BACK --session <fresh> --note "…" [--blast "…" …] \
                                           [--test "…"] [--size risky] [--tier 1|2|unsure --tier-reason "…"] [tech-reviewer]
    python -m ccd.pipeline_cli user-check  SV-056 pass|fail --head <sha> --session <fresh> --note "…" \
                                           --criterion "c1=pass:what you did and saw" [--criterion c2=fail …] \
                                           --proof PATH (no screen) | --proof desktop=a-1280.png --proof phone=a-375.png
                                                                                                                [user-reviewer]
    python -m ccd.pipeline_cli close       SV-056 --note "what was done, what to know next time"             [lead]

`--proof PATH` (user-check pass or fail, CC-104, CC-203) copies your file into ccd's private evidence folder for this ticket and the
full --head, then names it to ccd, which opens it itself; a link or a name alone is not proof. A change with no screen needs just `--proof PATH`, one plain text file. UI work needs
`desktop=PATH` (1280 wide PNG) and `phone=PATH` (375 wide PNG); SamVision's two views are text files you write, first
line the full head, made-up data or counts only. Each criterion you pass needs its own `ID=pass:what you did and saw`.
This command never creates the evidence folder; ccd does at startup. CC-181: a pass or fail ccd refuses removes the files
that run copied in (unless ccd's ticket evidence names them), so the corrected file can go in under the same name; a
fail's proof is kept as a pass's is (CC-203).

`link` (CC-071) is the lead's, or Jay's: it pins the ticket to exactly one PR (owner/repo#N), the only PR that can move,
review or merge it. Use it when the PR's branch does not lead with the ticket key (SamVision's SV-118-*) or lives in
another repository on the project's list (Command Center: JayDalool/jay-dev). There is no unpin. `start` with a branch
that is not KEY-<slug> needs the pin. The actor is self-asserted.

`criteria` replaces the whole list: repeat every criterion you keep (as its text; an unchanged text keeps its state).
Intake needs a priority (URGENT, HIGH, MEDIUM or LOW) unless the ticket already has one; without --due the ticket is
due 2, 5 or 10 days from today for small, standard or risky.
    python -m ccd.pipeline_cli add      samvision --role coordinator --title "…" --note "plans/x.md:12" [--label night-finding]
    python -m ccd.pipeline_cli add      gyst --from-message 42 --title "…" --note "Summarized request"

The task check: `stale` asks Jay "Cancel it / Keep it" (only his answer cancels anything); `add` puts a
missing task in the project's Inbox.
Questions wait for Jay without ending the task session; his answers come back into the same session (or, when
no task session is running, to the project's lead in Messages).
A decision question has 2 or 3 --option values, and one of them recommended: --recommend N (1 = the first --option)
with --why "one line". Jay sees your recommendation first, plus "Something else" and "Talk it through".
A live deployment waits for Jay's approval (`deployed --env live` is refused until he gives it).

It talks to the loopback ccd (127.0.0.1:7777) with the ccd token this account already
holds, and records every write as `agent:<role>`. It cannot close an owner gate:
`confirm` needs Jay with Developer Unlock, in the UI. Prints the ticket's work state
as JSON; exit 1 with ccd's one-line reason when a step is refused.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from . import config

ROLES = ("coordinator", "planner", "implementer", "reviewer", "verifier", "tech-reviewer", "user-reviewer",
         "design-reviewer", "security-engineer")     # CC-167: sign-off only, see docs/flow/seats/security-engineer.md
# The flow's steps run as their seat when no --role is given.
OWNERS = ("lead", "investigator", "tech-reviewer", "developer", "user-reviewer", "code-reviewer", "verifier", "jay")
DEFAULT_ROLE = {"link": "coordinator", "parent": "coordinator", "intake": "coordinator", "criteria": "coordinator", "close": "coordinator",
                "plan-review": "tech-reviewer", "user-check": "user-reviewer"}


def call(method, path, body=None, actor=None, port=None, token=None):
    port = port or int(os.environ.get("CCD_PORT", "7777"))
    token = token or config.TOKEN_PATH.read_text().strip()
    headers = {"Host": f"127.0.0.1:{port}", "X-CCD-Token": token, "Content-Type": "application/json"}
    if actor:
        headers["X-CCD-Actor"] = actor
    actor_token = _actor_token()
    if actor_token:
        headers["X-CCD-Actor-Token"] = actor_token
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return 0, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return 1, json.loads(e.read() or b"{}")
        except ValueError:
            return 1, {"error": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError) as e:
        # CC-184: "transport" tells a timeout or dead socket (ccd may still commit the POST) from an HTTP refusal.
        return 1, {"error": f"Command Center is not reachable on 127.0.0.1:{port} ({getattr(e, 'reason', e)})",
                   "transport": True}


def _actor_token():
    """This caller's identity token (Phase 2, recorded only): $CCD_ACTOR_TOKEN, else the file named by
    $CCD_ACTOR_TOKEN_FILE. Missing or unreadable means none is sent; nothing is refused either way."""
    tok = os.environ.get("CCD_ACTOR_TOKEN", "").strip()
    if not tok and os.environ.get("CCD_ACTOR_TOKEN_FILE"):
        try:
            with open(os.environ["CCD_ACTOR_TOKEN_FILE"], encoding="utf-8") as f:
                tok = f.read().strip()
        except OSError:
            tok = ""
    return tok if tok and len(tok) <= 100 and tok.isascii() and tok.isprintable() else ""


def _json_file(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _evidence_root():
    try:
        return config.load().get("evidence_root") or str(config.DATA_DIR / "evidence")
    except Exception:  # noqa: BLE001 - a broken config must not stop a reviewer naming its own files
        return str(config.DATA_DIR / "evidence")


# CC-181: what the last _proofs call newly copied in, as (root, project, KEY, head, name, sha256), so main() can undo
# exactly that if ccd refuses the record.
_COPIED = []


def _proofs(p, a):
    """CC-104: copy each --proof file into ccd's evidence folder for this ticket and head, and return the plain names
    to send ([{view, ref}]). The folder is ccd's; this never creates it. Only names go over the wire: ccd opens and
    validates the bytes itself."""
    from . import evidence, registry
    prefix = a.key.partition("-")[0]
    found = registry.resolve_prefix(prefix)
    if not found:
        p.error(f"--proof: {a.key} has no registered project")
    if not a.head or not evidence.SHA_RE.fullmatch(a.head):
        p.error("--proof needs the full 40-character --head")
    if len(a.proof) > evidence.MAX_FILES:
        p.error(f"--proof: at most {evidence.MAX_FILES} files")
    out = []
    _COPIED.clear()
    root = _evidence_root()
    for raw in a.proof:
        view, sep, path = raw.partition("=")
        if not sep or view not in evidence.VIEWS:
            view, path = None, raw
        made = []
        try:
            name = evidence.copy_in(root, found[1], a.key.upper(), a.head, view, path, created=made)
        except ValueError as e:
            _undo_copies(root, found[1], a.key.upper(), a.head)
            p.error(f"--proof: {e}")
        _COPIED.extend((root, found[1], a.key.upper(), a.head, n, h) for n, h in made)
        out.append({"view": view, "ref": name})
    return out


def _undo_copies(root, project, key, head):
    for r, pr, k, h, n, sha in _COPIED:
        if (r, pr, k, h) == (root, project, key, head):
            from . import evidence
            evidence.discard(r, pr, k, h, n, sha)
    _COPIED.clear()


def _clean_refused_copies(key, refused=True):
    """CC-181: ccd refused a user-check record, so the proof files this run copied in are unreferenced and, left
    there, block a corrected file of the same name at the same head ("different bytes"). Remove each one this run
    newly created unless ccd's ticket evidence names it. When ccd cannot say (down, or a timeout after it may have
    recorded the check) keep them and print their paths: a recorded file must never be deleted.
    CC-184: only an HTTP refusal (refused=True) allows cleanup. After a POST timeout ccd may still commit, so a GET
    answering "not recorded" first proves nothing; keep the files without asking."""
    if not _COPIED:
        return
    from . import evidence
    code, out = call("GET", f"/api/tasks/{key}/work", None, None) if refused else (1, {})
    if code:
        for r, pr, k, h, n, _sha in _COPIED:
            sys.stderr.write(f"kept {os.path.join(r, pr, k, h, n)}: ccd could not say whether it recorded the "
                             f"check\n")
    else:
        recorded = {e.get("ref") for e in out.get("evidence") or [] if isinstance(e, dict)}
        for r, pr, k, h, n, sha in _COPIED:
            if f"{h}/{n}" not in recorded:
                evidence.discard(r, pr, k, h, n, sha)
    _COPIED.clear()


def _questions(p, a):
    """--question …, or ONE --question with its --option list and an optional --recommend N --why …"""
    qs = a.question or []
    if not a.option:
        if a.recommend is not None:
            p.error("--recommend needs --option values")
        return qs
    if len(qs) != 1:
        p.error("--option belongs to exactly one --question (use --questions-file for several)")
    q = {"text": qs[0], "kind": "choice", "options": a.option}
    if a.recommend is not None:
        if not 1 <= a.recommend <= len(a.option):
            p.error(f"--recommend is 1–{len(a.option)}")
        q.update(recommended=a.recommend - 1, why=a.why)
    return [q]


_PR_BODY = {}   # set by build() for pr-body: main() renders the fetched ticket with it


def render_pr_body(work, met, tests):
    """CC-195: AGENTS.md wants every acceptance criterion and how it is met in the PR body. Built from the ticket's own
    criteria so the list cannot drift from what the checks mark; a criterion with no --met note is refused (None, missing
    ids) so the body never ships a criterion unexplained. Read-only: no gate or ticket field changes."""
    crit = work.get("criteria") or []
    missing = [c["id"] for c in crit if not (met.get(c["id"]) or "").strip()]
    if missing:
        return None, missing
    lines = [f"## Acceptance criteria ({work.get('key')})", ""]
    lines += [f"- **{c['id']}** {c['text']}\n  - How met: {met[c['id']].strip()}" for c in crit]
    if tests:
        lines += ["", "## Tests run", ""] + [f"- {t}" for t in tests]
    return "\n".join(lines) + "\n", []


def build(argv):
    # CC-181 review: a successful run leaves its copies listed; a later refused record with no --proof in the same
    # process must not see them and discard files a recorded check may use.
    _COPIED.clear()
    p = argparse.ArgumentParser(prog="ccd.pipeline_cli", description="Record a ticket pipeline step in Command Center.")
    p.add_argument("op", choices=("work", "plan", "start", "review", "verify", "handoff", "block", "role", "finding",
                                  "ask", "replan", "rework", "evidence", "writer", "deploy-request", "deployed", "stale",
                                  "tasks", "add", "intake", "criteria", "plan-review", "user-check", "close",
                                  "deploy-plan", "reply", "link", "parent", "ui-review", "pr-body"))
    p.add_argument("key")
    p.add_argument("decision", nargs="?", help="plan-review: APPROVE or SEND_BACK; user-check: pass or fail; ui-review: on or off")
    p.add_argument("--role", choices=ROLES)
    p.add_argument("--model")
    p.add_argument("--session")
    p.add_argument("--plan-file")
    p.add_argument("--branch")
    p.add_argument("--pr", help="link, handoff: the ticket's PR as owner/repo#N (handoff: your own repo, needs --head)")
    p.add_argument("--worktree")
    p.add_argument("--verdict", choices=("APPROVE", "REQUEST_CHANGES", "SEND_BACK"))
    p.add_argument("--head", help="handoff, review, user-check: the full PR head SHA; a handoff head that is not the linked PR head is refused (CC-178)")
    p.add_argument("--findings-file")
    p.add_argument("--result", choices=("pass", "fail"))
    p.add_argument("--evidence")
    for f in ("done", "decisions", "next", "blockers", "reason", "summary", "category", "text"):
        p.add_argument(f"--{f}")
    p.add_argument("--question", action="append")
    p.add_argument("--questions-file")
    p.add_argument("--option", action="append", help="an option for the one --question (2–8)")
    p.add_argument("--recommend", type=int, help="which --option you recommend, 1 = the first")
    p.add_argument("--kind")
    p.add_argument("--ref")
    p.add_argument("--note")
    p.add_argument("--stage")
    p.add_argument("--owner", choices=("claude", "codex", "jay", "none"))
    p.add_argument("--next-owner", choices=OWNERS,
                   help="block/handoff: the seat that takes the next step (a blocked ticket needs this and its next step)")
    p.add_argument("--checkpoint-file")
    p.add_argument("--env", choices=("live", "preview", "dev"))
    p.add_argument("--what")
    p.add_argument("--verification")
    for f in ("why", "action", "impact", "technical"):
        p.add_argument(f"--{f}")
    p.add_argument("--title")
    p.add_argument("--from-message", type=int, metavar="ID", help="add: file a Jay Slack or Messages request")
    p.add_argument("--label", choices=("task-check", "night-finding", "ui-finding"), default="task-check")
    p.add_argument("--scope", choices=("in", "out"), default="in")
    p.add_argument("--source", choices=("review", "owner", "verifier"), default="review")
    p.add_argument("--size", choices=("small", "standard", "risky"))
    p.add_argument("--priority", choices=("URGENT", "HIGH", "MEDIUM", "LOW"), type=str.upper,
                   help="intake (required unless the ticket has one) and criteria")
    p.add_argument("--due", help="intake and criteria: YYYY-MM-DD (intake without it: 2/5/10 days by size)")
    p.add_argument("--criterion", action="append",
                   help="intake/criteria: a criterion's text; user-check: ID=pass|fail[:what you did and saw]")
    p.add_argument("--proof", action="append",
                   help="user-check pass or fail: a file showing the change at --head. No screen: PATH (one plain text file). "
                        "Screen: desktop=PNG and phone=PNG (repeatable)")
    p.add_argument("--requirement", action="append")
    p.add_argument("--parent")
    p.add_argument("--blast", action="append")
    p.add_argument("--tier", choices=("1", "2", "unsure"), help="plan-review on GYST and Command Center: the approval tier")
    p.add_argument("--tier-reason", help="plan-review: why this tier (required for Tier 1)")
    p.add_argument("--test", action="append", help="plan-review: a required test; pr-body: a test you ran")
    p.add_argument("--met", action="append", metavar="ID=TEXT", help="pr-body: how criterion ID is met")
    a = p.parse_args(argv)
    _PR_BODY.clear()
    if a.op == "parent" and not a.parent:
        p.error("parent needs --parent KEY")
    if a.decision is not None and a.op not in ("plan-review", "user-check", "ui-review"):
        p.error(f"unexpected argument {a.decision}")
    if not a.role:
        a.role = DEFAULT_ROLE.get(a.op)
    key = urllib.parse.quote(a.key, safe="")
    from_message = a.from_message is not None
    if from_message and a.op != "add":
        p.error("--from-message is only for add")
    if a.op == "ui-review" and a.decision not in ("on", "off"):
        p.error("ui-review needs on or off")
    if a.op not in ("work", "tasks", "pr-body") and not a.role and not from_message:
        p.error("--role is required: every write is recorded as agent:<role>")
    # CC-234 c1: these three are written under the writer's own seat session; refuse here, before any request, with the
    # fix, so an agent on an old skill sees it at once.
    if a.op in ("handoff", "role", "verify") and not (a.session or "").strip():
        p.error(f"{a.op} needs --session S, your own seat session: record your seat first "
                f"(role {a.key} --role <your seat> --session S)")
    meta = {k: v for k, v in (("model", a.model), ("session", a.session)) if v}
    body = {
        "plan": lambda: {"plan": _json_file(a.plan_file) if a.plan_file else None, **meta},
        "start": lambda: {"branch": a.branch, "worktree": a.worktree, **meta},
        "link": lambda: {"pr": a.pr},
        "parent": lambda: {"parent": a.parent},
        "review": lambda: {"verdict": a.verdict, "head": a.head,
                           "findings": _json_file(a.findings_file) if a.findings_file else [], **meta},
        "verify": lambda: {"result": a.result, "evidence": a.evidence, **meta},
        "handoff": lambda: {**{k: getattr(a, k) for k in ("done", "decisions", "next", "blockers") if getattr(a, k)},
                            **({"owner": a.next_owner} if a.next_owner else {}),
                            **({"head": a.head} if a.head else {}),
                            **({"pr": a.pr} if a.pr else {}), **meta},
        "block": lambda: {"reason": a.reason, **{k: getattr(a, k) for k in ("what", "why", "action", "impact", "technical")
                                                   if getattr(a, k)},
                          **({"owner": a.next_owner} if a.next_owner else {})},
        "role": lambda: {"role": a.role, **meta},
        "finding": lambda: {"finding": {"scope": a.scope, "category": a.category, "summary": a.summary},
                            "source": a.source},
        "ask": lambda: {"questions": _json_file(a.questions_file) if a.questions_file else _questions(p, a)},
        "replan": lambda: {"reason": a.reason},
        "rework": lambda: {"reason": a.reason},
        "evidence": lambda: {"kind": a.kind, "ref": a.ref, "note": a.note, **({"stage": a.stage} if a.stage else {}),
                             # CC-193: a security sign-off counts for the head it names, with an explicit result.
                             **({"head": a.head} if a.head else {}), **({"result": a.result} if a.result else {}),
                             **meta},
        "writer": lambda: {"owner": a.owner, "checkpoint": _json_file(a.checkpoint_file) if a.checkpoint_file else None},
        "deploy-request": lambda: {"env": a.env, "what": a.what, "verification": a.verification},
        "deployed": lambda: {"env": a.env, "result": a.result, "evidence": a.evidence},
        "deploy-plan": lambda: {"summary": a.summary},
        "reply": lambda: {"text": a.text},
        "stale": lambda: {"reason": a.reason},
        "ui-review": lambda: {"value": a.decision, **meta},
        "intake": lambda: {"size": a.size, "criteria": a.criterion or [], "requirements": a.requirement or [],
                           **({"parent": a.parent} if a.parent else {}),
                           **{k: v for k, v in (("priority", a.priority), ("due", a.due)) if v}},
        "criteria": lambda: {k: v for k, v in (("criteria", a.criterion), ("requirements", a.requirement),
                                               ("size", a.size), ("priority", a.priority), ("due", a.due))
                             if v is not None},
        "plan-review": lambda: {"verdict": a.decision or a.verdict, "note": a.note,
                                # CC-055: --blast repeats; the ticket keeps one text, so a single value is unchanged.
                                "blast": "; ".join(a.blast) if a.blast else None,
                                "tests": a.test or [], **({"size": a.size} if a.size else {}),
                                **{k: v for k, v in (("tier", a.tier), ("tierReason", a.tier_reason)) if v}, **meta},
        "user-check": lambda: {"result": a.decision or a.result, "head": a.head, "note": a.note,
                               "criteria": a.criterion or [], **meta,
                               **({"proof": _proofs(p, a)}
                                  # CC-203 (QA report): a fail keeps its proof too (CC-181 dropped it because ccd
                                  # ignored it then); a refused record's copies are still cleaned up, as for a pass.
                                  if a.proof else {})},
        "close": lambda: {"note": a.note},
    }
    if a.op == "work":
        return "GET", f"/api/tasks/{key}/work", None, None
    if a.op == "pr-body":
        met = dict(m.split("=", 1) for m in (a.met or []) if "=" in m)
        _PR_BODY.update(met=met, tests=a.test or [])
        return "GET", f"/api/tasks/{key}/work", None, None
    if a.op == "tasks":
        return "GET", f"/api/tasks?project={key}", None, None
    if a.op == "add":
        if not a.title:
            p.error("--title is required")
        if from_message:
            project = a.key.lower()
            if a.from_message <= 0:
                p.error("--from-message must be a positive message ID")
            return "POST", "/api/tasks", {"project": project, "title": a.title, "description": a.note or "",
                                          "fromMessage": a.from_message}, f"agent:lead-{project}"
        by = {"night-finding": "the night shift", "ui-finding": "a UI test run"}.get(a.label, "the task check")
        desc = f"Added by {by}. Evidence / source: {a.note}" if a.note else f"Added by {by}."
        return "POST", "/api/tasks", {"project": a.key, "title": a.title, "description": desc,
                                      "labels": [a.label]}, f"agent:{a.role}"
    return "POST", f"/api/tasks/{key}/work/{a.op}", body[a.op](), f"agent:{a.role}"


def main(argv=None):
    method, path, body, actor = build(sys.argv[1:] if argv is None else argv)
    code, out = call(method, path, body, actor)
    if code:
        if path.endswith("/work/user-check"):
            _clean_refused_copies(path.split("/")[3], refused=not out.get("transport"))
        sys.stderr.write(f"refused: {out.get('error') or out}\n")
        return 1
    if method == "GET" and path.startswith("/api/tasks?"):   # tasks: one line per open ticket
        project = urllib.parse.parse_qs(path.split("?", 1)[1]).get("project", [""])[0]
        why = (out.get("paused") or {}).get(project)
        if why:
            print(f"PAUSED: {why}. Do no work on this project: no planning, coding, reviews or merges.")
            return 0
        for t in sorted(out.get("tickets") or [], key=lambda t: t.get("number") or 0):
            if t.get("status") not in ("DONE", "DENIED", "CANCELLED"):
                # CC-076: a blocked ticket with no next step and owner is marked in every project, work mode or not.
                print(f"{t['key']}\t{t['status']}\t{t['title']}" + ("\tTRIAGE TODAY" if t.get("needsTriage") else "")
                      + ("\tNOT SIZED" if _not_sized(t) else ""))
        return 0
    if _PR_BODY:
        text, missing = render_pr_body(out, _PR_BODY["met"], _PR_BODY["tests"])
        if text is None:
            sys.stderr.write(f"refused: pr-body needs --met ID=text for: {', '.join(missing)}\n")
            return 1
        sys.stdout.write(text)
        return 0
    print(json.dumps(out, indent=2))
    return 0


def _not_sized(t):
    """CC-138: an open row nobody sized. A policy-risky unsized row shows size 'risky' on the legacy route (no
    techReview), so size None alone would miss it. Rows without a size key print as before."""
    if "size" not in t:
        return False
    return t["size"] is None or (t["size"] != "small" and "techReview" not in (t.get("route") or []))


if __name__ == "__main__":
    sys.exit(main())
