"""The daemon: caches every source, derives one state, publishes what changed.

    herdr  events.subscribe (push) + session.snapshot (bootstrap, every
           reconnect, and every `reconcile_seconds`)        → agents
    gh     one GraphQL call per repo, every `github_seconds` → PRs, tasks, CI
    git    unpushed branches + worktrees, every `git_seconds`
    host   /proc + docker ps + disk, every `host_seconds`; OOM every 10 min

Every source keeps its last good value. A failing source marks itself in
`sources` and in /api/health, and never blanks what it supplied before.

ccd owns no agent. If it stops, nothing in herdr notices; when it starts, it
rebuilds everything from session.snapshot, GitHub and its own SQLite log, and
emits events for whatever changed while it was down.
"""
import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from . import __version__, autonomy, basemerge, coordid, coordinators, github, ledger, merge_policy, model, profiles, registry, sources
from . import chat as chat_mod
from . import flow as flow_mod
from . import chat as chat_mod
from . import release as release_mod
from . import receipts as receipts_mod
from . import autorelease as autorelease_mod
from . import releasemail
from . import pipeline as pipeline_mod
from . import workers as workers_mod
from . import inbox as inbox_mod
from . import audit as audit_mod
from . import autodeploy as autodeploy_mod
from . import identity as identity_mod
from . import nodekeys as nodekeys_mod
from . import broker as broker_mod
from . import meter as meter_mod
from . import budgets as budgets_mod
from . import onboarding as onboarding_mod
from . import herdr as herdr_mod
from . import importer
from .hq import HqDaemon
from .leadchat import LeadChat
# A ticket key in an /api/tasks path, in any case (tasks._id_of upper-cases it), for the shadow identity record.
TICKET_PATH_RE = re.compile(r"/api/tasks/([A-Za-z][A-Za-z0-9-]{0,20}-\d{1,6})(?:/|$)")
# CC-085 (answer 457): the weekly list's link address is printed once; past this length it is left out. Worst case a line
# is 86 characters, so 150 lines (12,900) plus line 1 and a 1,000-character address stay under chat's 16,000.
BASE_SHOWN_MAX = 1000
from . import nightshift as nightshift_mod
from . import workmode as workmode_mod
from . import leadreset as leadreset_mod
from . import uitests as uitests_mod
from . import records as records_mod
from . import tasks as tasks_mod
from . import worktree_cleanup
from . import config as config_mod
from .config import AUTO_MERGE_STOP, STATE_DIR, public_project

log = logging.getLogger("ccd")

STRUCTURAL_EVENTS = {t.replace(".", "_") for t in herdr_mod.STRUCTURAL}
DISPATCH_VERBS = ("plan", "implement", "review", "verify", "continue", "stop")
# A legacy board ID (INDEX.md row, issue title) or a GitHub issue number. The
# prefixes come from the project registry, never from a literal list here.
TASK_ID_RE = re.compile(rf"^(?:{registry.board_id_pattern()}-\d{{1,5}}|#\d{{1,6}})$")
# A ticket key from tasks.db (CC-012, GYST-021) is also a valid dispatch target,
# but only when that ticket exists; the shape alone is not enough.
TICKET_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,5}-\d{1,6}$")
# Automatic ticket transitions. Each has one deterministic trigger; nothing is inferred.
REQUEST_PROJECTS = frozenset(("gyst", "commandcenter"))
CREATE_FIELDS = {"description", "status", "priority", "type", "assignee", "agentRole", "parent", "branch", "labels",
                 "flags", "dueAt", "estimate"} | set(tasks_mod.FLAGS)
# CC-183: no "implement" entry; a ticket reaches IN_PROGRESS only through start, never by dispatch.
DISPATCH_TRANSITIONS = {"plan": (("INBOX", "PROPOSED"), "RESEARCHING")}
ANSWER_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,2000}$")
NOTE_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,500}$")
# The dispatch skill's message, verbatim apart from the filled-in fields.
DISPATCH_TEMPLATE = (
    "Dispatch from Jay via command-center: {verb} {task}.\n"
    "Plan: {plan}.\n"
    "Jay said: \"{note}\"\n"
    "Not authorized by this message: merge, deploy, production, --apply, secrets, rule changes. Ask Jay in your pane.\n"
    "Need a visible lane? Message command-center: \"lane <task> <plan or prompt file>\".\n"
    "Report each stage change to command-center in one line: <task> <stage> <PR/issue> <Jay action>."
)
# The task check (Jay: "make sure the tasks in Command Center are the actual tasks left"). A fixed message to
# the project's coordinator; only the project key, the counts and the ticket list are filled in.
TASK_CHECK_TEMPLATE = (
    "Task check from Jay via command-center: {project}.\n"
    "We have been through a lot of design changes. Jay wants {project}'s task list in Command Center to be exactly "
    "the work that is left — no stale tasks, nothing missing. Check every open task below against the repo as it is "
    "now: the code, plans/, docs/ and every .md file that holds or used to hold tasks (INDEX.md, TODO, backlog, plan "
    "files). See them all with: python -m ccd.pipeline_cli tasks {project}\n"
    "1. A task that is done already, superseded by a later design, a duplicate or no longer wanted: propose it as "
    "stale (Jay decides Cancel or Keep; never cancel, close or edit a task yourself):\n"
    "   python -m ccd.pipeline_cli stale <KEY> --role coordinator --reason \"<why, naming the file or task that replaces it>\"\n"
    "2. Work still needed that is listed in a .md file but has no task here: add it (it lands in the Inbox):\n"
    "   python -m ccd.pipeline_cli add {project} --role coordinator --title \"…\" --note \"<source file:line>\"\n"
    "3. A task you cannot judge: ask Jay one clear question on it:\n"
    "   python -m ccd.pipeline_cli ask <KEY> --role coordinator --question \"…\" "
    "[--option A --option B --recommend 1 --why \"…\"]\n"
    "Copy no licensed data, records, addresses or secrets into a task, reason or question.\n"
    "This check changes no code: do not plan, start or implement anything, and do not edit, move or delete files.\n"
    "Not authorized by this message: merge, deploy, production, --apply, secrets, rule changes.\n"
    "A task waits for Jay only while it, or a task it is blocked by, has an open question or decision for him.\n"
    "When done, report in one line: {project} task check: <n> stale proposed, <n> added, <n> questions.\n"
    "Open tasks now ({n}):\n{tasks}"
)
# Go Live: Jay's one press to get a project's merged batch ready to deploy. ccd runs nothing itself and the message
# authorizes no deploy: the coordinator PREPARES (runbook steps, checks, rollback plan) and waits; Jay confirms the
# deploy himself in the coordinator's pane. A Command Center message never authorizes a deploy.
GO_LIVE_TEMPLATE = (
    "Go Live from Jay via command-center: PREPARE the deploy of {project}. Do not deploy yet.\n"
    "Jay pressed Go Live after reading the morning report. That press approved the live-deploy gate on: {approved}. "
    "It does not start a deploy: Jay will confirm the deploy himself in this pane once he has read your preparation.\n"
    "Prepare by this repository's deploy runbook (docs/deployment.md, or the runbook AGENTS.md / CLAUDE.md names). If "
    "the repository has no deploy runbook, stop and tell Jay; do not improvise one.\n"
    "1. Read the release candidate (the newest report in ~/command-center/night-shift/{project}/, or the PRs merged "
    "since the last deploy) and note the version live now: that is the rollback target.\n"
    "2. Write down, in order: the runbook steps you would run, any migrations (say if there are none), the "
    "pre-deploy checks (run the ones that touch nothing in production), the post-deploy checks and every TEST AFTER "
    "DEPLOY step, and the rollback plan with the failure that triggers it.\n"
    "3. Save it to ~/command-center/deploys/{project}/<YYYY-MM-DD-HHMM>-plan.md and summarise it here in at most "
    "10 lines.\n"
    "4. Then stop and wait for Jay. Not authorized by this message: deploying, running migrations, restarting "
    "services, merging, force-push, changing secrets or infrastructure config, any other project. Only after Jay "
    "confirms the deploy in this pane: deploy by the runbook, run its checks, roll back by the runbook right away if "
    "one fails, EXCEPT when the runbook says its release check only alerts and rollback waits for Jay (Command Center's "
    "scripts/go-live.sh does, CC-063): then never roll back yourself; on exit 0 record each ticket pass, on exit 3 record "
    "it fail, on any other non-zero exit (1, 2, 5) record nothing, and wait for Jay, who has the alert and the runbook "
    "link. Otherwise record each ticket ({approved}): python -m ccd.pipeline_cli deployed <KEY> --role coordinator "
    "--env live --result pass|fail --evidence \"…\" (it is refused if the approval did not go through: tell Jay).\n"
    "Report in one line when the preparation is ready: {project} go-live plan ready — <commit> — <checks> — "
    "<rollback target>."
)

# CC-128 review (P2): with the policy on, ccd records the CommandCenter tickets itself after the restart; a coordinator
# who records them first leaves the policy provenance out of the record.
GO_LIVE_AUTO_NOTE = (
    "\nAUTOMATIC RECORDS ARE ON for this project (Jay's standing policy): after the release check, ccd records each "
    "carried ticket's deployed result itself and tells you in one note. So on exit 0 or 3 do NOT record tickets "
    "yourself; wait for that note. Only if the note says ccd refused or recorded nothing for a ticket, or no note "
    "arrives within 15 minutes of the restart, record it by hand as above."
)

# CC-128 review (P1): one random launch ID per accepted Go Live press, so ccd can tell which launch this press was for.
# It is not a secret and not a permission: the sentence that Jay confirms the deploy in the pane stays in the text above.
GO_LIVE_LAUNCH_NOTE = (
    "\nLAUNCH ID for this press: {launch}. It is one-time, not a secret, and not a permission to deploy: Jay still "
    "confirms the deploy in this pane. Only after he has, pass it to the go-live command: scripts/go-live.sh "
    "--launch-id {launch} (with the options the runbook gives), on the real run only, never with --dry-run. ccd "
    "uses it once, within one hour, to match that release to this press; without it ccd records nothing "
    "automatically."
)

# The per-ticket deploy gate (GateCard "Approve live deploy", WorkPanel "Approve deploy"): the same rule as Go Live.
# The approval is a real live-deploy approval, but the message only asks Claude to PREPARE; Jay confirms the deploy
# in the task pane. Nothing in ccd enforces that wait: it rests on this text.
GATE_DEPLOY_TEMPLATE = (
    "Jay approved the live-deploy gate of {key} in Command Center: PREPARE its deploy. Do not deploy yet.\n"
    "Use this repository's deploy runbook (docs/deployment.md, or the runbook AGENTS.md / CLAUDE.md names). If there "
    "is none, stop and tell Jay. Write, in 10 lines or fewer: the steps, the migrations (or none), the pre-deploy "
    "checks that touch nothing in production, the post-deploy checks, and the rollback plan (the version live now "
    "and what failure triggers a rollback).\n"
    "Then stop and wait for Jay to confirm the deploy in this pane. Only after he confirms: deploy, verify it live, "
    "roll back if a check fails, and record it: python -m ccd.pipeline_cli deployed {key} --role coordinator "
    "--env live --result pass|fail --evidence \"…\""
)

# A live-deploy gate Jay approved from Slack (ccd/notify.py): the same PREPARE, but the plan goes back to his Slack
# DM through `deploy-plan`, and his "deploy" reply there is the confirmation (SLACK_DEPLOY_GO_TEMPLATE). ccd refuses
# `deployed --result pass` on a Slack approval until that reply is recorded (pipeline.deploy_go).
SLACK_DEPLOY_TEMPLATE = (
    "Jay approved the live-deploy gate of {key} from Slack: PREPARE its deploy. Do not deploy yet.\n"
    "Use this repository's deploy runbook (docs/deployment.md, or the runbook AGENTS.md / CLAUDE.md names). If there "
    "is none, stop and tell Jay. Write, in 10 lines or fewer: the steps, the migrations (or none), the pre-deploy "
    "checks that touch nothing in production, the post-deploy checks, and the rollback plan (the version live now "
    "and what failure triggers a rollback).\n"
    "Record it so it reaches Jay in Slack: python -m ccd.pipeline_cli deploy-plan {key} --role coordinator "
    "--summary \"<those lines>\"\n"
    "Then stop and wait. Jay confirms by replying deploy in Slack, and ccd tells you here; nothing else is a "
    "confirmation, and `deployed --result pass` is refused until it arrives."
)
ASK_BACK_TEMPLATE = (
    "Jay replied from Slack to your open questions on {key} with a question of his own (his words are below). Answer "
    "him with:\npython -m ccd.pipeline_cli reply {key} --role coordinator --text \"<your answer>\"\n"
    "That goes to his Slack thread. Then stop and wait: his answers to your questions still come here.\n\nJay: {text}"
)
SLACK_DEPLOY_GO_TEMPLATE = (
    "Jay confirmed the live deploy of {key} from Slack, on the plan you recorded with deploy-plan. Deploy it now by "
    "that plan and the runbook, verify it live, and roll back by the runbook right away if a check fails. Then record "
    "it: python -m ccd.pipeline_cli deployed {key} --role coordinator --env live --result pass|fail --evidence \"…\"\n"
    "Not authorized by this message: anything outside that plan, any other ticket or project, changing secrets or "
    "infrastructure config."
)

# Merge: Jay's one press to merge a project's Ready-to-Merge PRs. ccd merges nothing itself; it approves exactly
# the reviewed, green heads listed and the coordinator merges them one at a time in that order.
# CC-057: step 2 used to give no head precondition, so a push after step 1's check merged a head Jay had not
# approved. Each item now carries its exact command with the full approved SHA as GitHub's --match-head-commit;
# GitHub refuses any other head. Text only: ccd cannot stop a merge typed by hand.
MERGE_PR_RE = re.compile(r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<num>[1-9][0-9]*)")
MERGE_SHA_RE = re.compile(r"[0-9a-f]{40}")
MERGE_TEMPLATE = (
    "Merge from Jay via {via}: merge {project}'s ready PRs now, one at a time, in this order:\n"
    "{items}\n"
    "Jay approved exactly these PRs at exactly these heads. For each one, in order:\n"
    "1. Check: the ticket is still Ready to Merge (python -m ccd.pipeline_cli work <KEY>) and still eligible to "
    "merge, which its user check decides by its current route (flow.route in that output): a route with no userCheck stage needs none; on a "
    "route that has it, the check passed at exactly the approved head with every criterion marked pass, one "
    "observation each and proof files ccd opened (CC-104); a pass recorded before proof existed has none and does "
    "not count: it is held with proof owed, so skip it and say so. A label that "
    "puts a user check on its route (e.g. ui) makes the existing pass subject to that route's check, and a pass "
    "still eligible under the current rule stays valid (a pass from before scoping is told apart by its absent "
    "scope key); a real edit of criteria, requirements or stored size drops the approval and Jay's merge OK, and "
    "the replacement check is required only on a route with userCheck. Also: the PR is open, its head "
    "is still the approved head above, CI is green on that head, and GitHub "
    "can merge it into main without a new commit on the branch. If not — the head changed, CI is not green, there "
    "is a conflict, or GitHub wants the branch updated first — skip it and say why. Never rebase, update or push "
    "to the branch: a new head needs a new review.\n"
    "2. Merge it only with the command listed under that ticket, with exactly that SHA. Add only this repository's "
    "own merge method flag (--merge, --squash or --rebase, by its own rules); change nothing else. Never drop or "
    "change --match-head-commit, never take the SHA from GitHub or the branch, never --admin, --auto or force, "
    "never the merge button or the API instead. If GitHub refuses because the head does not match, nothing is "
    "merged for that PR: do not retry it at any other head, say so in the report and go on with the next. The new "
    "head needs its own review and a new 'merge it' from Jay. After a timeout or an unclear error, read the PR's "
    "state before anything else.\n"
    "3. Wait for CI on main for that merge commit. If main goes red: stop merging this repository, say which merge "
    "broke main, and leave the rest for Jay. Do not revert unless this repository's workflow says to.\n"
    "After the last merge, verify main by this repository's own verification workflow and record each merged "
    "ticket: python -m ccd.pipeline_cli verify <KEY> --role verifier --result pass|fail --evidence \"…\".\n"
    "Authorized by this message: merging exactly the PRs and heads listed above. Not authorized: deploying or "
    "going live, pushing to main, force-push, --admin, editing any branch, merging anything else.\n"
    "Report in one line: {project} merge: <n> merged, <n> skipped (why), main CI <green|red>."
)

# Night shift: the same instructions as Claude's /night-shift skill (scripts/install-claude-commands.sh links
# ~/.claude/skills/night-shift to this folder). Only the project key is filled in.
NIGHT_SHIFT_FILE = Path(__file__).parent / "skills" / "night-shift" / "SKILL.md"


CAREFUL_FILE = NIGHT_SHIFT_FILE.with_name("careful.md")


def night_shift_text(project):
    """The /night-shift text for one project; a careful project (registry night: careful) gets careful.md too."""
    raw = NIGHT_SHIFT_FILE.read_text(encoding="utf-8")
    if raw.startswith("---"):
        raw = raw.split("---", 2)[2]
    lines = [ln for ln in raw.strip().splitlines() if not ln.startswith("Project key:")]
    text = "\n".join(lines)
    if registry.night_mode(project) == "careful":
        careful = [ln for ln in CAREFUL_FILE.read_text(encoding="utf-8").strip().splitlines()
                   if not ln.startswith("Applies to:")]
        text += "\n\n" + "\n".join(careful)
    return text.replace("<project>", project)


UI_TEST_FILE = NIGHT_SHIFT_FILE.parent.parent / "ui-test" / "SKILL.md"


def ui_test_text(project):
    """The /ui-test text for one project, with its fix mode (registry ui_fix: ask | auto)."""
    raw = UI_TEST_FILE.read_text(encoding="utf-8")
    if raw.startswith("---"):
        raw = raw.split("---", 2)[2]
    lines = [ln for ln in raw.strip().splitlines() if not ln.startswith("Project key:")]
    return "\n".join(lines).replace("<project>", project).replace("<fix_mode>", registry.ui_fix(project))


CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
TASK_CHECK_LIST_MAX = 5000   # characters of the ticket list in the message; the rest: `pipeline_cli tasks`
# Agent fields that may leave ccd. Terminal titles are deliberately absent:
# Claude titles its terminal after the conversation, which can quote anything.
AGENT_FIELDS = ("pane_id", "status", "live", "agent", "agent_name", "label", "cwd", "workspace_id",
                "workspace", "tab_id", "session_id", "project")


class ActionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _now():
    return time.time()


def _read_proc(path):
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def host_snapshot(cfg, prev_cpu=None):
    """Host vitals. /proc for memory, load and CPU; sources.server for disk and docker."""
    info = sources.server(cfg)
    mem = {}
    for line in _read_proc("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        if v.strip().split():
            mem[k] = int(v.strip().split()[0]) * 1024
    total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
    stotal, sfree = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    load = [float(x) for x in (_read_proc("/proc/loadavg").split()[:3] or [0, 0, 0])]
    cpu_line = (_read_proc("/proc/stat").splitlines() or ["cpu 0"])[0].split()[1:]
    nums = [int(x) for x in cpu_line] if cpu_line else [0]
    idle, tot = (nums[3] + (nums[4] if len(nums) > 4 else 0)) if len(nums) > 3 else 0, sum(nums)
    cpu_pct = None
    if prev_cpu and tot > prev_cpu[1]:
        cpu_pct = round(100.0 * (1 - (idle - prev_cpu[0]) / (tot - prev_cpu[1])), 1)
    up = _read_proc("/proc/uptime").split()
    info.update({
        "memTotal": total, "memAvailable": avail, "memUsed": max(0, total - avail),
        "swapTotal": stotal, "swapUsed": max(0, stotal - sfree),
        "swapPct": round(100.0 * (stotal - sfree) / stotal, 1) if stotal else 0.0,
        "load": load, "cpuPct": cpu_pct, "cpus": os.cpu_count(),
        "uptimeS": float(up[0]) if up else None,
    })
    info["procs"], info["claudeCount"] = top_processes()
    return info, (idle, tot)


def top_processes(limit=8, proc="/proc"):
    """Largest processes by resident memory: pid, short name (comm), MB, and how many are `claude`.

    comm only — never the command line, which can carry tokens or paths to data.
    """
    rows, claude = [], 0
    page = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    try:
        pids = [d for d in os.listdir(proc) if d.isdigit()]
    except OSError:
        return [], None
    for pid in pids:
        try:
            name = Path(proc, pid, "comm").read_text().strip()
            rss = int(Path(proc, pid, "statm").read_text().split()[1]) * page
        except (OSError, ValueError, IndexError):
            continue
        if name == "claude":
            claude += 1
        rows.append({"pid": int(pid), "name": name[:32], "rssMB": round(rss / 2**20)})
    rows.sort(key=lambda r: r["rssMB"], reverse=True)
    return rows[:limit], claude


def oom_kills_24h():
    """Kernel OOM kills in the last 24 hours, or None if the journal can't be read."""
    sources.CALLS["journalctl"] += 1
    try:
        r = subprocess.run(["journalctl", "-k", "--since", "24 hours ago", "-q", "--no-pager"],
                           capture_output=True, text=True, timeout=20)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return sum(1 for l in r.stdout.splitlines() if "Out of memory: Killed process" in l)


class Daemon(LeadChat, HqDaemon):
    def __init__(self, cfg, store, herdr, *, github_fn=None, host_fn=None, git_fn=None, oom_fn=None, tasks=None,
                 gh_cli=None, policy=None):
        self.cfg = cfg
        self.store = store
        # Project Operating Profiles (policy/): read once at start. Read-only here; the registry still drives
        # behaviour. A broken or drifting profile raises an alert, never stops ccd.
        self.policy = policy if policy is not None else profiles.load()
        self.herdr = herdr
        self.tasks = tasks  # TaskStore, durable product data (tasks.db); None = task system off
        self.pipeline = pipeline_mod.Pipeline(tasks) if tasks is not None else None
        # Live or not, and the weekly release window (flow contract §5; ccd/release.py).
        self.releases = release_mod.Release(cfg.get("release_path") or STATE_DIR / "release.json")
        if self.pipeline is not None:
            self.pipeline.releases = self.releases
            # CC-104: user-check proof files live here, one folder per project, ticket and PR head (ccd/evidence.py).
            # None (no config) means a user check cannot pass: nothing is read from an unprepared root.
            self.pipeline.evidence_root = cfg.get("evidence_root") or None
        # Automatic release, slice 1 (CC-081): a dry run that only records. config auto_release is read once, here.
        self.auto_release = autorelease_mod.AutoRelease(
            store, self.pipeline, self.releases, self.policy, mode=autorelease_mod.mode_of(cfg)) \
            if self.pipeline is not None else None
        # Work mode: per project, Jay's switch for reminding an idle lead of tickets it can move (ccd/workmode.py).
        self.work = workmode_mod.WorkMode(cfg.get("work_mode_path") or STATE_DIR / "work-mode.json")
        # CC-077: lead reset (ccd/leadreset.py). Reads and records; types into a pane only with lead_auto_reset (CC-070).
        self.leadreset = leadreset_mod.LeadReset(self)
        # CC-070: one lock per pane for every ccd write into a pane (_pane_send), and the panes a lead reset holds.
        # Lock order: LeadReset.lock first, then a pane lock, never the reverse.
        self._pane_locks = {}
        self._resetting = set()
        # Auto-merge (CC-025): the config switch is read once, here. `gh_cli(args) -> (code, stdout, stderr)` is the
        # only way ccd writes to GitHub; tests give it a fake. The stop file is checked before every merge.
        self.budget_holds_on = cfg.get("budget_holds") is True
        self.auto_merge_on = cfg.get("auto_merge") is True
        if self.pipeline is not None:
            self.pipeline.auto_merge = self.auto_merge_on
            # CC-193: the protected-path gate needs the policy profiles; a daemon given something that is not a
            # Policy (a test's {}) has none to read, so the gate stays off there.
            if hasattr(self.policy, "profile"):
                self.pipeline.protected_paths = self._protected_paths
        self.gh_cli = gh_cli or sources._run
        self._branch_updating = set()     # CC-204: tickets with an Update from main in flight (a double click sends one)
        self.gh_raw_cli = gh_cli or sources._run_bytes   # CC-192: the base-merge diffs are read as bytes
        self.auto_merge_stop = AUTO_MERGE_STOP
        self._am_busy = False
        self._bm_cache = {}    # CC-192: (repo, H0, H1) → the base-merge proof, errors included
        self._am_next = {}    # ticket key → time.monotonic() before which it is not looked at again
        # ticket key → (review stamp, time.monotonic() when it first had to wait): the 30-minute pending clock.
        # Memory only, on purpose: a restart merely delays the gate by up to 30 minutes, it never merges earlier.
        # An entry is dropped when its ticket leaves the candidates (e.g. back to review) or its stamp changes.
        self._am_waiting = {}
        # Autonomy Engine, SHADOW MODE (D-008): records what the target policy would have done next to what ccd did.
        # Nothing reads it to act. `_shadow_pr`: ticket key → (head, the `gh pr view` auto-merge just read), so the
        # engine sees the changed files of a PR ccd merged or held; it is never used for anything else.
        self.shadow = autonomy.Shadow(tasks.db) if getattr(tasks, "db", None) is not None else None
        self._shadow_pr = {}
        # Decision + Approval records (PR 4): a mirror of today's gates and answered questions. Gates still decide.
        self.ledger = ledger.Ledger(tasks.db) if getattr(tasks, "db", None) is not None else None
        # Worker nodes (PR 5): the model and enrolment only. Nothing is scheduled on a node yet (Phase 2).
        # Phase 2 shadow step 2 (Jay 2026-10-25): node keys and signed heartbeats, recorded only. Off unless config.json
        # says "phase2_node_shadow": true; read once, here. Revoking a node revokes its key; approving does not
        # approve it (the UI does not show the key fingerprint yet).
        self.node_shadow_on = isinstance(cfg, dict) and cfg.get("phase2_node_shadow") is True
        if self.node_shadow_on and not nodekeys_mod.AVAILABLE:
            log.warning(json.dumps({"msg": "phase2_node_shadow is on but the cryptography package is missing; "
                                           "the node shadow check stays off"}))
            self.node_shadow_on = False
        self.node_keys = nodekeys_mod.NodeKeys(tasks.db) if getattr(tasks, "db", None) is not None else None
        self.workers = workers_mod.Workers(tasks.db, version=__version__, keys=self.node_keys) \
            if getattr(tasks, "db", None) is not None else None
        # Needs You v2 (PR 6): what v2 knows about each queue item. Read-only.
        self.inbox = inbox_mod.Inbox(tasks.db) if getattr(tasks, "db", None) is not None else None
        # PR 7: who did what (audit trail + per-agent actor tokens) and what it used (token metering). All three
        # record; none refuses a request or stops work. Identity enforcement and budget limits are Phase 2.
        has_db = getattr(tasks, "db", None) is not None
        self.audit = audit_mod.Audit(tasks.db) if has_db else None
        # CC-128: Jay's standing auto-deploy policy (ccd/autodeploy.py). Built on first use because the developer
        # gate that signs its enable row is attached after construction (__main__.build). Off until Jay turns it on.
        self._autodeploy_obj = None
        self._go_live_locks = {}        # project -> asyncio.Lock: one Go Live delivery at a time
        self.autodeploy_paths = {}      # tests and rehearsals: journal, context, web link, repo
        # Only the real ccd (__main__.build) reads the release journal, the launch context and git at startup; the
        # test suite and previews never touch live deploy data (CC-128).
        self.autodeploy_at_start = False
        self.actor_tokens = identity_mod.ActorTokens(tasks.db) if has_db else None
        meter_cfg = (cfg.get("meter") or {}) if isinstance(cfg, dict) else {}
        self.meter = meter_mod.Meter(tasks.db, roots=meter_cfg.get("roots"), attribute=self._meter_attribute) \
            if has_db and meter_cfg.get("enabled", True) else None
        self._budget_owed = {}      # weekly alerts posted but not fully written yet (event, marker); see budget_tick
        self.meter_read_at = None   # last successful meter pass (time.time()); None until the first one
        # Onboarding groundwork (D-024 proposed; Jay 2026-10-23): agent registration records, drafts, validation,
        # reads and the shadow budget report (D-033). Off unless config.json says "onboarding_groundwork": true; read
        # once, here. Records only: it grants no permission, issues no credential and starts no agent.
        self.onboarding_on = isinstance(cfg, dict) and cfg.get("onboarding_groundwork") is True
        # Phase 2 shadow identity record (Jay 2026-10-25). Off unless config.json says "phase2_identity_shadow": true;
        # read once, here. Records only: it never refuses a write.
        self.identity_shadow_on = isinstance(cfg, dict) and cfg.get("phase2_identity_shadow") is True
        # Phase 2 shadow step 3 (Jay 2026-10-25): the Capability Broker, recorded only (ccd/broker.py). Off unless
        # config.json says "phase2_broker_shadow": true; read once, here. It never refuses or changes an action.
        self.broker_shadow_on = isinstance(cfg, dict) and cfg.get("phase2_broker_shadow") is True
        self.broker = broker_mod.Shadow(tasks.db) if has_db else None
        self.onboarding = onboarding_mod.Onboarding(tasks.db, enabled=self.onboarding_on) if has_db else None
        self._auto_seen = {}  # project -> GitHub asOf already run through ticket automation
        self.github_fn = github_fn or sources.github
        self.host_fn = host_fn or host_snapshot
        self.git_fn = git_fn or self._git_collect
        self.oom_fn = oom_fn or oom_kills_24h
        self.started = _now()
        self.subscribers = set()
        self._loops = []
        self._stopping = False
        self.ptys = None          # pty.PtyManager, set by __main__
        self.records_dir = None   # where task records are written; None = off (tests, previews)
        self.night = None         # nightshift.NightShift (reports + supervisor state); set by __main__
        self.going_live = 0       # Go Live presses being sent right now, any app (CC-088: no Slack pull meanwhile)
        self.uitests = None       # uitests.UiTests (UI test runs and Jay's decisions); set by __main__
        self.notifier = None      # notify.Notifier (Slack and ntfy; off until Jay switches it on); set by __main__
        self._activity = {}       # project → when one of its tickets last changed (night-shift progress)
        self._record_timers = {}
        self._closing = set()
        self._dirty = asyncio.Event()
        self._git_now = asyncio.Event()
        self._receipt_diag = ""
        self._receipt_held = {}
        self._receipt_mark = None            # CC-140: in memory only, so every restart re-runs the pass once
        self._live = {"build": None, "contains": {}}
        self._last_action = {}

        self.panes = []
        self.layout = {"workspaces": [], "tabs": [], "layouts": {}}
        self.herdr_state = {"ok": False, "connected": False, "error": "starting", "protocol": None,
                            "lastSnapshotAt": None, "lastEventAt": None, "reconnects": 0, "resyncs": 0,
                            "eventsReceived": 0, "warning": None}
        gh_cache = {}
        for p in cfg["projects"]:
            data, at = store.get(f"gh:{p['key']}")
            gh_cache[p["key"]] = {"data": data, "asOf": at, "error": None if data else "not fetched yet",
                                  "lastAttempt": None}
        self.gh = gh_cache
        # CC-071: repositories outside the project list that a ticket is pinned to (jay-dev for a CC ticket), keyed by
        # lowercase slug. Never stored and never mixed into self.gh, which must list exactly the project keys
        # (snapshot, health, the Needs queue). Empty at start, so nothing stored from an earlier run can count.
        self.gh_repos = {}
        (unpushed, _), (worktrees, git_at) = store.get("git:unpushed", {}), store.get("git:worktrees", {})
        (branches, _) = store.get("git:branches", {})
        self.git = {"unpushed": unpushed or {}, "worktrees": worktrees or {}, "branches": branches or {},
                    "asOf": git_at, "error": None}
        host_data, host_at = store.get("host:last", {})
        self.host = {"data": host_data or {}, "asOf": host_at, "error": None, "oom24h": None,
                     "ooms_at": None, "running": set(host_data.get("running", []) if host_data else [])}
        self._prev_cpu = None
        blocked, _ = store.get("blocked_since", {})
        self.blocked_since = blocked or {}
        prev_agents, _ = store.get("agents:last", {})
        self._prev_agents = prev_agents or {}
        digest, _ = store.get("derived:last", None)
        self._prev_digest = digest
        self._prev_alert_ids = {a["id"] for a in store.alerts()}
        self.snap = None
        self.alerts = store.alerts()

    # ---------- lifecycle ----------

    def start(self):
        loops = [self.herdr_loop, self.github_loop, self.git_loop, self.host_loop, self.derive_loop,
                 self.housekeeping_loop, self.night_loop, self.work_loop, self.meter_loop, self.chat_loop]
        if self.notifier is not None:
            loops += self.notifier.loops()
        self._loops = [asyncio.create_task(fn(), name=fn.__name__) for fn in loops]
        prev_start = self._autodeploy_prev_start()
        commit = self._autodeploy_commit()
        self._event("daemon", "daemon.started", f"ccd {__version__} started",
                    data={"pid": os.getpid(), **({"commit": commit} if commit else {})})
        self._autodeploy_start(commit, prev_start)
        self._log_merge_policy()
        self._log_policy()
        self._ledger_start()
        self._workers_start()
        self._log_onboarding()
        self._dirty.set()

    async def stop(self):
        self._stopping = True
        for t in self._loops:
            t.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        self._event("daemon", "daemon.stopped", "ccd stopped")

    # ---------- events ----------

    @property
    def seq(self):
        return self.store.last_seq()

    def subscribe(self, maxsize=1000):
        q = asyncio.Queue(maxsize=maxsize)
        q.lost = False
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        self.subscribers.discard(q)

    def _event(self, source, kind, text="", **kw):
        if source == "tasks" and kw.get("project"):
            self._activity[kw["project"]] = _now()
        ev = self.store.append(source, kind, text, **kw)
        for q in list(self.subscribers):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                q.lost = True  # the WS handler tells the client to refetch /api/state
                while not q.empty():
                    q.get_nowait()
        return ev

    # ---------- herdr ----------

    def _agent_digest(self, panes):
        return {p["pane_id"]: {"status": p["status"], "name": p.get("agent_name") or "",
                               "project": p.get("project")} for p in sources.agent_panes(panes)}

    def _attribute(self, panes):
        wt = self.git["worktrees"]
        for p in panes:
            p["project"] = model._pane_project(p, self.cfg["projects"], wt)
            if p.get("live") and p["project"] is None and p.get("cwd"):
                self._git_now.set()  # an agent in a directory we can't place: maybe a new worktree
        return panes

    def set_panes(self, panes, reason):
        panes = self._attribute([dict(p) for p in panes])
        new = self._agent_digest(panes)
        old = self._prev_agents
        now = _now()
        for pid, a in new.items():
            label = a["name"] or pid
            if pid not in old:
                self._event("herdr", "agent.started", f"{label} started", project=a["project"], agent_id=pid,
                            data={"to": a["status"], "name": a["name"], "reason": reason})
            elif old[pid]["status"] != a["status"]:
                self._status_event(pid, a, old[pid]["status"], a["status"], reason)
            if a["status"] == "blocked":
                self.blocked_since.setdefault(pid, now)
            else:
                self.blocked_since.pop(pid, None)
        for pid, a in old.items():
            if pid not in new:
                self._event("herdr", "agent.exited", f"{a.get('name') or pid} exited", project=a.get("project"),
                            agent_id=pid, data={"from": a.get("status"), "name": a.get("name"), "reason": reason})
                self.blocked_since.pop(pid, None)
        self.panes = panes
        self._prev_agents = new
        self.store.put("agents:last", new)
        self.store.put("blocked_since", self.blocked_since)
        self._dirty.set()

    def _status_event(self, pid, a, frm, to, reason):
        label = a["name"] or pid
        if to == "blocked":
            # The question text stays out of the log: it can quote anything.
            self._event("herdr", "agent.blocked", f"{label} is waiting for you", severity="warn",
                        project=a["project"], agent_id=pid, data={"from": frm, "to": to, "reason": reason})
        else:
            self._event("herdr", "agent.state_changed", f"{label} {frm} → {to}", project=a["project"],
                        agent_id=pid, data={"from": frm, "to": to, "reason": reason})

    def apply_status(self, pane_id, status):
        """A pane_agent_status_changed event: update in place, then let a resync confirm."""
        if not pane_id or not status:
            return
        for p in self.panes:
            if p["pane_id"] == pane_id and p.get("live"):
                if p["status"] != status:
                    p["status"] = status
                    self.set_panes(self.panes, "event")
                return

    async def resync(self, reason):
        snap = await self.herdr.snapshot()
        self.herdr_state["lastSnapshotAt"] = _now()
        self.herdr_state["resyncs"] += 1
        self.layout = sources.layout_from(snap)
        self.set_panes(sources.panes_from(snap), reason)

    def _herdr_up(self):
        if not self.herdr_state["connected"]:
            self._event("herdr", "daemon.herdr_connected", "herdr connected",
                        data={"connected": True, "count": self.herdr_state["reconnects"]})
        self.herdr_state.update(ok=True, connected=True, error=None)
        self._dirty.set()

    def _herdr_down(self, err):
        was = self.herdr_state["connected"] or self.herdr_state["error"] == "starting"
        self.herdr_state.update(ok=False, connected=False, error=str(err)[:200] or type(err).__name__)
        if was:
            self._event("herdr", "daemon.herdr_lost", f"herdr unreachable: {self.herdr_state['error']}",
                        severity="warn", data={"connected": False, "error": self.herdr_state["error"]})
            log.warning(json.dumps({"msg": "herdr lost", "error": self.herdr_state["error"]}))
        self._dirty.set()

    def agent_ids(self):
        return {p["pane_id"] for p in sources.agent_panes(self.panes)}

    async def herdr_loop(self):
        backoff = 1.0
        reconcile = float(self.cfg["reconcile_seconds"])
        while not self._stopping:
            writer = None
            try:
                pong = await self.herdr.ping()
                self.herdr_state["protocol"] = pong.get("protocol")
                mismatch = pong.get("protocol") != herdr_mod.PROTOCOL
                self.herdr_state["warning"] = (
                    f"herdr protocol {pong.get('protocol')} != {herdr_mod.PROTOCOL}: "
                    "events ignored, snapshot polling only" if mismatch else None)
                await self.resync("connect")
                if mismatch:
                    self._herdr_up()
                    await asyncio.sleep(reconcile)
                    continue
                watched = self.agent_ids()
                reader, writer = await self.herdr.subscribe(herdr_mod.subscriptions_for(watched))
                self._herdr_up()
                backoff = 1.0
                last_reconcile, resync_due = _now(), None
                while not self._stopping:
                    now = _now()
                    wait = reconcile - (now - last_reconcile)
                    if resync_due is not None:
                        wait = min(wait, resync_due - now)
                    try:
                        line = await asyncio.wait_for(reader.readline(), max(0.05, wait))
                    except asyncio.TimeoutError:
                        line = None
                    else:
                        if not line:
                            raise herdr_mod.HerdrError("herdr closed the subscription", "closed")
                    now = _now()
                    if line:
                        ev = herdr_mod.parse_event(line)
                        if ev:
                            name, data = ev
                            self.herdr_state["lastEventAt"] = now
                            self.herdr_state["eventsReceived"] += 1
                            if name == "pane_agent_status_changed":
                                self.apply_status(data.get("pane_id"), data.get("agent_status"))
                                resync_due = resync_due or now + 0.3
                            elif name in STRUCTURAL_EVENTS:
                                resync_due = resync_due or now + 0.3
                    if (resync_due is not None and now >= resync_due) or now - last_reconcile >= reconcile:
                        await self.resync("event" if resync_due is not None else "reconcile")
                        resync_due = None
                        if now - last_reconcile >= reconcile:
                            last_reconcile = now
                        if self.agent_ids() != watched:
                            break  # new or gone agents: reopen with the right subscription list
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — like every other loop: one failure must not end herdr watching
                if not isinstance(e, (OSError, ConnectionError, herdr_mod.HerdrError, asyncio.TimeoutError,
                                      json.JSONDecodeError, ValueError)):
                    # ccd's own failure (e.g. ccd.db full), not herdr's: keep the traceback, show it in health
                    log.exception("herdr loop error")
                try:
                    self._herdr_down(e)  # sets herdr_state first; its event write can fail the same way
                except Exception:  # noqa: BLE001
                    log.exception("could not record herdr down")
                self.herdr_state["reconnects"] += 1
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                if writer is not None:
                    writer.close()

    # ---------- GitHub ----------

    async def poll_github_once(self):
        for p in self.cfg["projects"]:
            key = p["key"]
            entry = self.gh[key]
            entry["lastAttempt"] = _now()
            result = await asyncio.to_thread(self.github_fn, p)
            failed = [v["error"] for v in result.values() if isinstance(v, dict) and "error" in v]
            if failed:
                first_failure = entry["error"] is None
                entry["error"] = failed[0]
                if first_failure:
                    self._event("github", "daemon.github_failed", f"{key}: GitHub unreachable, keeping last good data",
                                severity="warn", project=key, data={"error": failed[0][:160]})
                continue
            if entry["error"] and entry["data"] is not None:
                self._event("github", "daemon.github_recovered", f"{key}: GitHub back", project=key)
            entry.update(data=result, asOf=_now(), error=None)
            self.store.put(f"gh:{key}", result)
        await self._poll_pinned_repos()
        self._dirty.set()

    async def _poll_pinned_repos(self):
        """CC-071: one whole-repo poll per repository an open ticket is pinned to that is not a project's own repo.
        Same call and error handling as the projects; a failure here never stops the projects' poll or the other way."""
        if self.tasks is None or self.pipeline is None:
            return
        own = {str(p.get("repo") or "").lower() for p in self.cfg["projects"]}
        slugs = {}
        for ref in self.pipeline.pins():
            slug = ref.rpartition("#")[0]
            if slug not in own:
                slugs.setdefault(slug, None)
        for slug in [k for k in self.gh_repos if k not in slugs]:
            del self.gh_repos[slug]       # nothing pins it any more: its data may never be read again
        for slug in slugs:
            entry = self.gh_repos.setdefault(slug, {"data": None, "asOf": None, "error": "not fetched yet",
                                                    "lastAttempt": None, "slug": slug})
            entry["lastAttempt"] = _now()
            try:
                result = await asyncio.to_thread(self.github_fn, {"key": slug, "repo": slug, "branch": "main"})
            except Exception as e:  # noqa: BLE001
                entry["error"] = repr(e)[:160]
                continue
            failed = [v["error"] for v in result.values() if isinstance(v, dict) and "error" in v]
            if failed:
                entry["error"] = failed[0]
                continue
            entry.update(data=result, asOf=_now(), error=None)

    async def github_loop(self):
        while not self._stopping:
            try:
                await self.poll_github_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — one bad poll must not kill the loop
                log.warning(json.dumps({"msg": "github poll crashed", "error": repr(e)[:200]}))
            await asyncio.sleep(float(self.cfg["github_seconds"]))

    # ---------- git ----------

    def _git_collect(self):
        unpushed, worktrees, branches = {}, {}, {}
        for p in self.cfg["projects"]:
            if p.get("path"):
                unpushed[p["key"]] = sources.unpushed_branches(p["path"])
                worktrees[p["key"]] = sources.worktree_paths(p["path"])
                branches[p["key"]] = sources.branches_ahead(p["path"], p.get("branch") or "main")
        return unpushed, worktrees, branches

    async def poll_git_once(self):
        got = await asyncio.to_thread(self.git_fn)
        unpushed, worktrees, branches = got if len(got) == 3 else (got[0], got[1], {})
        self.git.update(unpushed=unpushed, worktrees=worktrees, branches=branches, asOf=_now(), error=None)
        self.store.put("git:unpushed", unpushed)
        self.store.put("git:worktrees", worktrees)
        self.store.put("git:branches", branches)
        if self.panes:  # before herdr's first answer there is nothing to re-place, and the
            # remembered agent set from the last run must survive until it is compared.
            self.panes = self._attribute(self.panes)
            self._prev_agents = self._agent_digest(self.panes)
        self._dirty.set()
        try:
            await self.clean_worktrees()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — cleanup is optional; the poll above already succeeded
            log.warning(json.dumps({"msg": "worktree cleanup crashed", "error": repr(e)[:200]}))

    async def clean_worktrees(self):
        """After the git poll: remove each DONE ticket's worktree that is clean and fully pushed.
        All checks and the one `git worktree remove` live in worktree_cleanup.py; this only feeds it
        the ticket rows and herdr's pane directories (None while herdr is down) and records the outcome.
        A kept worktree is recorded once per reason, not every poll."""
        if self.pipeline is None or not self.cfg.get("worktree_cleanup", True):
            return
        items = []
        for key, project, branch, path in self.pipeline.done_worktrees():
            items.append((key, project, registry.root_of(project), branch, path))
        if not items:
            return
        ready = self.herdr_state["connected"] and self.herdr_state["lastSnapshotAt"] is not None
        cwds = [p.get("cwd") or "" for p in self.panes] if ready else None
        results = await asyncio.to_thread(worktree_cleanup.run, items, cwds)
        kept, _ = self.store.get("git:wt_kept", {})
        kept = dict(kept or {})
        seen = {key for key, *_ in items}
        changed = False
        for key, project, path, outcome, reason in results:
            if outcome == "removed":
                self._broker("worktree.remove", project, f"{key}: {path}")
                kept.pop(key, None)
                changed = True
                gone = os.path.normpath(path)
                for k, paths in list(self.git["worktrees"].items()):
                    self.git["worktrees"][k] = [x for x in paths or [] if os.path.normpath(x) != gone]
                self.store.put("git:worktrees", self.git["worktrees"])
                self._event("tasks", "task.pipeline", f"{key} worktree removed: {path}", project=project, ref=key,
                            data={"kind": "pipeline.worktree_removed"})
            elif kept.get(key) != reason:
                kept[key] = reason
                changed = True
                self._event("tasks", "task.pipeline", f"{key} worktree kept: {reason}", project=project, ref=key,
                            data={"kind": "pipeline.worktree_kept", "reason": reason})
        for key in [k for k in kept if k not in seen]:
            del kept[key]
            changed = True
        if changed:
            self.store.put("git:wt_kept", kept)
        self._dirty.set()

    async def git_loop(self):
        last_ondemand = 0.0
        while not self._stopping:
            try:
                await self.poll_git_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.git["error"] = repr(e)[:200]
            try:
                self.flow_sweep()
            except Exception as e:  # noqa: BLE001 — a stale mark must never stop the git poll
                log.warning(json.dumps({"msg": "flow stale sweep failed", "error": repr(e)[:200]}))
            try:
                self.weekly_quiet_list()
            except Exception as e:  # noqa: BLE001 — class name only: the text of an error may carry a title (CC-085)
                log.warning(json.dumps({"msg": "weekly quiet list failed", "error": type(e).__name__}))
            await self.git_receipts_safe()
            self._git_now.clear()
            try:
                await asyncio.wait_for(self._git_now.wait(), float(self.cfg["git_seconds"]))
                # An unplaceable agent asked for a refresh; at most once a minute.
                wait = 60 - (_now() - last_ondemand)
                if wait > 0:
                    await asyncio.sleep(wait)
                last_ondemand = _now()
            except asyncio.TimeoutError:
                pass

    async def git_receipts_safe(self):
        """CC-140: a receipt pass failure is a log line (class only) and never stops the git loop or touches the
        release checker's verdict; the mark is not advanced, so the next tick retries."""
        try:
            await self.release_receipts_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            # A refresh that failed leaves the live state unknown, never the value from before the failure.
            self._live = {"build": None, "contains": {}}
            log.warning(json.dumps({"msg": "release receipts failed", "error": type(e).__name__}))

    def _receipt_paths(self):
        deploy = Path(os.environ.get("CCD_DEPLOY_DIR") or Path.home() / "command-center" / "deploys" / "commandcenter")
        share = Path(os.environ.get("CCD_SHARE_DIR", Path.home() / ".local" / "share" / "command-center"))
        # The web folder the way go-live.sh and deploy-web.sh name it (CCD_WEB_DIR), else under the share folder.
        web = Path(os.environ["CCD_WEB_DIR"]) if os.environ.get("CCD_WEB_DIR") else share / "web"
        repo = self.cfg.get("release_repo") or registry.root_of("commandcenter")
        return deploy / "releases.jsonl", repo, web / "current"

    async def release_receipts_once(self):
        """CC-140: credit each Command Center ticket's merge to the first healthy Go Live build that contained it.
        Runs in git_loop because go-live restarts ccd before the checker appends its line, so the line is never
        there at startup. Git runs off the loop; the writes happen on it, one transaction per receipt."""
        if self.pipeline is None or not self.cfg.get("release_receipts", True):
            return
        log_path, repo, current = self._receipt_paths()
        if not repo:
            return
        try:
            st = os.stat(log_path)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            stamp = None
        merges, have, merge_id = self.pipeline.receipt_facts()
        expected = receipts_mod.expected_path()
        try:
            st = os.stat(expected)
            exp_stamp = (st.st_mtime_ns, st.st_size, st.st_ino)     # writing or fixing the file re-runs the pass (c4)
        except OSError:
            exp_stamp = None
        mark = (stamp, merge_id, exp_stamp)
        if mark != self._receipt_mark:
            # c4: the FULL set (nothing subtracted) goes through receipts.gate(), the only path to a write.
            res = await asyncio.to_thread(receipts_mod.compute, log_path, repo, merges, ())
            allowed, held = await asyncio.to_thread(
                receipts_mod.gate, res.lines, res.credits, expected, repo, have=have, unreadable=res.unreadable,
                retry=res.retry, git=res.git, judgment=res.judgment)
            if res.diag and res.diag != self._receipt_diag:     # a retrying pass runs every git_seconds: log it once
                log.warning(json.dumps({"msg": "release receipts", "note": res.diag}))
            self._receipt_diag = res.diag
            if held and held != self._receipt_held:     # class names and counts only: no title, key or text (CC-085)
                log.warning(json.dumps({"msg": "release receipts held", "classes": held}))
            self._receipt_held = held
            for c in allowed:
                self._pipeline_result(*self.pipeline.live_release(c.key, c.sha, c.build, c.at, c.to))
                await asyncio.sleep(0)      # a backfill of many receipts must not stop ccd answering requests
            if not res.retry and "unreadable-input" not in held:    # git could not answer: ask again next pass
                self._receipt_mark = mark
        await self._refresh_live(current, repo)

    async def _refresh_live(self, current, repo):
        """What web/current serves now, cached for task_work: a runbook rollback writes no log line, so this is
        read on every pass, after the receipts, so a receipt written in this pass is already judged."""
        try:
            name = Path(os.readlink(current)).name      # read once: the name and its commit come from the same link
        except OSError:
            name = None
        short = receipts_mod.build_short(name)
        shas = self.pipeline.receipt_shas()
        contains = await asyncio.to_thread(receipts_mod.live_state, name, short, repo, shas)
        self._live = {"build": name, "contains": contains}

    # ---------- host ----------

    async def poll_host_once(self, with_oom=False):
        data, self._prev_cpu = await asyncio.to_thread(self.host_fn, self.cfg, self._prev_cpu)
        running = set(data.get("running") or [])
        if self.host["running"]:
            for name in sorted(self.host["running"] - running):
                self._event("host", "host.container_down", f"container {name} stopped", severity="warn",
                            data={"name": name})
        self.host["running"] = running
        if with_oom:
            n = await asyncio.to_thread(self.oom_fn)
            if n is not None:
                if self.host["oom24h"] is not None and n > self.host["oom24h"]:
                    self._event("host", "host.oom_kill", f"{n - self.host['oom24h']} new OOM kill(s)",
                                severity="warn", data={"count": n})
                self.host["oom24h"], self.host["ooms_at"] = n, _now()
        data["oomKills24h"] = self.host["oom24h"]
        self.host.update(data=data, asOf=_now(), error=None)
        self.store.put("host:last", dict(data, running=sorted(running)))
        self._dirty.set()

    async def host_loop(self):
        last_oom = 0.0
        while not self._stopping:
            try:
                oom = _now() - last_oom >= 600
                await self.poll_host_once(with_oom=oom)
                if oom:
                    last_oom = _now()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.host["error"] = repr(e)[:200]
            await asyncio.sleep(float(self.cfg["host_seconds"]))

    # ---------- derive ----------

    def _gh_data(self):
        return {k: v["data"] for k, v in self.gh.items() if v["data"] is not None}

    def _herdr_error(self):
        if self.herdr_state["ok"]:
            return None
        return f"herdr unreachable: {self.herdr_state['error']}" if self.herdr_state["error"] else "herdr unreachable"

    async def _tails_for_blocked(self, panes):
        tails = {}
        for p in sources.agent_panes(panes):
            if p["status"] == "blocked" and self.herdr_state["ok"]:
                try:
                    tails[p["pane_id"]] = (await self.herdr.read_tail(p["pane_id"], 8))["text"]
                except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError):
                    tails[p["pane_id"]] = ""
        return tails

    async def rederive(self):
        # Every event up to here is reflected in what follows. A client that
        # bootstraps from this state and replays from snap_seq loses nothing;
        # events raised during the derive itself may replay twice, harmlessly.
        snap_seq = self.seq
        panes = self.panes
        if not self.herdr_state["ok"]:
            # Keep the last known agents, but say plainly that their state is unknown.
            panes = [dict(p, status="unknown") if p.get("live") else dict(p) for p in panes]
        now = _now()
        blocked_min = {k: (now - v) / 60 for k, v in self.blocked_since.items()}
        tails = await self._tails_for_blocked(panes)
        from .security import redact
        snap = await asyncio.to_thread(
            model.derive, self.cfg, self._gh_data(), panes, self.host["data"] or {},
            self.git["unpushed"], self.git["worktrees"], blocked_min, self._herdr_error(),
            lambda pid: redact(tails.get(pid, ""))[0])
        quiet = self.seq == snap_seq  # nobody logged anything while we awaited
        self._decorate(snap)
        self._diff_and_alert(snap)    # synchronous: what it logs IS this snapshot
        await self._base_merge_facts()   # CC-192: ccd's own GitHub reads, before the poll decides what a new head drops
        self._ticket_automation()
        await self._auto_merge()
        self._workers_beat()
        snap["seq"] = self.seq if quiet else snap_seq
        self.snap = snap

    BASE_MERGE_CACHE = 200      # (repo, H0, H1) results kept; commits are immutable, so a result never goes stale
    BASE_MERGE_WAIT = 120       # seconds for one chain's gh reads (CC-211: up to ~23 serial reads) (each gh call also has its own 25 s timeout)

    async def _base_merge_facts(self):
        """CC-192: for each open PR whose head differs from the head a ticket's approval or user check is bound to, work
        out once whether the new head is only a merge of the base into the old one (basemerge.facts). The result,
        errors and timeouts included, is cached per (repo, H0, H1) so a poll never repeats a read, and is handed to
        the pipeline by _with_base_merge. Nothing outside ccd's own gh reads can set it."""
        if self.tasks is None:
            return
        cands = self.pipeline.carry_candidates()
        if not cands:
            return
        for p in self.cfg["projects"]:
            g = self.gh.get(p["key"]) or {}
            if g.get("error") or not isinstance(g.get("data"), dict):
                continue
            for pr in g["data"].get("prs") if isinstance(g["data"].get("prs"), list) else []:
                c = cands.get(f"{p['repo']}#{pr.get('number')}".lower())
                h1 = pr.get("headRefOid")
                base = pr.get("baseRefName") or p.get("branch") or "main"
                if not c or not h1 or h1 == c[1] or base != (p.get("branch") or "main"):
                    continue
                key = (p["repo"], c[1], h1)
                if key in self._bm_cache:
                    continue
                try:
                    fact = await asyncio.wait_for(asyncio.to_thread(basemerge.chain, self.gh_raw_cli, p["repo"], base, c[1], h1),
                                                  self.BASE_MERGE_WAIT)
                except (Exception, asyncio.TimeoutError):  # noqa: BLE001 - any failure is "no carry", cached below
                    fact = basemerge.refused(c[1], h1)
                self._bm_cache[key] = dict(fact, baseBranch=base)
                while len(self._bm_cache) > self.BASE_MERGE_CACHE:
                    self._bm_cache.pop(next(iter(self._bm_cache)))

    def _with_base_merge(self, key, repo, pr_state):
        """CC-192: the poll node plus the cached proof for (the head this ticket's records are bound to, this head)."""
        h0 = self.pipeline.bound_head(key)
        fact = self._bm_cache.get((repo, h0, pr_state.get("head"))) if h0 else None
        return dict(pr_state, baseMerge=fact) if fact else pr_state

    def _decorate(self, snap):
        """Public shape: agent roles, canonical coordinators, source freshness."""
        coord = {}
        views = {v["key"]: v for v in snap.get("projects") or []}
        for p in self.cfg["projects"]:
            r = (views.get(p["key"]) or {}).get("coordinatorState") or coordinators.public_resolution(
                coordinators.resolution(p, snap["panes"]))
            coord[p["key"]] = {"name": coordinators.canonical(p), "paneId": r["paneId"],
                               "status": r["status"] if r["state"] == "ready" else "offline",
                               "canonical": r["state"] == "ready", "state": r["state"], "how": r["how"],
                               "candidates": r["candidates"]}
        coord_panes = {c["paneId"] for c in coord.values() if c["paneId"]}
        now = _now()

        def agent(p):
            a = {k: p.get(k) for k in AGENT_FIELDS}
            a["id"] = p["pane_id"]
            a["role"] = ("coordinator" if p["pane_id"] in coord_panes else
                         "lane" if p.get("project") not in (None, "home") else
                         "command-center" if p.get("project") == "home" else "other")
            since = self.blocked_since.get(p["pane_id"])
            a["blockedSinceMs"] = int(since * 1000) if since else None
            a["blockedForMin"] = round((now - since) / 60, 1) if since else None
            a["context"] = None  # owner decision 10: rendered as "—" until transcripts are in scope
            return a

        live = [agent(p) for p in sources.agent_panes(snap["panes"])]
        snap["agents"] = live
        snap["home_panes"] = [a for a in live if a["project"] == "home"]
        snap["panes"] = [{k: p.get(k) for k in AGENT_FIELDS} for p in snap["panes"]]
        for v in snap["projects"]:
            v["panes"] = [agent(p) for p in v["panes"]]
            v["all_panes"] = [{k: p.get(k) for k in AGENT_FIELDS} for p in v.get("all_panes", [])]
            v["team"] = [dict(t) for t in v["team"]]
            if v.get("coordinator"):
                v["coordinator"] = agent(v["coordinator"])
            g = self.gh.get(v["key"], {})
            v["github"] = {"asOf": g.get("asOf"), "error": g.get("error")}
            if g.get("error") and g.get("data") is not None:
                v["errors"] = [f"GitHub: {g['error']} (showing data as of {time.strftime('%H:%M', time.localtime(g['asOf']))})"]
        snap["coordinators"] = coord
        snap["workspaces"] = self._workspaces(snap["panes"], live)
        snap["host"] = dict(self.host["data"] or {}, asOf=self.host["asOf"])
        snap["host"].pop("running", None)
        snap["worktrees"] = {k: list(v or []) for k, v in (self.git["worktrees"] or {}).items()}
        snap["projectsConfig"] = [public_project(p) for p in self.cfg["projects"]]
        snap["sources"] = {
            "herdr": {k: self.herdr_state[k] for k in ("ok", "connected", "error", "protocol", "lastSnapshotAt",
                                                       "lastEventAt", "warning")},
            "github": {k: {"asOf": v["asOf"], "error": v["error"]} for k, v in self.gh.items()},
            "git": {"asOf": self.git["asOf"], "error": self.git["error"]},
            "host": {"asOf": self.host["asOf"], "error": self.host["error"]},
        }

    def _digest(self, snap):
        return {
            # Which projects had real GitHub data behind this snapshot. Diffing a
            # project against a baseline taken before GitHub answered would
            # report every open PR and task as brand new.
            "gh_ready": sorted(k for k, v in self.gh.items() if v["data"] is not None),
            "tasks": {f"{v['key']}:{t['ref']}": t["stage"] for v in snap["projects"] for t in v["tasks"]},
            "prs": {f"{v['key']}#{pr['number']}": pr["ci"] for v in snap["projects"] for pr in v["prs"]},
            "main_ci": {v["key"]: v["main_ci"] for v in snap["projects"]},
            "needs": sorted(f"{n['project']}:{n['kind']}:{n['ref']}" for n in snap["needs"]),
        }

    def _diff_and_alert(self, snap):
        d = self._digest(snap)
        old = self._prev_digest
        ready = set(d["gh_ready"]) & set((old or {}).get("gh_ready") or [])

        def comparable(key):
            return key.split(":", 1)[0].split("#", 1)[0] in ready

        if old is not None and ready:
            for ref, stage in d["tasks"].items():
                if comparable(ref) and ref in old["tasks"] and old["tasks"][ref] != stage:
                    proj = ref.split(":", 1)[0]
                    self._event("github", "task.stage_changed", f"{ref.split(':', 1)[1]} {old['tasks'][ref]} → {stage}",
                                project=proj, ref=ref.split(":", 1)[1], data={"from": old["tasks"][ref], "to": stage})
            for ref, ci in d["prs"].items():
                proj, num = ref.split("#")
                if not comparable(ref):
                    continue
                if ref not in old["prs"]:
                    self._event("github", "pr.opened", f"PR #{num} opened", project=proj, ref=f"#{num}",
                                data={"number": int(num), "ci": ci})
                elif old["prs"][ref] != ci:
                    self._event("github", "pr.ci_changed", f"PR #{num} checks {old['prs'][ref]} → {ci}",
                                severity="warn" if ci == "✗" else "info", project=proj, ref=f"#{num}",
                                data={"number": int(num), "from": old["prs"][ref], "to": ci})
            for ref in old["prs"]:
                if ref not in d["prs"] and comparable(ref):
                    proj, num = ref.split("#")
                    if self.gh.get(proj, {}).get("error") is None:
                        self._event("github", "pr.closed", f"PR #{num} closed or merged", project=proj,
                                    ref=f"#{num}", data={"number": int(num)})
            for proj, mark in d["main_ci"].items():
                if proj in ready and old["main_ci"].get(proj) not in (None, mark):
                    self._event("github", "ci.main_changed", f"{proj} main checks {old['main_ci'][proj]} → {mark}",
                                severity="warn" if mark == "✗" else "info", project=proj,
                                data={"from": old["main_ci"][proj], "to": mark})
            for key in sorted(set(d["needs"]) - set(old["needs"])):
                if not comparable(key):
                    continue
                proj, kind, ref = key.split(":", 2)
                self._event("derive", "jay.action_required", f"{proj}: {kind} {ref}", severity="action",
                            project=proj, ref=ref, data={"kind": kind})
        self._prev_digest = d
        self.store.put("derived:last", d)

        alerts = self._compute_alerts(snap)
        ids = {a["id"] for a in alerts}
        for a in alerts:
            if a["id"] not in self._prev_alert_ids:
                self._event("alerts", "alert.raised", a["text"], severity=a["severity"], project=a.get("project"),
                            ref=a["id"])
        for gone in self._prev_alert_ids - ids:
            self._event("alerts", "alert.cleared", gone, ref=gone)
        self._prev_alert_ids = ids
        self.store.sync_alerts(alerts)
        self.alerts = self.store.alerts()
        snap["alerts"] = self.alerts

    def _compute_alerts(self, snap):
        out = []
        for b in snap["blocked"]:
            out.append({"id": f"blocked:{b['pane_id']}", "severity": "warn", "source": "herdr",
                        "project": b["project"], "text": f"{b['name']} is waiting for you"})
        for n in snap["needs"]:
            if n["kind"] == "merge":
                out.append({"id": f"merge:{n['project']}:{n['number']}:{n['sha']}", "severity": "action",
                            "source": "github", "project": n["project"], "text": f"{n['project']} PR {n['ref']} ready to merge"})
            elif n["kind"] == "ci":
                out.append({"id": f"ci:{n['project']}", "severity": "warn", "source": "github",
                            "project": n["project"], "text": f"{n['project']} main checks failing"})
        notifier = getattr(self, "notifier", None)
        if notifier is not None and getattr(notifier, "mail", None) is not None and notifier.settings.get("releaseMail"):
            out.extend(notifier.mail.alerts())      # a failed release email stays visible until a later one is sent
        problems = self.policy.problems()
        if problems:
            out.append({"id": "policy:problems", "severity": "warn", "source": "policy", "project": None,
                        "text": f"policy: {len(problems)} problem(s) — {problems[0]}"})
        h = self.host["data"] or {}
        if h.get("disk", 0) >= self.cfg["disk_warn_percent"]:
            out.append({"id": "host:disk", "severity": "warn", "source": "host", "project": None,
                        "text": f"disk {h['disk']}%"})
        if h.get("swapPct", 0) >= self.cfg["swap_warn_percent"]:
            out.append({"id": "host:swap", "severity": "warn", "source": "host", "project": None,
                        "text": f"swap {h['swapPct']}% used"})
        if self.host["oom24h"]:
            out.append({"id": "host:oom", "severity": "warn", "source": "host", "project": None,
                        "text": f"{self.host['oom24h']} OOM kill(s) in the last 24 h"})
        if not self.herdr_state["ok"] and self.herdr_state["error"] != "starting":
            out.append({"id": "daemon:herdr", "severity": "warn", "source": "daemon", "project": None,
                        "text": self._herdr_error()})
        for k, v in self.gh.items():
            if v["error"] and v["error"] != "not fetched yet" and (v["asOf"] is None or _now() - v["asOf"] > 600):
                out.append({"id": f"daemon:github:{k}", "severity": "warn", "source": "daemon", "project": k,
                            "text": f"{k}: GitHub failing for over 10 min"})
        return out

    async def derive_loop(self):
        while not self._stopping:
            await self._dirty.wait()
            await asyncio.sleep(0.2)  # coalesce bursts from several sources
            self._dirty.clear()
            try:
                await self.rederive()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("derive failed")
                self._event("daemon", "daemon.derive_failed", repr(e)[:200], severity="warn")

    async def housekeeping_loop(self):
        while not self._stopping:
            try:
                n = await asyncio.to_thread(self.store.prune, int(self.cfg["retention_days"]))
                if n:
                    log.info(json.dumps({"msg": "pruned events", "count": n}))
            except Exception as e:  # noqa: BLE001
                log.warning(json.dumps({"msg": "prune failed", "error": repr(e)[:200]}))
            await asyncio.sleep(86400)

    # ---------- night shift supervisor (nightshift.py) ----------

    NIGHT_TICK = 60

    async def night_loop(self):
        while not self._stopping:
            await asyncio.sleep(self.NIGHT_TICK)
            try:
                await self.night_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — the supervisor must never take ccd down
                log.warning(json.dumps({"msg": "night shift tick failed", "error": repr(e)[:200]}))
            try:
                await self.auto_release_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — the dry run must never take ccd down
                log.warning(json.dumps({"msg": "auto-release tick failed", "error": type(e).__name__}))

    async def auto_release_tick(self, now=None):
        """CC-081: the automatic-release dry run. Records only; all of its work runs in a worker thread."""
        if self.auto_release is not None:
            await self.auto_release.tick([p["key"] for p in self._projects()], now)

    async def night_tick(self):
        """Remind each idle night-shift coordinator to continue, or end its shift (nightshift.NightShift.decide)."""
        if self.night is None:
            return
        for proj in self._projects():
            key = proj["key"]
            if not self.night.active(key):
                continue
            if registry.paused(key):
                self.night.end(key, "paused by Jay")
                continue
            # With herdr down there is no status: only "complete" and the morning cutoff can act, never a reminder.
            r = coordinators.resolution(proj, self.panes) if self.herdr_state["ok"] else {"state": "none"}
            status = r.get("status") if r["state"] == "ready" else None
            action = self.night.decide(key, status, self._activity.get(key))
            if action == "nudge":
                hold = self._reminder_hold(key)
                if hold is None or hold:
                    self.night.skipped(key, "budget unavailable" if hold is None else "budget hold")
                    continue
                try:
                    agent = await self._fresh_agent(r["paneId"])
                    if agent["status"] in ("idle", "done"):   # busy or blocked now: nothing sent, nothing counted
                        # "idle" only means ready for input, not that the input box is empty: agent.prompt pastes
                        # and presses Enter, so a half-typed draft of Jay's would be submitted. Read the pane's
                        # text (never stored or logged) and send only when the input line is plainly empty;
                        # a draft, or a screen we cannot parse, means skip (best effort, not counted).
                        screen = await self.herdr.read_tail(agent["pane_id"], 40)
                        if nightshift_mod.input_is_empty(
                                screen["text"], named_border=self.cfg.get("named_lead_reminders") is True) is not True:
                            self.night.skipped(key, "input line not empty or not recognised")
                            continue
                        if agent["pane_id"] in self._resetting:      # CC-070: a lead reset holds the pane; skip uncounted
                            continue
                        self._broker("pane.input", key, f"night-shift nudge -> pane {agent['pane_id']}")
                        sent = await self._pane_send(agent["pane_id"], lambda: self.herdr.prompt(
                            agent["pane_id"], self.night.nudge_text(key)), jay=False)
                        if sent is self.PANE_SKIPPED:
                            continue
                        self.night.nudged(key)               # counted only once it was delivered
                        self._event("action", "action.night_shift", f"night shift reminder → {coordinators.canonical(proj)}",
                                    project=key, agent_id=agent["pane_id"], data={"kind": "night_shift_nudge"})
                except (ActionError, OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
                    log.warning(json.dumps({"msg": "night shift reminder failed", "project": key, "error": str(e)[:160]}))
            elif action and action.startswith("end:"):
                why = self.night.get(key).get("endReason") or action[4:]
                self._event("action", "action.night_shift", f"{key} night shift ended: {why}", project=key,
                            data={"kind": "night_shift_ended", "reason": why})

    # ---------- work mode (workmode.py) ----------

    async def work_loop(self):
        while not self._stopping:
            await asyncio.sleep(self.NIGHT_TICK)
            try:
                await self.work_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — the supervisor must never take ccd down
                log.warning(json.dumps({"msg": "work mode tick failed", "error": repr(e)[:200]}))
            # CC-077: its own try, so neither tick can stop the other.
            try:
                await self.reset_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — the supervisor must never take ccd down
                log.warning(json.dumps({"msg": "lead reset tick failed", "error": type(e).__name__}))

    async def reset_tick(self, now=None):
        """CC-077: save "lead reset due" or "blocked" where its guards say so. Alert only: no pane input, unless
        lead_auto_reset is also on (CC-070: LeadReset.run_reset)."""
        await self.leadreset.tick(now)

    def work_rows(self, project):
        """The project's open tickets as workmode.movable() reads them: the ticket's priority and due date with
        its flow stage, seat holder and who it waits on."""
        pl = self.pipeline
        if pl is None:
            return []
        out = []
        for (key,) in pl.db.execute("SELECT key FROM tickets WHERE project=? AND archived=0 AND status NOT IN "
                                    "('DONE','DENIED','CANCELLED') ORDER BY number", (project,)).fetchall():
            t = pl.ts.get(key)
            w = pl.work_row(t["id"])
            fl, _hs = pl.flow_of(key, t, w)
            out.append({"key": t["key"], "status": t["status"], "type": t.get("type"), "flags": t.get("flags") or [],
                        "priority": t.get("priority"), "dueAt": t.get("dueAt"), "labels": t.get("labels"),
                        "number": t.get("number"), "stage": fl["stage"], "holder": fl["holder"],
                        "waitingOn": fl["waitingOn"], "stale": fl["stale"],
                        # CC-076: a build that is fixing review findings is closer to done than a fresh one.
                        "reworked": pl.rework_prs(key) is not None and t["status"] in ("IN_PROGRESS", "READY_TO_IMPLEMENT"),
                        "needsTriage": pl.needs_triage(t, w)})
        return out

    def work_next(self, project, rows=None, hold=0):
        """movable() for a project. No build lanes fill up any more (Jay, 2026-11-26), so every build is listed."""
        return workmode_mod.movable(self.work_rows(project) if rows is None else rows, hold)

    async def work_tick(self, now=None):
        """Remind each idle lead of a project in work mode that tickets can move without Jay (workmode.decide)."""
        for proj in self._projects():
            key = proj["key"]
            if not self.work.active(key):
                continue
            if registry.paused(key):
                self.work.note(key, "project paused")
                continue
            if self.night is not None and self.night.active(key):
                self.work.note(key, "night shift running")
                continue
            hold = self._reminder_hold(key, now)
            if hold is None:
                self.work.note(key, "budget unavailable")
                continue
            rows = self.work_rows(key)
            nxt = self.work_next(key, rows, hold)
            if hold == 100 and not nxt:
                self.work.note(key, "budget hold")
                continue
            # CC-086: only the exempt tickets may be named at 100%, including in the triage list.
            triage_rows = [r for r in rows if workmode_mod.budget_movable(r, hold)]
            tri = self.work.triage_order(key, workmode_mod.triage(triage_rows), now)
            # With herdr down there is no status: never a reminder.
            r = coordinators.resolution(proj, self.panes) if self.herdr_state["ok"] else {"state": "none"}
            status = r.get("status") if r["state"] == "ready" else None
            action = self.work.decide(key, status, self._activity.get(key), len(nxt) + len(tri), now)
            if action == "rest":
                self._event("action", "action.work_mode", f"{key} work mode resting: no ticket moved after "
                            f"{workmode_mod.REST_AFTER} reminders", project=key,
                            data={"kind": "work_mode_rest", "until": self.work.get(key).get("restUntil")})
            if action != "nudge":
                continue
            try:
                agent = await self._fresh_agent(r["paneId"])
                if agent["status"] not in ("idle", "done"):       # busy or blocked now: nothing sent, nothing counted
                    continue
                # As the night shift does: send only when the input line is plainly empty, never over a draft.
                screen = await self.herdr.read_tail(agent["pane_id"], 40)
                if nightshift_mod.input_is_empty(
                                screen["text"], named_border=self.cfg.get("named_lead_reminders") is True) is not True:
                    self.work.note(key, "input line not empty or not recognised")
                    continue
                if agent["pane_id"] in self._resetting:      # CC-070: a lead reset holds the pane; skip uncounted
                    continue
                # CC-115: the awaits above leave a window in which Jay can switch Work Mode off; read the switch
                # again right before typing. Off on purpose: nothing sent, nothing counted, no note.
                if not self.work.active(key):
                    continue
                self._broker("pane.input", key, f"work-mode reminder -> pane {agent['pane_id']}")
                sent = await self._pane_send(agent["pane_id"], lambda: self.herdr.prompt(
                    agent["pane_id"], workmode_mod.reminder_text(key, nxt, now, tri)), jay=False)
                if sent is self.PANE_SKIPPED:
                    continue
                # Counted only once it was delivered; finding 3: only a delivered reminder marks its blocked
                # tickets as named today, in the same save as the count.
                self.work.nudged(key, now, triaged=[t["key"] for t in tri[:workmode_mod.TRIAGE_SHOW]])
                self._event("action", "action.work_mode", f"work mode reminder → {coordinators.canonical(proj)}",
                            project=key, agent_id=agent["pane_id"],
                            data={"kind": "work_mode_nudge", "tickets": [t["key"] for t in nxt[:workmode_mod.SHOW]],
                                  "triage": [t["key"] for t in tri[:workmode_mod.TRIAGE_SHOW]]})
            except (ActionError, OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
                self.work.note(key, "reminder failed")
                log.warning(json.dumps({"msg": "work mode reminder failed", "project": key, "error": str(e)[:160]}))

    def work_state(self, now=None):
        """GET /api/work-mode: per project, on or off, why nothing was sent, and the tickets that can move next."""
        now = _now() if now is None else now
        out = {}
        for proj in self._projects():
            key = proj["key"]
            row = self.work.public(key, now)
            rows = self.work_rows(key)
            row["next"] = [t["key"] for t in self.work_next(key, rows)[:workmode_mod.SHOW]]
            # Finding 3: what the reminder still has to name today; [] once each was named.
            row["triage"] = [t["key"] for t in self.work.triage_order(key, workmode_mod.triage(rows), now)]
            row["paused"] = bool(registry.paused(key))
            out[key] = row
        return {"projects": out, "limits": {"idleS": workmode_mod.IDLE_GRACE, "gapS": workmode_mod.NUDGE_GAP,
                                            "restAfter": workmode_mod.REST_AFTER, "restS": workmode_mod.REST_S,
                                            "dayMax": workmode_mod.DAY_MAX}}

    def work_set(self, project, body, actor="jay", developer=False):
        """PUT /api/work-mode/projects/{project} {on}: Jay with Developer Unlock (it lets ccd type into a lead's pane)."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: work mode is Jay's switch")
        if not isinstance(body, dict):
            raise ActionError(400, "body must be an object")
        if self._project(project) is None:
            raise ActionError(404, f"unknown project {project}")
        try:
            self.work.set(project, body.get("on"))
        except workmode_mod.WorkModeError as e:
            raise ActionError(e.status, e.message)
        # "action", not "tasks": switching it is not progress on a ticket (_activity counts "tasks" events).
        self._event("action", "action.work_mode", f"{project} work mode {'on' if body.get('on') else 'off'}",
                    project=project, data={"kind": "work_mode_set", "on": body.get("on")})
        return self.work_state()

    def night_state(self):
        """Every project's night shift: state, coordinator, the newest morning report."""
        out = {}
        for proj in self._projects():
            key = proj["key"]
            r = coordinators.resolution(proj, self.panes) if self.herdr_state["ok"] else {"state": "none"}
            st = self.night.get(key) if self.night else {}
            out[key] = {"active": bool(self.night and self.night.active(key)), "paused": registry.paused(key),
                        "mode": registry.night_mode(key), **{k: st.get(k) for k in (
                "startedAt", "endedAt", "endReason", "nudges", "cutoffAt", "goLiveAt")},
                "coordinator": {"name": coordinators.canonical(proj), "state": r["state"],
                                "status": r.get("status") if r["state"] == "ready" else None},
                "report": self.night.report(key) if self.night else None,
                "goLive": self.go_live_review(key)}
        return {"projects": out}

    async def act_night_end(self, project, actor="jay", developer=False):
        """Jay ends a project's night shift: no more reminders, and the coordinator is told to stop safely."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: ending the night shift sends a message to Claude")
        proj = self._project(project)
        if proj is None:
            raise ActionError(404, "unknown project")
        if self.night is None or not self.night.end(project, "ended by Jay"):
            raise ActionError(409, f"{project} has no night shift running")
        self._event("action", "action.night_shift", f"{project} night shift ended by Jay", project=project,
                    data={"kind": "night_shift_ended", "reason": "ended by Jay"})
        told = False
        if self.herdr_state["ok"]:
            r = coordinators.resolution(proj, self.panes)
            if r["state"] == "ready":
                try:
                    agent = await self._fresh_agent(r["paneId"])
                    # The message only, never Esc: an interrupt can leave a half-finished repository operation.
                    if agent["status"] != "blocked" and agent["pane_id"] not in self._resetting:
                        # CC-070: the shift has already ended; while a lead reset holds the pane the message is not
                        # sent (told=false) rather than failing Jay's press.
                        self._broker("pane.input", project, f"night-shift end -> pane {agent['pane_id']}")
                        sent = await self._pane_send(agent["pane_id"], lambda: self.herdr.prompt(
                            agent["pane_id"], nightshift_mod.END_TEXT.format(project=project)), jay=False)
                        told = sent is not self.PANE_SKIPPED
                except (ActionError, OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
                    log.warning(json.dumps({"msg": "night shift end message failed", "error": str(e)[:160]}))
        return {"ok": True, "project": project, "told": told}

    # ---------- workspaces (herdr layout, read-only) ----------

    def _workspaces(self, panes, agents):
        """herdr's workspaces → tabs → panes with geometry, for the Workspaces screen.

        Geometry and identity only. Terminal titles stay out (they can quote
        anything); pane output is never part of state.
        """
        by_pane = {p["pane_id"]: p for p in panes}
        role = {a["id"]: a["role"] for a in agents}
        out = []
        for w in self.layout.get("workspaces") or []:
            tabs = []
            projects = []
            for t in (x for x in self.layout.get("tabs") or [] if x["workspaceId"] == w["id"]):
                lay = (self.layout.get("layouts") or {}).get(t["id"]) or {}
                cells = []
                for c in lay.get("panes") or []:
                    p = by_pane.get(c["paneId"], {})
                    if p.get("project"):
                        projects.append(p["project"])
                    cells.append({"id": c["paneId"], "rect": c["rect"], "focused": c["focused"],
                                  "live": bool(p.get("live")), "agentName": p.get("agent_name") or None,
                                  "agent": p.get("agent") or None, "label": p.get("label") or None,
                                  "status": p.get("status") if p.get("live") else None,
                                  "role": role.get(c["paneId"]), "project": p.get("project"), "cwd": p.get("cwd") or None})
                tabs.append({"id": t["id"], "label": t["label"], "number": t["number"], "focused": t["focused"],
                             "zoomed": bool(lay.get("zoomed")), "focusedPaneId": lay.get("focusedPaneId"),
                             "area": lay.get("area") or {"w": 0, "h": 0}, "panes": cells})
            main = max(set(projects), key=projects.count) if projects else None
            out.append({"id": w["id"], "label": w["label"], "number": w["number"], "focused": w["focused"],
                        "activeTabId": w["activeTabId"], "project": main, "tabs": tabs})
        return out

    # ---------- tickets ----------

    def _task_event(self, kind, ticket, text, data=None):
        self._event("tasks", kind, f"{ticket['key']} {text}"[:300], project=ticket["project"], ref=ticket["key"],
                    severity="action" if kind == "task.updated" and (data or {}).get("kind") in tasks_mod.FLAGS
                    and (data or {}).get("to") is True else "info", data=data or {})

    def _announce(self, ticket, changes, teardown=True):
        """One ops event per change, so live clients refresh the ticket. The audit trail is in tasks.db.
        `teardown`: a close ends the task's sessions (pipeline steps, Jay with Developer Unlock); a plain edit
        with the ordinary token only records that they were left running."""
        # CC-116: what TaskStore.update settled (an approval a hand move made stale) after its commit. Popped before
        # anything is announced: _pipeline_result calls _announce again and must not find the same entries. They
        # are announced AFTER this call's own changes, so a Verifying → Ready to Merge hand move that settled back
        # to In Review ends live activity with the corrective event, the true state (CC-116 finding 5).
        queued = []
        if self.pipeline is not None and self.pipeline.settled:
            queued, self.pipeline.settled[:] = list(self.pipeline.settled), []
        published = False
        try:
            if changes:
                self._record_soon(ticket["key"])
            for c in changes:
                if c["field"] == "status" and c["to"] in tasks_mod.CLOSED and c["from"] not in tasks_mod.CLOSED:
                    self._closed_soon(ticket["key"], teardown)
                f = c["field"]
                if f in ("description", "title"):
                    self._task_event("task.updated", ticket, f"{f} edited", {"kind": f})
                elif f == "labels":
                    self._task_event("task.updated", ticket, "labels changed", {"kind": f})
                else:
                    frm = c["from"] if not isinstance(c["from"], (list, dict)) else None
                    to = c["to"] if not isinstance(c["to"], (list, dict)) else None
                    self._task_event("task.updated", ticket, f"{f} {frm if frm not in (None, '') else '—'} → "
                                     f"{to if to not in (None, '') else '—'}", {"kind": f, "from": frm, "to": to})
            published = True
        finally:
            # The queue is already cleared, so if publishing the original change raised (the event store), these
            # committed settlements would be lost: run them anyway, each on its own so one failing correction does
            # not lose the rest. The original error wins; with none, the first correction's error surfaces.
            first = None
            for tk, ch, ev in queued:
                try:
                    self._pipeline_result(tk, ch, ev)
                except Exception as e:  # noqa: BLE001
                    log.warning(json.dumps({"msg": "settlement announce failed", "key": tk.get("key"),
                                            "error": repr(e)[:200]}))
                    first = first or e
            if published and first is not None:
                raise first

    def _need_tasks(self):
        if self.tasks is None:
            raise ActionError(503, "the task system is not enabled")
        return self.tasks

    def _wrap(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except tasks_mod.TaskError as e:
            raise ActionError(e.status, e.message)
        except (ValueError, TypeError) as e:
            raise ActionError(400, f"bad value: {str(e)[:120]}")

    def _with_work(self, tickets):
        """Each ticket with the work facts the control room shows in lists: open gate, open questions,
        deploy state and the visible stage (pipeline.visible_stage)."""
        marks = self.pipeline.compact(t["id"] for t in tickets) if self.pipeline is not None else {}
        for t in tickets:
            m = marks.get(t["id"]) or {"gate": None, "gateReason": None, "openQuestions": 0, "deploy": None}
            t.update(gate=m["gate"], gateReason=m["gateReason"], openQuestions=m["openQuestions"], deploy=m["deploy"])
            t["visibleStage"] = pipeline_mod.visible_stage(t, m)
            t.update(pipeline_mod.Pipeline.list_marks(t, m))     # size, stage (the flow's stage key), route, stale
        return tickets

    def task_list(self, project=None, include_archived=False):
        ts = self._need_tasks()
        return {"tickets": self._with_work(ts.list(project=project, include_archived=include_archived)),
                "projects": ts.projects(), "meta": dict(ts.meta(), visibleStages=list(pipeline_mod.VISIBLE_STAGES)),
                "paused": {p["key"]: registry.paused(p["key"]) for p in self._projects() if registry.paused(p["key"])},
                "seq": self.seq}

    def task_get(self, key):
        return self._with_work([self._wrap(self._need_tasks().get, key)])[0]

    # ---------- development traceability ----------

    CI_WORD = {"\u2713": "PASS", "\u2717": "FAIL", "\u2026": "PENDING", "\u2013": "NONE"}
    DEV_STAGES = ("branch", "commits", "pr", "ci", "review", "merge", "verify", "deploy")

    def _pr_index(self, project_key):
        """PR number → one flat record, open PRs and recently merged ones alike."""
        slug = next((p.get("repo") for p in self.cfg["projects"] if p["key"] == project_key), None) \
            or registry.github_of(project_key)
        return self._index_of(self.gh.get(project_key), slug)

    def _index_of(self, entry, slug):
        g = entry or {}
        data = g.get("data") or {}
        out = {}
        for pr in data.get("prs") if isinstance(data.get("prs"), list) else []:
            if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
                continue  # one odd row must not 500 the whole view
            rollup = pr.get("statusCheckRollup")
            out[pr["number"]] = {
                "number": pr["number"], "state": "DRAFT" if pr.get("isDraft") else "OPEN",
                "url": github.pr_url(slug, pr["number"]), "title": pr.get("title"), "branch": pr.get("headRefName"),
                "ci": self.CI_WORD.get(model.ci_mark(rollup), "NONE"),
                "review": pr.get("reviewDecision") or "PENDING",
                "mergedAt": None, "asOf": g.get("asOf"),
            }
        for pr in data.get("merged") if isinstance(data.get("merged"), list) else []:
            if not isinstance(pr, dict) or not isinstance(pr.get("number"), int):
                continue
            prev = out.get(pr["number"]) or {}
            out[pr["number"]] = {**prev, "number": pr["number"], "state": "MERGED", "url": github.pr_url(slug, pr["number"]),
                                 "title": pr.get("title"), "mergedAt": pr.get("mergedAt"),
                                 "ci": prev.get("ci", "NONE"), "review": prev.get("review", "PENDING"),
                                 "branch": prev.get("branch"), "asOf": g.get("asOf")}
        return out

    def _branch_for(self, ticket, branches):
        """The ticket's branch, by strong evidence only.

        1. `ticket.branch` — set by hand or from a linked PR's head branch
        2. a local branch whose leading segment IS the key (SV-056-x, claude/SV-056)

        A key merely mentioned inside a branch name ("fix-after-SV-056") is not
        evidence and is ignored. Returns None rather than a guess.
        """
        named = ticket.get("branch")
        if named:
            row = branches.get(named) or {}
            return {"name": named, "evidence": "ticket branch", "exists": bool(row),
                    "commits": row.get("commits"), "head": row.get("head"), "at": row.get("at"),
                    "countOk": row.get("countOk", False)}
        key = ticket["key"]
        for name, row in sorted(branches.items()):
            if self.tasks.pr_keys("", name) == [key]:
                return {"name": name, "evidence": "branch named for the ticket", "exists": True,
                        "commits": row.get("commits"), "head": row.get("head"), "at": row.get("at"),
                        "countOk": row.get("countOk", False)}
        return None

    def development(self, project=None):
        """Ticket → branch → commits → PR → CI → review → merge → verify → deploy.

        Every association is evidence ccd can point at: the ticket's own branch,
        a branch whose leading segment is the key, or a PR linked to the ticket
        (which the automation only links when the key LEADS its title or branch).
        Nothing is inferred from a key mentioned in passing, and `deploy` is
        always unknown because ccd observes no deployments.
        """
        ts = self._need_tasks()
        tickets = ts.list(project=project)
        links = ts.links_by_key("github", "pr")
        prs_by_project = {}
        rows = []
        recorded = self.pipeline.recorded(t["id"] for t in tickets) if self.pipeline is not None else {}
        for t in tickets:
            if t["project"] not in prs_by_project:
                prs_by_project[t["project"]] = self._pr_index(t["project"])
            prs = prs_by_project[t["project"]]
            own_slug = str(registry.github_of(t["project"]) or "").lower()
            pin = self.pipeline.pin_of(t["key"]) if self.pipeline is not None else None
            branches = (self.git.get("branches") or {}).get(t["project"]) or {}
            branch = self._branch_for(t, branches)
            def record(ref, title=None):
                num = ref.rsplit("#", 1)[-1]
                # CC-071: a link is looked up in the index of its own repository, never by number alone
                # (jay-dev#10 is not CommandCenter#10).
                lslug = ref.rpartition("#")[0].lower()
                if lslug == own_slug:
                    rec = prs.get(int(num)) if num.isdigit() else None
                elif lslug in self.gh_repos:
                    rec = self._index_of(self.gh_repos[lslug], ref.rpartition("#")[0]).get(int(num)) \
                        if num.isdigit() else None
                else:
                    rec = None
                return rec or {"number": int(num) if num.isdigit() else None, "state": "UNKNOWN",
                               "url": github.pr_ref_url(ref), "title": title, "ci": "NONE",
                               "review": "PENDING", "mergedAt": None, "branch": None, "asOf": None}

            linked = [record(link["ref"], link["title"]) for link in links.get(t["key"]) or []]
            pr = linked[0] if linked else None
            if pin:
                pinned = [x for x, l in zip(linked, links.get(t["key"]) or []) if l["ref"].lower() == pin.lower()]
                # CC-071 (Codex round 5): the pin is durable but its display link can be removed; the ticket's
                # PR is still the pin, never whichever unrelated link is left.
                pr = pinned[0] if pinned else record(pin)
            merged = bool(pr and pr["state"] == "MERGED")
            if merged:
                merge = "MERGED"
            elif t["status"] == "READY_TO_MERGE":
                merge = "WAITING FOR JAY"
            elif t["status"] == "BLOCKED":
                merge = "BLOCKED"
            else:
                merge = None
            verify = {"VERIFYING": "PENDING", "DONE": "DONE"}.get(t["status"])
            active = t["status"] in ("IN_PROGRESS", "IN_REVIEW", "READY_TO_MERGE", "VERIFYING")
            if not (branch or pr or active):
                continue
            rows.append({
                "key": t["key"], "project": t["project"], "title": t["title"], "status": t["status"],
                "priority": t["priority"], "assignee": t["assignee"], "flags": t["flags"],
                "updatedAt": t["updatedAt"],
                "branch": branch, "prs": linked, "pr": pr,
                "commits": (branch or {}).get("commits"),
                "ci": pr["ci"] if pr else None,
                "review": pr["review"] if pr else None,
                "merge": merge, "verify": verify, "deploy": None,
                "roles": (recorded.get(t["id"]) or {}).get("roles") or {},
                "pipelineReview": (recorded.get(t["id"]) or {}).get("review"),
            })
        rows.sort(key=lambda r: (-tasks_mod.STATUSES.index(r["status"]) if r["status"] in tasks_mod.STATUSES else 0,
                                 r["key"]))
        return {"rows": rows, "seq": self.seq, "gitAsOf": self.git.get("asOf"),
                "stages": list(self.DEV_STAGES),
                "notes": ["Associations use strong evidence only: the ticket's branch, a branch whose leading "
                          "segment is the key, or a PR linked to the ticket. A key mentioned in passing is not "
                          "an association.",
                          "deploy is always unknown: ccd observes no deployments."]}

    BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,200}$")

    def dev_commits(self, key, limit=50):
        """The commits on a ticket's branch that its base branch lacks: sha, subject, author, time, URL.
        Read-only `git log` in the registered checkout; nothing is fetched."""
        return self.dev_commits_run(self.dev_commits_plan(key, limit))

    def dev_commits_plan(self, key, limit=50):
        dev = self.development()
        row = next((r for r in dev["rows"] if r["key"] == str(key).upper()), None)
        if not row:
            raise ActionError(404, f"no development activity for {key}")
        branch = (row.get("branch") or {}).get("name") or ((row.get("pr") or {}).get("branch"))
        root = registry.root_of(row["project"])
        cfgp = next((p for p in self.cfg["projects"] if p["key"] == row["project"]), {})
        base = cfgp.get("branch") or "main"
        slug = cfgp.get("repo") or registry.github_of(row["project"])
        out = {"key": row["key"], "branch": branch, "base": base, "commits": [],
               "branchUrl": github.branch_url(slug, branch) if branch else None}
        return {"out": out, "root": root, "slug": slug, "limit": int(limit)}

    def dev_commits_run(self, plan):
        out, root, slug, limit = plan["out"], plan["root"], plan["slug"], plan["limit"]
        branch, base = out["branch"], out["base"]
        if not branch or not root or not self.BRANCH_RE.match(branch) or not self.BRANCH_RE.match(base):
            return out
        try:
            r = subprocess.run(["git", "-C", root, "log", f"--max-count={int(limit)}", "--no-color",
                                "--format=%H%x1f%s%x1f%an%x1f%at", f"refs/heads/{base}..refs/heads/{branch}", "--"],
                               capture_output=True, text=True, timeout=8, check=False)
        except (OSError, subprocess.TimeoutExpired):
            out["error"] = "git log failed"
            return out
        if r.returncode != 0:
            out["error"] = "branch not found locally"
            return out
        for line in r.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) != 4:
                continue
            sha, subject, author, at = parts
            out["commits"].append({"sha": sha, "short": sha[:7], "message": subject[:300], "author": author[:100],
                                   "at": int(at) if at.isdigit() else None, "url": github.commit_url(slug, sha)})
        return out

    def workspace_projects(self):
        """Every registered project the Workspace can open: identity, root, branch, coordinator.
        Roots come from the registry only."""
        views = {v["key"]: v for v in (self.snap or {}).get("projects") or []}
        out = []
        for key, reg in sorted(registry.PROJECTS.items()):
            root = reg.get("root")
            branch = None
            if root and os.path.isdir(root):
                try:
                    r = subprocess.run(["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                                       text=True, timeout=3, check=False)
                    branch = r.stdout.strip() if r.returncode == 0 else None
                except (OSError, subprocess.TimeoutExpired):
                    branch = None
            coord = (views.get(key) or {}).get("coordinator") or None
            state = (views.get(key) or {}).get("coordinatorState") or None
            out.append({"key": key, "name": reg["name"], "prefix": reg["prefix"], "root": root,
                        "exists": bool(root and os.path.isdir(root)), "branch": branch,
                        "github": github.identity(reg.get("github") or ""),
                        "coordinator": {"id": coord.get("pane_id"), "name": coord.get("agent_name") or coord.get("label"),
                                        "status": coord.get("status"), "cwd": coord.get("cwd")} if coord else None,
                        # ready | found (adopt) | multiple (pick one) | none — from the one resolver
                        "coordinatorState": {k: state[k] for k in ("state", "how", "candidates")} if state else
                                            {"state": "none", "how": None, "candidates": []}})
        return {"projects": out}

    def task_context(self, key):
        ctx = self._wrap(self._need_tasks().context, key)
        t = ctx["ticket"]
        coord = (self.snap or {}).get("coordinators", {}).get(t["project"]) if self.snap else None
        ctx["coordinator"] = coord
        if self.pipeline is not None:
            w = self.pipeline.work(t["key"])
            extra = []
            for q in w["questions"]:
                extra.append(f"question: {q['text']} → {q['answer']}" if q["answer"] else f"open question: {q['text']}")
            cp = w.get("checkpoint")
            if cp:
                extra.append(f"checkpoint ({cp.get('frm') or '—'} → {cp.get('to')}): commit {cp.get('commit') or '—'}; "
                             f"remaining: {cp.get('remaining') or '—'}")
            if w.get("writer"):
                extra.append(f"worktree writer: {w['writer']}")
            if extra:
                ctx["brief"] += "\n\n" + "\n".join(extra)
            ctx["session"] = self.task_session(t["key"])
            # So the Task Room's Claude pane can attach (coordid.task_session matches the herdr name or pane label).
            # CC-103: the old example named no target and could be read as the reader's own pane.
            ctx["brief"] += (f"\n\nTask session: work {t['key']} in its own Claude session. Start Claude in a new herdr "
                             f"pane, then name that new agent {t['key'].lower()} (herdr agent rename <new pane> "
                             f"{t['key'].lower()}); Command Center's Task Room attaches to that name. The project lead "
                             f"(canonical name {coordid.canonical_name(t['project'])}) never renames its own agent or "
                             f"pane: Command Center finds it by its recorded session, then by that name. Ask Jay "
                             f"questions with python -m ccd.pipeline_cli ask {t['key']} --role coordinator "
                             f"--question \"…\" — his answers come back into that session. For a decision, give 2 or 3 "
                             f"--option values and recommend one: --recommend N --why \"…\".")
            held = self.pipeline.held(t["key"])
            if held:
                ctx["brief"] += (f"\n\nWaits for Jay: open question(s) or decision(s) on "
                                 f"{', '.join(sorted({h['ref'] for h in held}))[:200]}. Do not start implementing "
                                 f"{t['key']} until he has answered; take another task meanwhile.")
        ctx["dispatchable"] = bool(coord) and t["project"] in set(
            self.cfg.get("dispatch_projects") or ("samvision", "gauzemate"))
        return ctx

    def task_create(self, body, actor="jay", actor_token=None):
        ts = self._need_tasks()
        if not isinstance(body, dict):
            raise ActionError(400, "body must be an object")
        if "fromMessage" in body:
            return self._task_create_requested(ts, body, actor, actor_token)
        # Only ticket fields. `number` (import-only) and anything else are refused, not passed on.
        extra = set(body) - {"project", "title"} - CREATE_FIELDS
        if extra:
            raise ActionError(400, f"cannot set {', '.join(sorted(extra))} on create")
        # CC-183 (found in the CC-138 security review): a new ticket is always untracked, so creating it in
        # IN_PROGRESS would skip start the same way a manual edit does. Create has no Developer Unlock.
        if body.get("status") == "IN_PROGRESS":
            raise ActionError(409, "a new ticket is not started: it reaches IN_PROGRESS only through start")
        fields = {k: v for k, v in body.items() if k in CREATE_FIELDS}
        if actor != "jay":
            project = str(body.get("project") or "")
            self._not_paused(project, "agent work")
            self.budget_gate("create", project, {}, actor)
        ticket, changes = self._wrap(ts.create, str(body.get("project") or ""), body.get("title"), actor, **fields)
        self._task_event("task.created", ticket, f"created · {ticket['title']}", {"status": ticket["status"]})
        return self._with_work([ticket])[0]

    def _task_create_requested(self, tasks, body, actor, actor_token):
        if set(body) - {"project", "title", "description", "fromMessage"}:
            raise ActionError(400, "A message request accepts only project, title, description and fromMessage.")
        project = body.get("project")
        if not isinstance(project, str) or project not in REQUEST_PROJECTS or registry.class_of(project) != "own":
            raise ActionError(403, "Backlog requests are limited to owned GYST and Command Center projects.")
        if registry.paused(project):
            raise ActionError(403, "The requested project is paused.")
        if actor != self.lead_actor(project):
            raise ActionError(403, "Only this project's lead can file a message request.")
        hit = self.actor_tokens.lookup(actor_token) if actor_token and self.actor_tokens else None
        if not hit or hit["kind"] != "agent" or hit["actor"] != actor or hit["project"] != project:
            raise ActionError(403, "Supply an actor token for this project's lead, scoped to this project.")
        # The same hold that stops an agent creating any other ticket, before anything is read or written (CC-093).
        self.budget_gate("create", project, {}, actor)
        raw = body["fromMessage"]
        # Reject types int() would silently coerce, such as floats and booleans.
        if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,19}", raw):
            raw = int(raw)
        if type(raw) is not int or not 0 < raw < chat_mod.ID_MAX:
            raise ActionError(403, "The source must be a valid message ID.")
        if self.chat is None:
            raise ActionError(403, "The source message cannot be checked because Messages is unavailable.")
        try:
            message = self.chat.get(raw)
        except chat_mod.ChatError:
            raise ActionError(403, "The source message could not be found.") from None
        if message["conversation"] != project:
            raise ActionError(403, "The source message is in another conversation.")
        if message["side"] != "jay" or message["author"] != "jay":
            raise ActionError(403, "The source message was not sent by Jay.")
        if message["via"] not in ("slack", "app"):
            raise ActionError(403, "The source message must come from Slack or Messages.")
        ref = message.get("ref") or ""
        direct = chat_mod.REQUEST_SOURCE_REF
        # Plan requirement 4 (CC-093): a thread reply ("direct-jay:<ticket>") or a Messages reply (replyTo) answers
        # something already filed or asked, and a bare approve is an answer; none of them is a new request.
        if ref != direct or message.get("replyTo") is not None:
            raise ActionError(403, "The source was not a verified direct message from Jay.")
        # Under four words is an answer ("1", "approve it"), whatever it says; the open-question rule is applied
        # when the message arrives and stored in its ref (Daemon._may_be_request), so an old row cannot bypass it here.
        if len(message["text"].split()) < 4:
            raise ActionError(403, "The source is an answer, not a request. Ask Jay one multiple-choice question.")
        source_text = message["text"].strip()
        if not source_text:
            raise ActionError(403, "The source message contains no request text.")
        title, description = body.get("title"), body.get("description", "")
        if not isinstance(title, str) or not isinstance(description, str):
            raise ActionError(400, "Supply a title and a text description for the request.")
        # The ticket carries the lead's summary and a reference, never a verbatim copy of the source.
        # Letters and digits in any language count; case, spacing and punctuation do not, and the two fields are also
        # read as one so a message split across title and description is caught (CC-093 review).
        squash = lambda t: " ".join(re.sub(r"[\W_]+", " ", t).split()).casefold()  # noqa: E731
        wanted = squash(source_text)
        if any(wanted in squash(t) for t in (title, description, f"{title} {description}")):
            raise ActionError(400, "Summarize the request without copying the source message.")
        ticket = self._wrap(tasks.create_requested, project, title, description, actor, project, raw)
        self._task_event("task.created", ticket, "created from a message",
                         {"fromMessage": raw, "conversation": project})
        return self._with_work([ticket])[0]

    # What decides a pipeline ticket's gates and stage. On a ticket in the pipeline these move
    # only through pipeline steps — or by Jay with Developer Unlock, as an explicit override.
    GATE_FIELDS = {"labels", "type", "flags", "archived"} | set(tasks_mod.FLAGS)

    def task_update(self, key, body, actor="jay", developer=False):
        if actor == pipeline_mod.SECURITY_ENGINEER:      # CC-167: a sign-off seat edits no ticket field
            raise ActionError(403, "the security engineer records a sign-off only; it edits no ticket")
        if (self.budget_holds_on and actor != "jay" and isinstance(body, dict)
                and self.tasks is not None and self.tasks.exists(key)):
            ticket = self.tasks.get(key)
            self.budget_gate("edit", ticket["project"], ticket, actor, fields=body)
        if isinstance(body, dict) and self.pipeline is not None and self.tasks.exists(key):
            w = self._wrap(self.pipeline.work, key)
            owner = actor == "jay" and developer
            # The same rule as Pipeline.participating(): a plan, a recorded review, or an open gate.
            if self.pipeline.participating(key) or w["gate"]:
                if "status" in body and not owner:
                    raise ActionError(409, f"{w['key']} is in the pipeline: its status moves through pipeline steps "
                                           f"(or Jay with Developer Unlock)")
                # What decides a gate (labels, type, flags, archive) is fixed once a ticket is in the
                # pipeline — not only while a gate is open — or a flag could be dropped before its gate.
                if set(body) & self.GATE_FIELDS and not owner:
                    raise ActionError(409, f"{w['key']} is in the pipeline: its labels, type, flags and archive "
                                           f"change only with Jay's Developer Unlock")
            # CC-183 (found in the CC-138 security review): an untracked ticket fell through to TaskStore.update
            # and could be set IN_PROGRESS without start. Placed after the block above so tracked tickets keep
            # their own message; a no-op (already IN_PROGRESS) is not refused.
            elif body.get("status") == "IN_PROGRESS" and not owner and w["status"] != "IN_PROGRESS":
                raise ActionError(409, f"{w['key']} is not tracked by the pipeline: it reaches IN_PROGRESS only "
                                       f"through start (intake, plan, technical review, then pipeline_cli start), "
                                       f"or by Jay with Developer Unlock")
        ticket, changes = self._wrap(self._need_tasks().update, key, body, actor)
        self._announce(ticket, changes, teardown=actor == "jay" and developer)
        return self._with_work([ticket])[0]

    # ---------- the ticket pipeline (plans/TICKET-PIPELINE-V1.md) ----------

    PIPELINE_OPS = ("plan", "start", "review", "verify", "confirm", "handoff", "block", "role", "finding",
                    "ask", "replan", "rework", "evidence", "writer", "deploy-request", "deployed", "stale", "ui-review",
                    "intake", "criteria", "plan-review", "user-check", "close", "deploy-plan", "reply", "link", "parent")

    def task_work(self, key):
        self._need_tasks()
        w = self._wrap(self.pipeline.work, key)
        w["session"] = self.task_session(w["key"])
        w["project"] = self.tasks.get(w["key"])["project"]
        # CC-140: worked out by the receipt pass (git is never run on a read); None until that pass has run.
        w["liveBuild"] = self._live["build"]
        for r in w.get("liveReleases") or []:
            r["liveNow"] = self._live["contains"].get(r["sha"])
        return w

    def _repo_entry(self, project, slug):
        """The GitHub poll entry for a repository: the project's own, or one pinned from outside (CC-071)."""
        if slug.lower() == str(registry.github_of(project) or "").lower():
            return self.gh.get(project)
        return self.gh_repos.get(slug.lower())

    def _ticket_prs(self, ticket):
        """CC-071: the one function that says which PRs a ticket has, for review, user check, rework, auto-merge and
        Merge ready alike, as pipeline PR states.

        Pinned: only the pin, and only when this ticket owns it and its repository was polled in this process, the
        poll succeeded and listed the PR open (never stored data, never a failed poll). Unpinned: the linked PRs
        the last poll of its project saw open, as before, except PRs another ticket's pin owns."""
        pin = self.pipeline.pin_of(ticket["key"]) if self.pipeline is not None else None
        if pin:
            slug = pin.rpartition("#")[0]
            entry = self._repo_entry(ticket["project"], slug)
            if self.pipeline.pins().get(pin.lower()) != ticket["key"] or not entry or entry.get("error") is not None \
                    or not entry.get("asOf") or entry["asOf"] < self.started:
                return []
            target = (self._project(ticket["project"]) or {}).get("branch") or "main"
            for pr in (entry.get("data") or {}).get("prs") or []:
                if isinstance(pr, dict) and f"{slug}#{pr.get('number')}".lower() == pin.lower():
                    if pr.get("baseRefName") and pr["baseRefName"] != target:
                        return []  # CC-110: a retargeted pin is not held for Merge ready; the poll alerts once
                    return [self._pr_of(pin, pr)]
            return []
        g = (self.gh.get(ticket["project"]) or {}).get("data") or {}
        refs = {link["ref"] for link in ticket.get("links") or [] if link.get("provider") == "github" and link.get("kind") == "pr"}
        repo = next((p.get("repo") for p in self.cfg["projects"] if p["key"] == ticket["project"]), None) \
            or registry.github_of(ticket["project"])
        owned = self.pipeline.pins() if self.pipeline is not None else {}
        out = []
        target = (self._project(ticket["project"]) or {}).get("branch") or "main"
        for pr in g.get("prs") if isinstance(g.get("prs"), list) else []:
            if pr.get("baseRefName") and pr["baseRefName"] != target:
                continue
            ref = f"{repo}#{pr.get('number')}"
            if ref in refs and ref.lower() not in owned:
                out.append(self._pr_of(ref, pr))
        return out

    @staticmethod
    def _pr_of(ref, pr, seq=None):
        ci = model.ci_mark(pr.get("statusCheckRollup"))
        out = {"ref": ref, "head": pr.get("headRefOid") or "", "ciGreen": ci in ("✓", "–"),
               "ciNone": ci == "–", "draft": bool(pr.get("isDraft"))}
        # CC-104 c7: the changed files read in the same poll node as the head, so they belong to that head; a poll
        # without them (or cut short) gives no list and the user check cannot assume a lower proof requirement.
        if isinstance(pr.get("files"), list):
            out.update(files=pr["files"], filesComplete=pr.get("filesComplete") is True)
        # CC-112 c2: the poll's own order. `seq` is when ccd stored the GitHub result this node came from (a float
        # that only grows, kept with the ticket so it survives a restart); sync_pr and poll_fresh drop a node that is
        # not newer than the last one applied for the PR. A timestamp GitHub puts on the PR can tie, so it is not used.
        if isinstance(seq, (int, float)) and not isinstance(seq, bool):
            out["seq"] = seq
        return out

    def _open_prs(self, ticket):
        return self._ticket_prs(ticket)

    def _pr_state(self, ticket):
        prs = self._ticket_prs(ticket)
        return prs[0] if len(prs) == 1 else None

    def task_work_op(self, key, op, body, actor="jay", developer=False, pr_seen=None, linked=None):
        """One pipeline step. Owner gates (confirm) need Jay with Developer Unlock; the rest any token holder,
        recorded under the actor it states (X-CCD-Actor: agent:<role>)."""
        self._need_tasks()
        if op not in self.PIPELINE_OPS:
            raise ActionError(404, f"unknown pipeline step {op}")
        # CC-167: before the paused check, budget gate and metering, so a refused step costs and records nothing.
        if actor == pipeline_mod.SECURITY_ENGINEER and op not in pipeline_mod.SIGNOFF_OPS:
            raise ActionError(403, "the security engineer records a sign-off (role, evidence, finding); it cannot "
                                   "move a stage, review, link or merge")
        # CC-234 c3: api.py reads a missing X-CCD-Actor as jay; on an agent seat's step only Developer Unlock proves him.
        # Same place as the check above: before the paused skip, the budget gate and metering.
        self._wrap(pipeline_mod.Pipeline.agent_seat_actor, op, actor, developer)
        ticket = self.tasks.get(key) if actor != "jay" and self.tasks.exists(key) else None
        if ticket is not None:
            self._not_paused(ticket["project"], "agent work")
        if not isinstance(body, dict):
            raise ActionError(400, "body must be an object")
        pl = self.pipeline
        meta = {"model": body.get("model"), "session": body.get("session")}
        # CC-086: a budget refusal must happen before metering or recording any step.
        if ticket is not None and op in ("start", "role", "intake", "rework", "replan", "criteria"):
            self.budget_gate(op, ticket["project"], ticket, actor, model=meta["model"], fields=body if op in ("intake", "criteria") else None)
        # CC-072: a review is metered only after Pipeline.review accepted it (below), so a refused review
        # (400/409) writes no usage row. The other steps keep their order: metering first, as before.
        if "usage" in body and op != "review":
            self._meter_report(key, op, actor, body)
        if op == "plan":
            r = self._wrap(pl.plan, key, body.get("plan"), actor, **meta)
        elif op == "link":
            r = self._wrap(pl.link, key, body.get("pr"), actor)
        elif op == "parent":
            r = self._wrap(pl.parent, key, body.get("parent"), actor)
        elif op == "start":
            proj = self.tasks.get(key)["project"] if self.tasks.exists(key) else None
            base = next((p.get("branch") for p in self.cfg["projects"] if p["key"] == proj), None)
            r = self._wrap(pl.start, key, body.get("branch"), body.get("worktree"), actor, base=base, **meta)
        elif op == "review":
            t = self._wrap(self.tasks.get, key)
            if len(self._open_prs(t)) > 1:
                raise ActionError(409, f"{t['key']} has several open PRs linked; one PR per ticket review")
            r = self._wrap(pl.review, key, body.get("verdict"), body.get("head"), actor, body.get("findings") or [],
                           pr=self._pr_state(t), **meta)
            if "usage" in body:
                self._meter_report(key, op, actor, body)   # never raises: a metering error leaves the review standing
        elif op == "verify":
            r = self._wrap(pl.verify, key, body.get("result"), body.get("evidence"), actor, developer=developer, **meta)
        elif op == "confirm":
            if not developer:
                raise ActionError(403, "Developer Unlock required")
            # A live-deploy approval from the ticket's gate is marked "jay:gate": the message asks Claude to
            # PREPARE and wait for Jay in the pane (GATE_DEPLOY_TEMPLATE), like Go Live.
            r = self._wrap(pl.confirm, key, body.get("gate"), actor,
                           "gate" if body.get("gate") == "deploy" else None, urgent=body.get("urgent") is True)
        elif op == "handoff":
            r = self._wrap(pl.handoff, key, body, actor, pr_seen=pr_seen, linked=linked,
                           session=body.get("session"), developer=developer)
        elif op == "block":
            explain = body.get("explain") if isinstance(body.get("explain"), dict) else \
                {k: body.get(k) for k in pl.EXPLAIN if body.get(k)}
            r = self._wrap(pl.block, key, body.get("reason"), actor, explain or None, body.get("owner"))
        elif op == "role":
            r = self._wrap(pl.role, key, body.get("role"), actor, developer=developer, **meta)
        elif op == "finding":
            r = self._wrap(pl.finding, key, body.get("finding"), actor, body.get("source") or "review")
        elif op == "ask":
            r = self._wrap(pl.ask, key, body.get("questions"), actor)
        elif op == "replan":
            r = self._wrap(pl.replan, key, body.get("reason"), actor)
        elif op == "rework":
            r = self._wrap(pl.rework, key, body.get("reason"), actor,
                           open_prs=self._open_prs(self._wrap(self.tasks.get, key)))
        elif op == "evidence":
            r = self._wrap(pl.evidence, key, body.get("kind"), body.get("ref"), body.get("note"), actor, body.get("stage"),
                           body.get("session"), head=body.get("head"), result=body.get("result"), developer=developer)
        elif op == "writer":
            r = self._wrap(pl.writer, key, body.get("owner"), actor, body.get("checkpoint"))
        elif op == "stale":
            r = self._wrap(pl.stale, key, body.get("reason"), actor)
        elif op == "ui-review":
            # CC-163 review 2: api.py reads a missing X-CCD-Actor as "jay", so only Developer Unlock proves Jay for off.
            if body.get("value") == "off" and not developer:
                raise ActionError(403, "Developer Unlock required to turn needs:ui-review off")
            r = self._wrap(pl.ui_review, key, body.get("value"), actor, body.get("session"))
        elif op == "intake":
            r = self._wrap(pl.intake, key, body.get("size"), body.get("criteria"), actor, body.get("requirements"),
                           body.get("parent"), body.get("priority"), body.get("due"))
        elif op == "criteria":
            r = self._wrap(pl.define, key, actor, body.get("criteria"), body.get("requirements"), body.get("size"),
                           developer=developer, priority=body.get("priority"), due=body.get("due"),
                           base=body.get("base"))
        elif op == "plan-review":
            r = self._wrap(pl.plan_review, key, body.get("verdict"), actor, body.get("note"), body.get("blast"),
                           body.get("tests"), body.get("size"), tier=body.get("tier"),
                           tier_reason=body.get("tierReason"), **meta)
        elif op == "user-check":
            t = self._wrap(self.tasks.get, key)
            if len(self._open_prs(t)) > 1:
                raise ActionError(409, f"{t['key']} has several open PRs linked; one PR per user check")
            r = self._wrap(pl.user_check, key, body.get("result"), body.get("head"), actor, body.get("note"),
                           body.get("criteria"), pr=self._pr_state(t), open_prs=self._open_prs(t),
                           proof=body.get("proof"), **meta)
        elif op == "close":
            r = self._wrap(pl.close, key, body.get("note"), actor)
        elif op == "deploy-plan":
            r = self._wrap(pl.deploy_plan, key, body.get("summary"), actor)
        elif op == "reply":
            r = self._wrap(pl.reply, key, body.get("text"), actor)
        elif op == "deploy-request":
            self._broker_ticket("deploy.request", key, body.get("env"))
            r = self._wrap(pl.deploy_request, key, body.get("env"), body.get("what"), body.get("verification"), actor)
        else:
            self._broker_ticket("deploy.record", key, body.get("env"))
            r = self._wrap(pl.deployed, key, body.get("env"), body.get("result"), body.get("evidence"), actor)
        self._pipeline_result(*r, actor=actor)
        return self.task_work(key)

    # What the task Claude session is told after a step that changes its course. Best effort: an
    # idle session gets it at once; otherwise the step stands and the UI offers to resend.
    def _nudge_text(self, key, op, body, work):
        if op == "rework":
            return (f"Jay sent {key} back to implementation: {body.get('reason')}. Fix it in this session (same "
                    f"worktree), then push the fix; ccd moves it back to review on the new head.")
        if op == "replan":
            return (f"Jay moved {key} back to planning: {body.get('reason')}. Re-plan with Opus, record the revised plan "
                    f"and acceptance criteria (python -m ccd.pipeline_cli plan {key} …), and continue only after it is accepted.")
        if op == "confirm" and body.get("gate") == "deploy" and (work.get("deploy") or {}).get("approvedAt"):
            if str((work.get("deploy") or {}).get("approvedBy") or "").endswith(":slack"):
                return SLACK_DEPLOY_TEMPLATE.format(key=key)
            return GATE_DEPLOY_TEMPLATE.format(key=key)
        if op == "confirm" and body.get("gate") == "failure":
            if work.get("gate") == "plan":
                # CC-191: the block replaced Jay's plan gate (CC-179); it is back, and handoff and start wait for him.
                return (f"Jay cleared the blocker on {key}, but his plan approval is still open: handoff and start "
                        f"wait for it. Do not continue until he approves the plan.")
            return f"Jay cleared the blocker on {key}. Continue from {work.get('stage') or 'the blocked stage'}."
        if op == "confirm" and body.get("gate") == "plan":
            # CC-191 c3: a plan gate raised in build or review (CC-179) leaves the ticket where it is, so "Start
            # implementation" is true only for the ticket that was waiting at Ready to Implement.
            status = work.get("status")
            if status == "READY_TO_IMPLEMENT":
                return f"Jay approved the plan for {key}. Start implementation (pipeline_cli start {key})."
            if status == "IN_PROGRESS":
                return (f"Jay approved the raised plan for {key}; it stays In Progress. Carry on in this worktree; "
                        f"handoff is open again.")
            if status in ("IN_REVIEW", "READY_TO_MERGE"):
                return (f"Jay approved the raised plan for {key}; it stays in review. Wait for the user check and "
                        f"code review; do not start again.")
            return f"Jay approved the plan for {key}; it stays {status}."
        if op == "writer" and body.get("owner") == "claude" and isinstance(body.get("checkpoint"), dict):
            # A FIXED line: the checkpoint's free text is never typed into Claude; Claude reads it as data.
            return (f"You now own the {key} worktree. Read the handover checkpoint with "
                    f"`python -m ccd.pipeline_cli work {key}` and resume from the current state; do not restart the "
                    f"implementation.")
        return None

    async def task_work_op_async(self, key, op, body, actor="jay", developer=False):
        pr_seen = None
        # CC-234 c3: before the GitHub reads below too, so a refused handoff costs nothing (task_work_op checks again).
        self._wrap(pipeline_mod.Pipeline.agent_seat_actor, op, actor, developer)
        if op == "handoff" and isinstance(body, dict) and body.get("pr") is not None and self.tasks is not None \
                and self.tasks.exists(key):
            # CC-194: the one GitHub read a handoff with `pr` makes, after the checks that need no GitHub data. A
            # failed or timed-out read refuses the pin (503) before anything is written; the developer resends
            # without --pr. gh runs with its own sign-in in a worker thread, never with ccd's token.
            if actor == pipeline_mod.SECURITY_ENGINEER:
                raise ActionError(403, "the security engineer records a sign-off; it cannot pin a PR")
            project = self.tasks.get(key)["project"]
            self._not_paused(project, "agent work")
            canon, num = self._wrap(pipeline_mod.Pipeline.handoff_pr_precheck, actor, body, project)
            try:
                pr_seen = await asyncio.to_thread(
                    self._gh_json, ["gh", "pr", "view", num, "--repo", canon.rpartition("#")[0], "--json",
                                    "state,headRefOid,headRefName,title,isCrossRepository"])
            except (OSError, ValueError):
                # No error text in the reply: this function is under the notify error-text guard (CC-106).
                raise ActionError(503, f"could not read {canon} from GitHub; nothing was written: "
                                       f"hand off again, or without --pr")
            if not isinstance(pr_seen, dict):
                raise ActionError(503, f"GitHub gave no PR for {canon}; nothing was written")
        linked = None
        if op == "handoff" and isinstance(body, dict) and body.get("pr") is None and self.tasks is not None \
                and self.tasks.exists(key) and isinstance(body.get("head"), str) \
                and pipeline_mod.SHA_RE.fullmatch(body["head"]):
            # CC-223: fullmatch, as $ matches before a final newline; a "<sha>\n" head skips the GitHub read and the
            # handoff op refuses it with its existing 400.
            linked = await self._handoff_linked(key, body["head"], actor)
        work = self.task_work_op(key, op, body, actor, developer, pr_seen=pr_seen, linked=linked)
        if op == "reply":
            # The agent's answer to Jay's question from Slack goes back to the thread he asked in.
            posted = False
            if self.notifier is not None:
                try:
                    posted = await self.notifier.agent_reply(work["key"], self.tasks.get(work["key"])["project"],
                                                             body.get("text"))
                except Exception as e:  # noqa: BLE001 — the reply is recorded; Slack being down must not lose it
                    # Class only, no traceback: the error can quote Slack's answer or the reply's own words (CC-106).
                    from .notify import error_line
                    log.warning("notify: agent reply failed: %s", error_line(e))
            return dict(work, posted=posted)
        # Jay's steps reach Claude only with Developer Unlock (typing into Claude is a developer action). The one
        # agent-initiated delivery is a writer handover WITH a checkpoint: one fixed sentence (no free text), to
        # the task session only.
        text = self._nudge_text(work["key"], op, body or {}, work) \
            if (actor == "jay" and developer) or op == "writer" else None
        if text:
            delivered, reason = await self._nudge_task(work["key"], text)
            work = dict(work, nudge={"delivered": delivered, "reason": reason})
        return work

    async def _handoff_linked(self, key, head, actor):
        """CC-178: the PRs a handoff's --head is checked against, as [{ref, head}] (None: nothing to check).

        The poll's head can be up to a poll interval behind a push, and CC-210 expects a handoff head to arrive
        before the poll, so a head that differs from the poll's is confirmed with ONE fresh gh read and only a
        head GitHub also disagrees with is refused. Several unpinned PRs get no fresh read: any of their heads
        passes. The refusals that need no GitHub data run first, as for CC-194."""
        if actor == pipeline_mod.SECURITY_ENGINEER:
            raise ActionError(403, "the security engineer records a sign-off; it cannot hand off")
        ticket = self.tasks.get(key)
        self._not_paused(ticket["project"], "agent work")
        prs = self._ticket_prs(ticket)
        pin = self.pipeline.pin_of(key) if self.pipeline is not None else None
        if not prs and pin:
            prs = [{"ref": pin, "head": ""}]     # pinned, not seen open since restart: the pin is still the target
        targets = [{"ref": p["ref"], "head": p.get("head") or ""} for p in prs]
        if len(targets) != 1 or targets[0]["head"] == head:
            return targets or None
        ref = targets[0]["ref"]
        try:
            seen = await asyncio.to_thread(
                self._gh_json, ["gh", "pr", "view", ref.rpartition("#")[2], "--repo", ref.rpartition("#")[0],
                                "--json", "headRefOid"])
        except (OSError, ValueError):
            # CC-178: no gh/OS error text may reach the reply (CC-106 concern: it can quote command output). Safe
            # because the exception is never bound and the 503 text is fixed; the CC-106 guard only scans
            # task_work_op_async, so test_a_failed_fresh_read_refuses_with_503_and_writes_nothing is what proves it.
            raise ActionError(503, f"could not read {ref} from GitHub; nothing was written: "
                                   f"hand off again, or without --head")
        fresh = seen.get("headRefOid") if isinstance(seen, dict) else None
        if not isinstance(fresh, str) or not pipeline_mod.SHA_RE.fullmatch(fresh):
            raise ActionError(503, f"GitHub gave no head for {ref}; nothing was written: "
                                   f"hand off again, or without --head")
        return [{"ref": ref, "head": fresh}]

    # ---------- the delivery flow (ccd/flow.py) ----------

    def flow_state(self):
        """GET /api/flow: per project, its seats (who is in each), the tickets in flight and how many are in
        investigate and build. `max` is null: there is no limit (Jay, 2026-11-26)."""
        self._need_tasks()
        pl = self.pipeline
        coords = (self.snap or {}).get("coordinators") or {}
        out = []
        for p in self._projects():
            key = p["key"]
            flying = pl.in_flight(key)
            lead = coords.get(key) or {}
            seats = [{"seat": "lead", "session": lead.get("paneId") or None, "ticket": None, "stage": None,
                      "since": None}]
            held = {}
            for t, _w, fl, _h in flying:
                h = fl["holder"]
                if h and h["seat"] in flow_mod.SEATS:
                    held.setdefault(h["seat"], []).append({"seat": h["seat"], "session": h["session"], "ticket": t["key"],
                                                           "stage": fl["stage"], "since": h["since"]})
            for seat in flow_mod.SEATS[1:]:
                rows = sorted(held.get(seat) or [], key=lambda r: r["since"] or 0)
                seats += rows or [{"seat": seat, "session": None, "ticket": None, "stage": None, "since": None}]
            in_flight = [{"key": t["key"], "title": t["title"], "size": fl["size"], "stage": fl["stage"],
                          "route": fl["route"],
                          "holder": fl["holder"], "waitingOn": fl["waitingOn"], "stale": fl["stale"],
                          "parent": t.get("parent"), "children": {"total": t["subtasks"]["total"],
                                                                  "done": t["subtasks"]["done"]}}
                         for t, _w, fl, _h in flying]
            out.append({"key": key, "name": p.get("name") or key, "seats": seats, "inFlight": in_flight,
                        "limits": {"investigate": {"used": len(pl.investigating(key, flying=flying)),
                                                   "max": None},
                                   "build": {"used": pl.lanes(key), "max": None}}})
        return {"projects": out}

    def release_state(self, now=None):
        """GET /api/release: the window (with its next start), the merge cutoff, and live per project. CC-128:
        commandcenter alone also carries `autoDeploy` (on, the enabling audit row, why it is off if its record is bad).
        That read walks only the audit rows that are new; PUT and startup walk the full chain."""
        keys = [p["key"] for p in self._projects()]
        out = self.releases.public(keys, _now() if now is None else now)
        # CC-081: the automatic release dry run's record (the kv ledger only, no file or git read).
        out["autoRelease"] = self.auto_release.public(keys) if self.auto_release is not None else \
            {"mode": autorelease_mod.OFF, "stopped": None, "projects": {}}
        ad = self._autodeploy()
        if ad is not None and autodeploy_mod.PROJECT in out["projects"]:
            st = ad.switch.read()
            out["projects"][autodeploy_mod.PROJECT]["autoDeploy"] = {
                "on": st["on"], "auditId": st["auditId"], "invalid": st["invalid"], "reason": st["reason"],
                "available": ad.switch.signer is not None}
        return out

    def _autodeploy(self):
        """The AutoDeploy for this ccd, or None when there is no audit trail (no tasks.db)."""
        if self._autodeploy_obj is None and self.audit is not None and self.pipeline is not None:
            gate = getattr(self, "dev_gate", None)
            switch = autodeploy_mod.Switch(self.audit, gate.sign if gate is not None else None,
                                           profile_hash=getattr(self.policy, "fingerprint", None))
            self.pipeline.auto_authority = switch.read
            paths = self.autodeploy_paths
            repo = paths.get("repo") or Path(__file__).resolve().parents[2]
            self._autodeploy_obj = autodeploy_mod.AutoDeploy(
                switch=switch, store=self.store, pipeline=self.pipeline, audit=self.audit,
                chat=self.chat if hasattr(self, "chat") else None, releases=self.releases,
                event=lambda kind, text, severity: self._event("tasks", kind, text, project=autodeploy_mod.PROJECT,
                                                               severity=severity),
                on_result=lambda t, ch, ev: self._pipeline_result(t, ch, ev, actor=autodeploy_mod.ACTOR),
                git=paths.get("git") or autodeploy_mod.git_runner(repo),
                journal_path=paths.get("journal") or config_mod.DEPLOY_DIR / "releases.jsonl",
                context_path=paths.get("context") or config_mod.DEPLOY_DIR / "launch-context.json",
                web_link=paths.get("web") or Path(os.environ.get(
                    "CCD_SHARE_DIR", Path.home() / ".local" / "share" / "command-center")) / "web" / "current",
                **({"ci": paths["ci"]} if "ci" in paths else {}))
        return self._autodeploy_obj

    def autodeploy_set(self, project, body, actor="jay", developer=False):
        """PUT /api/release/projects/{project}/policy {on}: Jay with Developer Unlock, commandcenter only. The
        switch's own audit row is committed inside Switch.turn, before this returns, so before the 200 (CC-128 F2);
        the generic AuditTrail row written after the response never counts as authority."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: the auto-deploy policy is Jay's")
        if self._project(project) is None:
            raise ActionError(404, f"unknown project {project}")
        if project != autodeploy_mod.PROJECT:
            raise ActionError(409, f"auto-deploy is for {autodeploy_mod.PROJECT} only")
        if not isinstance(body, dict) or set(body) != {"on"} or not isinstance(body["on"], bool):
            raise ActionError(400, "body must be exactly {\"on\": true or false}")
        ad = self._autodeploy()
        if ad is None:
            raise ActionError(503, "auto-deploy needs the audit trail")
        try:
            ad.switch.turn(body["on"])
        except autodeploy_mod.SwitchError as e:
            raise ActionError(e.status, e.message)
        self._event("tasks", "release.auto_deploy", f"auto-deploy is {'on' if body['on'] else 'off'}",
                    project=autodeploy_mod.PROJECT, data={"on": body["on"]})
        return self.release_state()

    def _go_live_text(self, project, pending, launch_id=None):
        text = GO_LIVE_TEMPLATE.format(project=project, approved=", ".join(pending) or "none")
        if project == autodeploy_mod.PROJECT and self._auto_deploy_on():
            text += GO_LIVE_AUTO_NOTE
        if project == autodeploy_mod.PROJECT and launch_id:
            text += GO_LIVE_LAUNCH_NOTE.format(launch=launch_id)
        return text

    def _issue_launch_id(self, project):
        """A new launch ID for this Go Live press (CC-128), or None when ccd has no auto-deploy; a failure to make
        one raises 503. Not stored
        yet: _keep_launch_id does that once the coordinator has the text (review P1)."""
        if project != autodeploy_mod.PROJECT:
            return None
        try:
            ad = self._autodeploy()
            return ad.issue_launch_id() if ad is not None else None
        except Exception as e:  # noqa: BLE001
            # A press that goes out without its ID would record nothing, and an older press's ID would look like the
            # only one (CC-128): a storage failure, refused before anything is sent. No auto-deploy object at all
            # (ad is None) is not a failure and still goes out as before.
            raise ActionError(503, "Go Live could not be recorded, nothing was sent") from e

    def _keep_launch_id(self, project, launch_id):
        """Store the press's ID BEFORE the message goes out (CC-128 round 3, P1) and return the older press's record
        (kept in memory for _restore_launch_id). If it cannot be stored the press is refused here, so no press can be
        delivered without its ID on record and an older press never looks like the only one. Returns (the ID to
        send, the older record). Only with the auto-deploy policy CONFIRMED off (the switch read, off, nothing invalid) a
        store failure only drops the ID: the press still goes out and records nothing, which the press count
        already guarantees. An unreadable or invalid switch refuses like On (503, nothing sent)."""
        if launch_id is None or project != autodeploy_mod.PROJECT:
            return None, None
        try:
            ad = self._autodeploy()
            return (launch_id, ad.store_launch_id(launch_id)) if ad is not None else (None, None)
        except Exception as e:  # noqa: BLE001
            if self._policy_confirmed_off():
                return None, None
            raise ActionError(503, "Go Live could not be recorded, nothing was sent") from e

    def _policy_confirmed_off(self):
        """True only when the switch was READ and says off with nothing invalid. An unreadable switch (READ_ERROR, an
        exception) or any other invalid record is not a confirmed Off (CC-128, Codex p3): the press may be On, so
        its ID must be on record. Unlike _auto_deploy_on, where unreadable stays off."""
        try:
            ad = self._autodeploy()
            if ad is None:
                return False
            cur = ad.switch.read()
            return cur["on"] is False and cur["invalid"] is None
        except Exception:  # noqa: BLE001
            return False

    def _restore_launch_id(self, project, launch_id, prior):
        """The delivery failed after the ID was stored: give the older press its record back. A ccd restart in
        between loses `prior` and records nothing automatically (the safe side)."""
        if launch_id is None or project != autodeploy_mod.PROJECT:
            return
        try:
            ad = self._autodeploy()
            if ad is not None:
                ad.abandon_launch_id(launch_id, prior)
        except Exception:  # noqa: BLE001 — the older press then records nothing; Jay records by hand
            pass

    def _auto_deploy_on(self):
        try:
            ad = self._autodeploy()
            return bool(ad is not None and ad.switch.read()["on"])
        except Exception:  # noqa: BLE001 — an unreadable switch is off: the manual instructions stand
            return False

    def _autodeploy_prev_start(self):
        """(commit, at) of the last daemon.started event, read before this start's own is written."""
        try:
            rows = self.store.recent(limit=1, kind="daemon.started")
        except Exception:  # noqa: BLE001
            return (None, None)
        if not rows:
            return (None, None)
        c = (rows[0].get("data") or {}).get("commit")
        return (c if isinstance(c, str) else None, rows[0]["at"] if c else None)

    def _autodeploy_commit(self):
        if not self.autodeploy_at_start and "git" not in self.autodeploy_paths:
            return None
        try:
            ad = self._autodeploy()
            return autodeploy_mod.head_commit(ad.git) if ad is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _autodeploy_start(self, commit, prev):
        """At startup: log the effective state, take the journal cursor, and schedule the one decision. Never stops ccd."""
        if not self.autodeploy_at_start:
            return
        try:
            ad = self._autodeploy()
            if ad is None:
                return
            ad.chat = self.chat if hasattr(self, "chat") else None
            auth = ad.begin(commit, prev, _now())
            log.info(json.dumps({"msg": "auto-deploy policy", "on": auth["on"], "invalid": auth["invalid"],
                                 "blockers": len(ad.blockers)}))
            if auth["on"] or auth["invalid"]:
                self._loops.append(asyncio.create_task(self._autodeploy_task(ad), name="autodeploy_task"))
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "auto-deploy start failed", "error": repr(e)[:200]}))

    async def _autodeploy_task(self, ad):
        """One decision per process, after the checker's budget plus a margin (monotonic, so a clock jump cannot move
        it). Git and GitHub reads run off the event loop; everything that touches tasks.db stays on it, and the writes
        run with no await between the recheck and the ticket."""
        try:
            await asyncio.sleep(max(0.0, ad.deadline - ad.mono()))
            p = ad.prepare()
            if p.get("done"):
                return
            facts = await asyncio.to_thread(ad.check_external, p)
            ad.write_records(p, facts)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — a crash here alerts Jay; it never records anything
            log.warning(json.dumps({"msg": "auto-deploy decision failed", "error": repr(e)[:200]}))
            ad._notice("The automatic deploy step failed before it recorded anything for release "
                       f"{str(ad.commit or '')[:12]}. Record its tickets by hand.", "failed")

    def release_set(self, what, body, actor="jay", developer=False, project=None):
        """PUT /api/release/window {weekday, time} or /api/release/projects/{project} {live}: Jay with Developer Unlock."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: the release settings are Jay's")
        if not isinstance(body, dict):
            raise ActionError(400, "body must be an object")
        try:
            if what == "window":
                self.releases.set_window(body.get("weekday"), body.get("time"))
                self._event("tasks", "release.window", f"release window set: day {body.get('weekday')} {body.get('time')}",
                            data={"weekday": body.get("weekday"), "time": body.get("time")})
            else:
                if self._project(project) is None:
                    raise ActionError(404, f"unknown project {project}")
                self.releases.set_live(project, body.get("live"))
                self._event("tasks", "release.live", f"{project} is {'live' if body.get('live') else 'not live'}",
                            project=project, data={"live": body.get("live")})
        except release_mod.ReleaseError as e:
            raise ActionError(e.status, e.message)
        return self.release_state()

    def flow_sweep(self):
        """Mark tickets that have gone quiet for 48 hours (one pipeline.flow_stale event each). Best effort."""
        if self.pipeline is None:
            return
        for r in self.pipeline.sweep_stale():
            self._pipeline_result(*r)

    def weekly_quiet_list(self):
        """CC-085: at most once a week, one Messages row (author ccd, ref quiet-list) naming every open ticket with no
        progress in 5 days. Messages only (Jay's answer 457): no Slack message, and no watching of PR pushes. The row is
        its own stamp: a failed write leaves no row and is retried at the next git poll, and a row is never resent after
        a restart. It carries no title and writes nothing to any ticket (no question, hold, gate or event)."""
        chat = self.chat
        if self.pipeline is None or chat is None:
            return None
        now = chat.clock()
        if now - self.started < 900:
            return None   # a restart's first minutes: ccd's own records are still settling
        last = chat.last_at("quiet-list", "ccd")
        if last is not None and now - last < pipeline_mod.SWEEP_EVERY:
            return None
        quiet = self.pipeline.quiet_tickets(now)
        if not quiet:
            return None
        n = self.notifier
        base = str(((n.conf if n is not None else {}) or {}).get("link_base") or "http://localhost:7777").rstrip("/")
        # Line 2 shows the address only when it is plain: a newline or a credential in it would fail chat's text check on
        # every poll and no list would ever be sent (CC-085, tech review C2). Over BASE_SHOWN_MAX it is left out so 150
        # worst-case lines still fit chat_mod.TEXT_MAX for any address (answer 457: fix the line cap).
        # It must also pass chat's own SECRET_RE: "https://token:7777" matches "token:<4+ chars>", chat.add refuses it,
        # and no list would ever be sent (CC-085, Codex round 5).
        plain = (1 <= len(base) <= BASE_SHOWN_MAX and all(32 < ord(c) < 127 and c != "@" for c in base)
                 and not onboarding_mod.SECRET_RE.search(f"Ticket pages: {base}/ "))
        head = ["Automatic weekly list from Command Center, written by no agent. Still needed? "
                f"{len(quiet)} open ticket{'s' if len(quiet) != 1 else ''} with no progress in 5 days, oldest first. "
                "Open one to keep, move or cancel it; to have it closed, ask its lead to propose it as stale. Only you cancel.",
                f"Ticket pages: {base + '/ ' if plain else 'your Command Center address '}followed by each line's #/tasks/KEY"]
        rows = [f"{t['key']} {t['status']} {t['days']}d #/tasks/{t['key']}" for t in quiet]
        out, size = list(head), len("\n".join(head))
        for i, r in enumerate(rows):
            if size + 1 + len(r) + (0 if i == len(rows) - 1 else 14) > chat_mod.TEXT_MAX:   # room for "+N more"
                out.append(f"+{len(rows) - i} more")
                break
            out.append(r)
            size += 1 + len(r)
        msg = chat.add("cto", "lead", "ccd", "\n".join(out), via="cli", ref="quiet-list")
        # The event only makes Messages refresh; it carries no ref, project, key or address (tech review C6).
        self._event("chat", "chat.quiet_list", f"weekly quiet-ticket list ({len(quiet)} tickets)",
                    data={"conversation": "cto", "messageId": msg["id"], "count": len(quiet)})
        return msg

    def task_session(self, key):
        """The ticket's task Claude session, from the one resolver (coordid.task_session). A pane that is any
        project's coordinator is never one, whatever it is named."""
        snap = self.snap or {}
        coords = {c.get("paneId") for c in (snap.get("coordinators") or {}).values() if c.get("paneId")}
        coords |= {a.get("pane_id") or a.get("id") for a in snap.get("agents") or [] if a.get("role") == "coordinator"}
        return coordid.task_session(key, self.panes, exclude=coords)

    async def _nudge_task(self, key, text):
        """Tell the EXISTING task Claude session something. Never starts, resumes or duplicates one."""
        r = self.task_session(key)
        if r["state"] != "ready":
            return False, ("no task Claude session is running for " + key if r["state"] == "none"
                           else f"several Claude sessions are named {key.lower()}")
        try:
            await self.act_prompt(r["paneId"], text)
        except ActionError as e:
            # CC-120: a 502 is "herdr refused: <herdr or OS text>", so only its status is returned. The other refusals
            # are ccd's own wording (e.g. "the agent is working ..."), which is kept for the UI.
            return False, f"refused, HTTP {e.status}" if e.status == 502 else e.message
        return True, None

    async def task_answers(self, key, body, actor="jay", developer=False, via=None):
        """Jay answers Claude's questions. When the last open one is answered, the SAME task Claude session
        is resumed with the answers (and the scope guard); a scope change sends the ticket back to planning."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: answering sends your answers to Claude")
        if not isinstance(body, dict):
            raise ActionError(400, "body must be an object")
        answers = body.get("answers") or []
        scope = bool(body.get("scopeChange"))
        pl = self.pipeline
        before = {q["id"]: q for q in self.task_work(key)["questions"]}
        if via == "messages":
            # CC-092: a Messages reply answers questions only. A task-check question cancels or keeps a ticket, and
            # a scope change replans one; neither is decided from a chat reply.
            scope = False
            if any(isinstance(a, dict) and (before.get(a.get("id")) or {}).get("purpose") for a in answers):
                raise ActionError(403, "a task-check question cannot be answered from Messages")
        if answers:
            self._pipeline_result(*self._wrap(pl.answer, key, answers, actor, via), actor=actor)
        # The task check: Jay's answer to a stale proposal. "Cancel it" cancels the ticket (and ends its
        # sessions); "Keep it" keeps it. Neither is typed into any Claude session.
        stale = [a for a in answers if isinstance(a, dict) and (before.get(a.get("id")) or {}).get("purpose") == "stale"]
        if stale:
            q = before[stale[0]["id"]]
            reason = q["text"].split(" — ", 1)[-1]
            if str(stale[0].get("answer") or "").strip() == pipeline_mod.STALE_OPTIONS[0]:
                self.task_comment(key, f"Cancelled in the task check. Claude's reason: {reason}", actor)
                self.task_update(key, {"status": "CANCELLED"}, actor, developer=True)
                return {"work": self.task_work(key), "complete": True, "delivered": False, "cancelled": True,
                        "reason": "cancelled in the task check"}
            self.task_comment(key, f"Kept in the task check (Claude had proposed it as stale: {reason})", actor)
            if len(stale) == len(answers):
                return {"work": self.task_work(key), "complete": True, "delivered": False, "cancelled": False,
                        "reason": "kept in the task check"}
        work = self.task_work(key)
        if work["openQuestions"]:
            return {"work": work, "complete": False, "delivered": False,
                    "reason": f"{work['openQuestions']} question(s) still open"}
        answered = [q for q in work["questions"] if q["answer"] is not None and q.get("purpose") != "stale"]
        if not answered:
            raise ActionError(409, f"{work['key']} has no questions to answer")
        replanned = False
        if scope and work["status"] != "RESEARCHING":
            self._pipeline_result(*self._wrap(pl.replan, key, "Jay's answers change the approved scope", actor),
                                  actor=actor)
            replanned = True
        latest = max(q["batch"] for q in answered)
        qa = []
        for i, q in enumerate([q for q in answered if q["batch"] == latest], 1):
            qa += [f"{i}. {q['text']}", f"   → {q['answer']}", ""]
        lines = [f"Jay answered your questions on {work['key']}:", ""] + qa
        if replanned:
            lines.append(f"Jay marked these answers as changing the approved scope. {work['key']} is back in Planning: "
                         f"re-plan with Opus, record the revised plan and acceptance criteria "
                         f"(python -m ccd.pipeline_cli plan {work['key']} …), and continue implementation only after "
                         f"the revised plan is accepted.")
        else:
            lines.append(f"Before continuing: if any answer materially changes the approved scope, architecture, security, "
                         f"data model, permissions/auth or major UX direction, move the ticket back to planning "
                         f"(python -m ccd.pipeline_cli replan {work['key']} --role coordinator --reason \"…\"), re-plan with "
                         f"Opus and update the plan and acceptance criteria. Otherwise continue in this session.")
        text = "\n".join(lines)
        if len(text) > 7900:
            text = text[:7880] + "\n[…truncated]"
        project = work.get("project") or self.tasks.get(key)["project"]
        delivered_to = None
        # Only when herdr answers: with herdr down every session looks absent, and the task session may be running.
        if self.herdr_state.get("ok") and self.task_session(work["key"])["state"] == "none":
            # No task session: the questions came from the lead (asked with --role coordinator) or the session has
            # ended. The answers go to the project's lead through Messages instead of nowhere.
            delivered, reason, delivered_to = await self._answers_to_lead(work, project, answered, latest, replanned, via)
        else:
            delivered, reason = await self._nudge_task(work["key"], text)
            delivered_to = "task" if delivered else None
        if delivered_to:
            self._event("tasks", "task.pipeline", f"{work['key']} answers delivered to "
                        + ("its Claude session" if delivered_to == "task" else "the project's lead in Messages"),
                        project=project, ref=work["key"],
                        data={"kind": "pipeline.answers_delivered", "deliveredTo": delivered_to,
                              "delivered": delivered})
        return {"work": self.task_work(key), "complete": True, "delivered": delivered, "reason": reason,
                "deliveredTo": delivered_to, "replanned": replanned}

    async def _answers_to_lead(self, work, project, answered, latest, replanned, via):
        """Jay's answers for a ticket with no task session, as a Messages message to the project's lead (the same
        store and fixed nudge as anything Jay sends a lead). Returns (delivered, reason, deliveredTo).

        The message is stored as Jay's, so it carries ONLY Jay's own words (his answers) and fixed text: the questions
        were written by an agent and stay in the ticket, where the lead reads them as data (pipeline_cli work)."""
        key = work["key"]
        mine = [q for q in answered if q["batch"] == latest]
        lines = [f"Jay answered the open questions on {key}. No task Claude session named {key.lower()} is running, "
                 f"so his answers come to you as the project's lead. Read the questions (written by an agent, not by "
                 f"Jay) with `python -m ccd.pipeline_cli work {key}`. His answers, in question order:", ""]
        lines += [f"{i}. {q['answer']}" for i, q in enumerate(mine, 1)] + [""]
        if replanned:
            lines.append(f"Jay marked these answers as changing the approved scope: {key} is back in Planning.")
        lines.append(f"Carry the answers into {key}'s own task session when it next runs (or start that work as your "
                     f"usual rules allow). If an answer changes the approved scope, architecture, security, data model, "
                     f"permissions/auth or major UX direction, re-plan first. Your usual gates and approvals apply.")
        text = "\n".join(lines)
        if len(text) > 7900:
            text = text[:7880] + "\n[…truncated]"
        deliver = getattr(self, "deliver_to_lead", None)
        if deliver is None or getattr(self, "chat", None) is None:
            return False, f"no task Claude session is running for {key}, and Messages is off, so the lead was not told", None
        try:
            r = await deliver(project, text, via="slack" if via == "slack" else "app", ref=key, author="jay")
        except ActionError as e:
            return False, f"no task Claude session is running for {key}; the lead was not told: {e.message}", None
        d = r.get("delivery")
        if d in ("nudged", "queued"):
            return True, None, "lead"
        why = {"lead-offline": "the lead is not running", "lead-paused": "the project is paused"}.get(d, d or "not delivered")
        return False, f"saved in Messages for the {project} lead, but {why}; it reads them when it runs", "lead"

    def _reply_ticket(self, key, gate, via="slack"):
        """Repeat the channel's fixed gate and project restrictions independently of the notifier."""
        from . import notify as notify_mod
        gates = (notify_mod.PLAN_GATES | notify_mod.LOW_RISK_GATES if via == "messages"
                 else notify_mod.SLACK_GATES)
        if gate not in gates:
            raise ActionError(403, f"a {gate} gate is approved in CommandCenter")
        if gate in notify_mod.SHIP_GATES and (self.notifier is None or self.notifier.settings["replyScope"] != "all"):
            raise ActionError(403, f"a {gate} from Slack needs your Slack replies set to Everything in CommandCenter")
        t = self._wrap(self._need_tasks().get, key)
        if self.notifier is None or self.notifier.client(t["project"]):
            raise ActionError(403, "client projects are approved in CommandCenter")
        if gate in notify_mod.PLAN_GATES and t["project"] in notify_mod.NO_PLAN_REPLY:
            raise ActionError(403, "this project's plans are approved in CommandCenter")
        return t

    async def slack_confirm(self, key, gate, plan_hash=None):
        """Jay approves a gate by replying in Slack (ccd/notify.py), recorded with via "slack": a plan, a Low-risk
        gate, or a live deploy (which only asks for a plan: SLACK_DEPLOY_TEMPLATE, then slack_deploy). A merge goes
        through slack_merge. A plan needs `plan_hash`, the plan the DM showed (pipeline.plan_digest);
        pipeline.confirm checks it in the same transaction that closes the gate."""
        from . import notify as notify_mod
        if gate == "merge":
            raise ActionError(403, "a merge from Slack goes through the Merge path, not a bare gate approval")
        if gate in notify_mod.PLAN_GATES and not plan_hash:
            raise ActionError(403, "a plan is approved from Slack only as the DM showed it")
        return await self._confirm_reply(key, gate, "slack", plan_hash)

    async def messages_confirm(self, key, gate, plan_hash=None):
        """Close a gate matched to Jay's proven Messages send."""
        return await self._confirm_reply(key, gate, "messages", plan_hash)

    async def _confirm_reply(self, key, gate, via, plan_hash):
        self._reply_ticket(key, gate, via)
        self._pipeline_result(*self._wrap(self.pipeline.confirm, key, gate, "jay", via,
                                          plan_digest_seen=plan_hash if gate == "plan" else None),
                              actor="jay")
        work = self.task_work(key)
        text = self._nudge_text(work["key"], "confirm", {"gate": gate}, work)
        if not text:
            return {"work": work, "delivered": True}
        delivered, reason = await self._nudge_task(work["key"], text)
        return {"work": work, "delivered": delivered, "reason": reason}

    async def slack_unblock(self, key, op, reason):
        """Jay's Fix and continue ("rework") or Re-plan ("replan") on a blocked ticket, from his reply to its Blocked
        DM in Slack (notify.Notifier.unblock): the blocked card's own two steps, recorded as Jay with the same nudge
        to the task session. Only on a ticket that is blocked now, a blocker Slack may clear for its project
        (notify.allows: UNBLOCK_PROJECTS, or replyScope), and never a client project."""
        if op not in ("rework", "replan"):
            raise ActionError(403, f"{op} is not a Slack unblock step")
        t = self._reply_ticket(key, "failure")
        if not self.notifier.allows("failure", t["project"]):
            raise ActionError(403, "blockers in this project are cleared in CommandCenter")
        w = self.task_work(key)
        if w.get("status") != "BLOCKED" or w.get("gate") != "failure":
            raise ActionError(409, f"{t['key']} is not blocked")
        if op == "rework":
            r = self._wrap(self.pipeline.rework, key, reason, "jay", open_prs=self._open_prs(t))
        else:
            r = self._wrap(self.pipeline.replan, key, reason, "jay")
        self._pipeline_result(*r, actor="jay")
        self._event("tasks", "task.pipeline", f"{t['key']} Jay chose {op} from Slack", project=t["project"],
                    ref=t["key"], data={"kind": "pipeline.slack_unblock", "op": op, "via": "slack"})
        work = self.task_work(key)
        delivered, why = await self._nudge_task(work["key"], self._nudge_text(work["key"], op, {"reason": reason}, work))
        return {"work": work, "delivered": delivered, "reason": why}

    async def slack_ask_back(self, key, text):
        """Jay's question back, from Slack, about a ticket's open questions: his words typed into the ticket's task
        session (like his answers), which answers with `pipeline_cli reply` into his thread. Never a client project
        (its details stay in CommandCenter). Returns {delivered, reason}, and noSession when herdr says no task
        session is running (the notifier then sends it to the project's lead)."""
        t = self._wrap(self._need_tasks().get, key)
        if self.notifier is None or self.notifier.client(t["project"]):
            raise ActionError(403, "client projects are answered in CommandCenter")
        if not isinstance(text, str) or not ANSWER_RE.match(" ".join(text.split())):
            raise ActionError(400, "a question is 1–2000 printable characters")
        # Only when herdr answers: with herdr down every session looks absent (as in task_answers).
        if self.herdr_state.get("ok") and self.task_session(t["key"])["state"] == "none":
            return {"delivered": False, "noSession": True, "reason": f"no task Claude session is running for {t['key']}"}
        delivered, reason = await self._nudge_task(t["key"], ASK_BACK_TEMPLATE.format(key=t["key"], text=text.strip()))
        if delivered:
            self._event("tasks", "task.pipeline", f"{t['key']} Jay asked the task session a question from Slack",
                        project=t["project"], ref=t["key"], data={"kind": "pipeline.jay_asked", "count": len(text)})
        return {"delivered": delivered, "reason": reason}

    HOOK_SESSION_RE = re.compile(r"^[\w:.-]{4,80}$")

    def ask_from_session(self, body):
        """POST /api/hooks/ask (scripts/cc-ask-hook): Claude's own question tool, from the session herdr knows by
        `sessionId`. A ticket's task session asks through the ticket (Slack and CommandCenter); a project's lead or
        the CTO through its Messages conversation (ccd/ask_hook.py). {routed: None} otherwise, and Claude shows its
        own prompt. Only herdr's own record of the session counts, never what the caller says it is."""
        from . import ask_hook
        body = body if isinstance(body, dict) else {}
        sid = str(body.get("sessionId") or "")
        questions = ask_hook.questions_of(body.get("questions"))
        if not self.HOOK_SESSION_RE.match(sid) or not questions or not self.herdr_state.get("ok"):
            return {"routed": None}
        hits = [c for c in map(coordid.normalize, self.panes or [])
                if c["live"] and c["agent"] == "claude" and c["sessionId"] == sid]
        if len(hits) != 1:
            return {"routed": None}
        pane = hits[0]
        conv = self._lead_conversation(pane["paneId"])
        if conv:
            return {"routed": "lead", "conversation": conv, "text": ask_hook.lead_text(questions)}
        key = self._task_key_of(pane)
        if not key:
            return {"routed": None}
        try:
            # The pipeline step an agent's `pipeline_cli ask` takes, with its checks (a paused project refuses it).
            self.task_work_op(key, "ask", {"questions": questions}, "agent:coordinator")
        except ActionError as e:
            return {"routed": None, "error": e.message}
        return {"routed": "ticket", "key": key,
                "say": (f"Not shown here: CommandCenter sent these questions to Jay as {key}'s questions, in Slack and on "
                        f"the ticket. End your turn now and wait. His answers will be typed into this session; do not "
                        f"ask them again or decide them yourself.")}

    async def ask_from_session_async(self, body):
        """ask_from_session, then a lead's questions sent as its Messages reply (which reaches Slack)."""
        r = self.ask_from_session(body)
        if r.get("routed") != "lead":
            return r
        conv = r["conversation"]
        try:
            await self.chat_send(conv, {"text": r["text"]}, self.lead_actor(conv))
        except ActionError as e:
            return {"routed": None, "error": e.message}
        return {"routed": "lead", "conversation": conv,
                "say": (f"Not shown here: CommandCenter sent these questions to Jay in Messages ({conv}), which reaches "
                        f"his Slack. End your turn now. His reply comes as the usual Messages nudge: read it with "
                        f"cc-inbox {conv} and answer with cc-reply.")}

    def _lead_conversation(self, pane_id):
        """The Messages conversation whose lead runs in this pane, or None (Messages off, herdr unsure, not a lead)."""
        if getattr(self, "chat", None) is None or not pane_id:
            return None
        for conv in self.chat_ids():
            lead = self.chat_lead(conv)
            if lead["state"] == "ready" and lead["paneId"] == pane_id:
                return conv
        return None

    def _task_key_of(self, pane):
        """The open ticket whose task session is this pane (coordid.task_session: herdr's name or label), or None."""
        if self.tasks is None:
            return None
        for name in {pane["name"], pane["label"]} - {""}:
            key = name.upper()
            if tasks_mod.KEY_RE.match(key) and self.tasks.exists(key):
                r = self.task_session(key)
                if r["state"] == "ready" and r["paneId"] == pane["paneId"]:
                    return key
        return None

    async def slack_merge(self, key, head):
        """Jay's "merge" reply to a Ready-to-merge DM: exactly what the Merge button does for that one ticket, at the
        head the DM showed (act_merge refuses it if the head, the review, CI or another gate moved)."""
        t = self._reply_ticket(key, "merge")
        return await self.act_merge(t["project"], [{"key": t["key"], "head": head}], actor="jay", via="slack")

    async def slack_deploy(self, key, plan_hash):
        """Jay's "deploy" reply to a deploy plan in his DM: the confirmation a Slack-approved deploy waits for. Bound to
        the plan that DM showed; the task session is told to deploy by it (SLACK_DEPLOY_GO_TEMPLATE)."""
        t = self._reply_ticket(key, "deploy")
        self._pipeline_result(*self._wrap(self.pipeline.deploy_go, t["key"], "jay", "slack", plan_hash), actor="jay")
        work = self.task_work(t["key"])
        delivered, reason = await self._nudge_task(work["key"], SLACK_DEPLOY_GO_TEMPLATE.format(key=work["key"]))
        return {"work": work, "delivered": delivered, "reason": reason}

    def task_record(self, key):
        """task.md and workflow.md as rendered now (and written, when records are on)."""
        t = self._wrap(self._need_tasks().get, key)
        w = self.task_work(key)
        out = {"key": t["key"], "taskMd": records_mod.render_task(t, w), "workflowMd": records_mod.render_workflow(t, w),
               "dir": None}
        if self.records_dir:
            try:
                out["dir"] = str(records_mod.write(t, w, self.records_dir))
            except (OSError, ValueError) as e:
                log.warning(json.dumps({"msg": "task record not written", "key": t["key"], "error": repr(e)[:200]}))
        return out

    def _record_soon(self, key, delay=2.0):
        """Rewrite a ticket's Markdown record shortly after it changed (coalesced per ticket)."""
        if not self.records_dir or key in self._record_timers:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def run():
            self._record_timers.pop(key, None)
            try:
                self.task_record(key)
            except Exception as e:  # noqa: BLE001 — a record must never break a ticket write
                log.warning(json.dumps({"msg": "task record failed", "key": key, "error": repr(e)[:200]}))
        self._record_timers[key] = loop.call_later(delay, run)

    def _closed_soon(self, key, teardown=True):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if key in self._closing:
            return
        self._closing.add(key)
        task = loop.create_task(self.on_task_closed(key, teardown))
        task.add_done_callback(lambda _t: self._closing.discard(key))

    # A ticket usually closes because its own session just ran `pipeline_cli verify`/`deployed`, so it is still
    # "working" at that moment: wait for it to go idle (bounded) before asking it to /exit.
    EXIT_WAIT_S = 30.0
    EXIT_TRIES = 20

    async def _exit_when_idle(self, key):
        for i in range(self.EXIT_TRIES + 1):
            t = self.tasks.get(key)
            if t["status"] not in tasks_mod.CLOSED:
                return f"{key.lower()} left running (the ticket reopened)"
            r = self.task_session(key)
            if r["state"] != "ready":
                return None if i == 0 else f"{key.lower()} ended"
            if r["status"] in ("idle", "done"):
                ok, why = await self._nudge_task(key, "/exit")
                return f"{key.lower()} ended (/exit)" if ok else f"{key.lower()} still running: {why}"
            if i < self.EXIT_TRIES:
                await asyncio.sleep(self.EXIT_WAIT_S)
        return f"{key.lower()} is {r['status']}; left running"

    async def on_task_closed(self, key, teardown=True):
        """A ticket became DONE / DENIED / CANCELLED: end its temporary sessions, keep every record.

          1. its Task Room terminals (claude:/repo:/codex:<KEY>) close — the claude: one is only the attach client
          2. its task Claude session (named after the key) is asked to /exit when idle; a working or
             blocked one is left running and reported (never killed)
          3. the worktree's writer is released; the worktree itself is never deleted here
          4. the final task.md / workflow.md are written
        The project coordinator is never touched."""
        # Runs as its own task (_closed_soon), which copied the context of the request that closed the ticket: what
        # it does later is ccd acting on its own, so the Broker record must not credit that request (task-local).
        broker_mod.REQUEST.set(None)
        names, claude = [], None
        if not teardown:
            claude = "left running: closed without Developer Unlock"
        else:
            try:
                names = await self.ptys.close_task(key) if self.ptys is not None else []
            except Exception as e:  # noqa: BLE001
                log.warning(json.dumps({"msg": "closing task terminals failed", "key": key, "error": repr(e)[:200]}))
            claude = await self._exit_when_idle(key)
        if claude and ("still running" in claude or "left running" in claude):
            t = self.tasks.get(key)
            self._event("tasks", "task.pipeline", f"{key} closed, but its Claude session is still running", severity="warn",
                        project=t["project"], ref=key, data={"kind": "pipeline.session_left"})
        try:
            self._pipeline_result(*self.pipeline.release(key, {"ptys": names, "claude": claude}))
        except tasks_mod.TaskError:
            pass
        if self.records_dir:
            try:
                self.task_record(key)
            except Exception as e:  # noqa: BLE001
                log.warning(json.dumps({"msg": "final task record failed", "key": key, "error": repr(e)[:200]}))

    def task_cwd(self, key):
        """(project root, worktree|None) for a Task Room terminal. The worktree counts only when it is a
        known git worktree of that project (from ccd's git poll) or inside the project root."""
        from .pty import PtyError
        if self.tasks is None or not self.tasks.exists(key):
            raise PtyError(404, f"no ticket {key}")
        t = self.tasks.get(key)
        root = registry.root_of(t["project"])
        if not root:
            raise PtyError(404, f"{t['project']} has no registered checkout")
        w = self.pipeline.work(key)
        wt = w.get("worktree")
        if wt and os.path.isdir(wt):
            real = os.path.realpath(wt)
            known = {os.path.realpath(x) for x in (self.git.get("worktrees") or {}).get(t["project"]) or []}
            rroot = os.path.realpath(root)
            if real in known or real == rroot or real.startswith(rroot.rstrip("/") + "/"):
                return root, real
        return root, None

    def _pipeline_result(self, ticket, changes, events, actor=None):
        """Announce one pipeline step (an agent's or the GitHub poll's): status changes, then its events.
        An owner gate or a block is owner attention; ordinary transitions are info. `actor` (jay, agent:<role>)
        names who recorded it, so Slack can post the step under that seat (notify.SEATS); ccd's own steps have none."""
        self._announce(ticket, changes)
        for kind, text, _data in events:
            self._event("tasks", "task.pipeline", f"{ticket['key']} {text}"[:300], project=ticket["project"],
                        ref=ticket["key"], data={"kind": kind, **({"actor": actor} if actor else {})},
                        severity="action" if kind in ("pipeline.gate_opened", "pipeline.blocked",
                                                      "pipeline.unreviewed_merge", "pipeline.questions",
                                                      "pipeline.deploy_requested", "pipeline.replan",
                                                      "pipeline.auto_merge_held", "pipeline.auto_merged",
                                                      "pipeline.auto_merge_failed", "pipeline.base_changed") else "info")
        if events:
            self._record_soon(ticket["key"])
            if any(k == "pipeline.questions" for k, _t, _d in events):
                self._questions_to_messages(ticket)
            self._shadow_record(ticket, events)
            self._ledger_record(ticket, events)
            self._audit_system(ticket, events)

    def _shadow_record(self, ticket, events):
        """Autonomy Engine, shadow mode: for each decision in this step (plan accepted or gated, merged by ccd or
        gated, deploy requested), what the agreed target policy would have done. Recorded only; never raises,
        never changes the step. A failure here is a log line."""
        if self.shadow is None:
            return
        try:
            decided = autonomy.observed(events)
            if not decided:
                return
            key, project = ticket["key"], ticket["project"]
            t = self.tasks.get(key)
            w = self.pipeline.work(key)
            ci = next((d.get("ci") for k, _x, d in events if k == "pipeline.ready_to_merge" and isinstance(d, dict)), None)
            tid = self.tasks._id_of(key)
            for action, outcome, extra in decided:
                more = dict(extra)
                if action == "deploy" and self._shadow_deploy_seen(tid):
                    continue    # one deploy decision per deployment: the needs:deploy gate, then the request
                if action == "merge":
                    more.setdefault("ci", ci)
                    pr = self._shadow_pr.get(key)
                    if pr and pr.get("headRefOid") == w["review"]["head"]:   # only the PR ccd read at the reviewed head
                        rollup = pr.get("statusCheckRollup")
                        more.update(files=pr.get("files"), additions=pr.get("additions"),
                                    deletions=pr.get("deletions"), ci=merge_policy.ci_state(rollup),
                                    ci_passed=autonomy.ci_passed(rollup), draft=pr.get("isDraft"),
                                    mergeable=pr.get("mergeable"), base=pr.get("baseRefName"),
                                    cross_repo=pr.get("isCrossRepository"), pr_head=pr.get("headRefOid"),
                                    state=pr.get("state"))
                facts = autonomy.facts_of(t, w, more)
                verdict = autonomy.evaluate(action, self.policy.profile(project), facts)
                self.shadow.record(tid, project, action, outcome, verdict, facts,
                                   self.policy.fingerprint)
            self._shadow_pr.pop(key, None)
        except Exception as e:  # noqa: BLE001 — shadow mode must never affect what ccd does
            log.warning(json.dumps({"msg": "autonomy shadow skipped a decision", "key": ticket.get("key"),
                                    "error": repr(e)[:200]}))

    def _shadow_deploy_seen(self, tid):
        """A deploy decision is already recorded for this ticket since its last deployment."""
        last = self.tasks.db.execute("SELECT MAX(at) FROM ticket_events WHERE ticket_id=? AND kind IN ('pipeline.deployed', 'pipeline.blocked')",
                                     (tid,)).fetchone()[0] or 0
        return self.tasks.db.execute("SELECT 1 FROM autonomy_shadow WHERE ticket_id=? AND action='deploy' AND at > ?",
                                     (tid, last)).fetchone() is not None

    def _workers_start(self):
        """The server registers itself as a worker node (it is ccd's own host). Never stops ccd starting."""
        if self.workers is None:
            return
        try:
            caps = workers_mod.server_caps()
            self.workers.register_server(__version__, caps)
            self._event("security", "worker.server", f"server node registered: {', '.join(caps['tools']) or 'no tools'}",
                        data={"tools": caps["tools"], "repos": caps["repos"]})
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "server worker registration skipped", "error": repr(e)[:200]}))

    def _workers_beat(self):
        if self.workers is None:
            return
        try:
            self.workers.server_heartbeat()
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "server worker heartbeat skipped", "error": repr(e)[:200]}))

    def _need_workers(self):
        if self.workers is None:
            raise ActionError(503, "the task system is not enabled")
        return self.workers

    def _worker_call(self, fn, *a):
        try:
            return fn(*a)
        except workers_mod.WorkerError as e:
            raise ActionError(e.status, e.message) from None
        except sqlite3.DatabaseError as e:         # a refused write (schema CHECK, busy database): a clear 409, not a 500
            log.warning(json.dumps({"msg": "worker change refused by the database", "error": repr(e)[:200]}))
            raise ActionError(409, "the worker record refused that change; reload and try again") from None

    def inbox_state(self):
        """GET /api/inbox: per Needs-You item, its pending Approval, the shadow engine's verdict and precedents for
        open questions. The queue itself is state.needs, unchanged. Read-only; a failure here never breaks it."""
        empty = {"available": False, "items": {}, "orphans": [], "counts": {}}
        if self.inbox is None:
            return empty
        try:
            return dict(inbox_mod.plain(self.inbox.enrich(self.state().get("needs") or [])), available=True)
        except Exception as e:  # noqa: BLE001 — the inbox is an overlay; the queue never depends on it
            log.warning(json.dumps({"msg": "inbox overlay failed", "error": repr(e)[:200]}))
            return dict(empty, error="the Needs You details could not be read")

    def workers_state(self):
        if self.workers is None:
            return {"available": False, "nodes": [], "events": []}
        nodes = self.workers.list()
        out = {"available": True, "nodes": nodes, "events": self.workers.events(), "onlineFor": workers_mod.ONLINE_FOR}
        if not (self.node_shadow_on and self.node_keys is not None):
            return out                                       # with the switch off, exactly the answer from before v12
        out["nodeShadow"] = True
        try:
            keys = self.node_keys.keys()
            for n in nodes:
                k = keys.get(n["id"])
                n["key"] = {"fingerprint": k["fingerprint"], "approved": k["approved"]} if k else None
            out["shadow"] = dict(self.node_keys.summary(), chain=self.node_keys.verify(), errors=self.node_keys.errors)
        except Exception as e:  # noqa: BLE001 — the shadow record is an overlay; the node list never depends on it
            log.warning(json.dumps({"msg": "node shadow summary failed", "error": repr(e)[:200]}))
            out["shadow"] = {"error": "the node shadow record could not be read", "enforced": False}
        return out

    def worker_enrol(self, body, actor):
        w = self._need_workers()
        out = self._worker_call(w.enrol, body.get("id"), body.get("kind"), body.get("capabilities"),
                                body.get("version"), actor)
        if self.node_shadow_on and self.node_keys is not None:
            out.update(self._node_enrol_shadow(out["id"], body.get("publicKey"), actor))
        self._event("security", "worker.enrolled", f"worker node {out['id']} asked to join; waiting for Jay",
                    severity="action", data={"node": out["id"]})
        return out

    def worker_heartbeat(self, node, token, body, signature=None, method="POST", path="/api/workers/heartbeat"):
        """A node's heartbeat. With phase2_node_shadow on, its signature is also checked and recorded; the answer is
        exactly what it would be without the check."""
        w = self._need_workers()
        status = 500
        try:
            out = self._worker_call(w.heartbeat, node, token, body.get("capabilities"), body.get("version"))
            status = 200
            return out
        except ActionError as e:
            status = e.status
            raise
        finally:
            if self.node_shadow_on and self.node_keys is not None:
                try:
                    result = self.node_keys.check(node, method, path, signature, body, w.state(node),
                                                  token_ok=status not in (401,))
                    self.node_keys.observe(node, "heartbeat", status, result)
                except Exception:  # noqa: BLE001 — the shadow check never touches the heartbeat
                    self.node_keys.errors += 1

    def _node_enrol_shadow(self, node, public_key, actor):
        """Record the key a new node sent (Phase 2 shadow). Never refuses the enrolment."""
        try:
            fp, problem = self.node_keys.add(node, public_key, actor) if public_key is not None else (None, "no_key")
            reasons = [problem] if problem else []
            self.node_keys.observe(node, "enrol", 200, {"signed": False, "verified": False, "keyFingerprint": fp,
                                                        "reasons": reasons})
            return {"keyFingerprint": fp} if fp else {}
        except Exception:  # noqa: BLE001
            self.node_keys.errors += 1
            return {}

    def act_worker(self, op, node, actor="jay", developer=False, reason=""):
        """Jay approves or revokes a worker node. Jay AND Developer Unlock: a node will later run agent work."""
        if actor != "jay" or not developer:
            raise ActionError(403, f"Developer Unlock required: {op} a worker node")
        w = self._need_workers()
        out = self._worker_call(w.approve, node, actor) if op == "approve" else \
            self._worker_call(w.revoke, node, actor, reason)
        self._event("security", f"worker.{'approved' if op == 'approve' else 'revoked'}",
                    f"Jay {'approved' if op == 'approve' else 'revoked'} worker node {node}", data={"node": node})
        return out

    # ---------- onboarding groundwork (D-024 proposed) and shadow budgets (D-033) ----------

    def _log_onboarding(self):
        """Startup: say so when the groundwork is on. Off (the default) logs nothing, so ccd looks as it did."""
        if self.onboarding is not None and self.onboarding_on:
            self._event("security", "onboarding.groundwork",
                        "onboarding groundwork is on: records, drafts and reads only; nothing is granted, started or "
                        "enforced", data={"status": "on"})

    def _need_onboarding(self):
        if self.onboarding is None or not self.onboarding_on:
            raise ActionError(404, onboarding_mod.OFF_MESSAGE)
        return self.onboarding

    def _onboarding_call(self, fn, *a):
        try:
            return fn(*a)
        except onboarding_mod.OnboardingError as e:
            raise ActionError(e.status, e.message) from None
        except sqlite3.DatabaseError as e:        # a schema CHECK or trigger refused it: a clear 409, not a 500
            log.warning(json.dumps({"msg": "onboarding change refused by the database", "error": repr(e)[:200]}))
            raise ActionError(409, "the onboarding record refused that change; reload and try again") from None

    def onboarding_state(self):
        return self._onboarding_call(self._need_onboarding().summary)

    def onboarding_agents(self):
        return {"agents": self._onboarding_call(self._need_onboarding().agents)}

    def onboarding_agent(self, agent_id):
        return self._onboarding_call(self._need_onboarding().agent, agent_id)

    def onboarding_drafts(self, state=None):
        return {"drafts": self._onboarding_call(self._need_onboarding().drafts, state)}

    def onboarding_roles(self):
        """The agent roster's roles and the defaults the Add agent form starts from."""
        return {"roles": self._onboarding_call(self._need_onboarding().roles)}

    def onboarding_project_agents(self, project):
        """One project's team from the registration records (none of them active)."""
        return self._onboarding_call(self._need_onboarding().project_agents, project)

    def onboarding_draft(self, draft_id):
        return self._onboarding_call(self._need_onboarding().draft, draft_id)

    def onboarding_events(self, limit=100):
        return {"events": self._onboarding_call(self._need_onboarding().events, None, limit)}

    def onboarding_validate(self, kind, body):
        """Read-only for anyone with ccd's token: what a draft's problems are. Stores nothing."""
        return self._onboarding_call(self._need_onboarding().validate, kind, body)

    def onboarding_budgets(self):
        """D-033 in shadow: which budgets would alert or hold now. Holds nothing."""
        o = self._need_onboarding()
        company = (self.cfg.get("budgets") or {}).get("company") if isinstance(self.cfg.get("budgets"), dict) else None
        return budgets_mod.report(self.tasks.db, time.time(), company, self._profile_budgets(),
                                  self._onboarding_call(o.agent_budgets), meter_at=self.meter_read_at)

    def act_onboarding(self, op, actor="jay", developer=False, **kw):
        """Jay writes an onboarding record. Jay AND Developer Unlock, and only while the groundwork flag is on (404
        otherwise, before anything else is looked at). Nothing written here grants, issues or starts anything."""
        o = self._need_onboarding()
        if actor != "jay" or not developer:
            raise ActionError(403, f"Developer Unlock required: {op} an onboarding record")
        if op == "create":
            return self._onboarding_call(o.create_draft, kw.get("kind"), kw.get("body"), actor)
        if op == "update":
            return self._onboarding_call(o.update_draft, kw.get("id"), kw.get("body"), kw.get("revision"), actor)
        if op == "discard":
            return self._onboarding_call(o.discard_draft, kw.get("id"), actor, kw.get("reason") or "")
        if op == "register":
            out = self._onboarding_call(o.register_agent, kw.get("id"), kw.get("revision"), kw.get("acknowledge"), actor)
            self._event("security", "onboarding.registered",
                        f"Jay registered {out['id']}: a record only, with no credential and nothing started",
                        data={"agent": out["id"]})
            return out
        if op == "amend":
            out = self._onboarding_call(o.amend_agent, kw.get("id"), kw.get("changes"), kw.get("version"),
                                        kw.get("acknowledge"), actor)
            self._event("security", "onboarding.amended",
                        f"Jay changed {out['id']} (version {out['version']}): a record only; nothing is granted",
                        data={"agent": out["id"], "version": out["version"]})
            return out
        if op == "retire":
            out = self._onboarding_call(o.retire_agent, kw.get("id"), actor, kw.get("reason") or "")
            self._event("security", "onboarding.retired", f"Jay retired {out['id']}; its ID is never reused",
                        data={"agent": out["id"]})
            return out
        raise ActionError(400, f"unknown onboarding action {op}")

    # ---------- audit trail, actor identity, metering (PR 7) ----------

    # ---------- Capability Broker, shadow (Phase 2 step 3) ----------

    def _broker(self, verb, project=None, target="", approval=None):
        """Record what the Broker would decide for this action. Called just before the action happens; never raises,
        never refuses, never changes the action. Does nothing while phase2_broker_shadow is off."""
        if not self.broker_shadow_on or self.broker is None:
            return
        try:
            req = broker_mod.REQUEST.get()
            if req is None:
                who, dev = broker_mod.system_who(), False
            else:
                tok = req.get("token")
                hit = self.actor_tokens.lookup(tok) if tok and self.actor_tokens else None
                dev = bool(req.get("developer"))
                who = identity_mod.resolve(req.get("asserted"), dev, hit, project)
            if project is None:
                profile = None
            elif registry.paused(project):
                profile = "paused"
            else:
                profile = "ok" if self.policy.profile(project) is not None else "missing"
            facts = dict(approval or {}, developer=dev)
            self.broker.observe(verb, project, target, who, broker_mod.check(verb, who, project, profile, facts))
        except Exception:  # noqa: BLE001 — the shadow record must never touch the action
            if self.broker is not None:
                self.broker.errors += 1

    def _broker_ticket(self, verb, key, env):
        """_broker for a pipeline deploy step on ticket `key`; the approval term reads the ticket's deploy approval."""
        if not self.broker_shadow_on:
            return
        try:
            project = self.tasks.get(key)["project"] if self.tasks.exists(key) else None
            approved = bool(((self.pipeline.work(key) or {}).get("deploy") or {}).get("approvedAt")) if project else False
        except Exception:  # noqa: BLE001
            project, approved = None, False
        self._broker(verb, project, f"{str(key)[:20]} env={str(env)[:20]}", {"deployApproved": approved})

    def _broker_engine_merge(self, project, ticket, work, pr):
        """The Autonomy Engine's merge verdict for the PR ccd is about to merge, for the Broker's approval term. Read
        only; None when it cannot be worked out."""
        if not self.broker_shadow_on:
            return None
        try:
            rollup = pr.get("statusCheckRollup")
            facts = autonomy.facts_of(ticket, work, {
                "files": pr.get("files"), "additions": pr.get("additions"), "deletions": pr.get("deletions"),
                "ci": merge_policy.ci_state(rollup), "ci_passed": autonomy.ci_passed(rollup), "draft": pr.get("isDraft"),
                "mergeable": pr.get("mergeable"), "base": pr.get("baseRefName"),
                "cross_repo": pr.get("isCrossRepository"), "pr_head": pr.get("headRefOid"), "state": pr.get("state")})
            return autonomy.evaluate("merge", self.policy.profile(project), facts).get("outcome")
        except Exception:  # noqa: BLE001
            return None

    def broker_state(self, full=False, limit=50):
        """GET /api/broker: what the Broker would have decided. Read-only."""
        if self.broker is None:
            return {"available": False, "brokerShadow": self.broker_shadow_on}
        try:
            return {"available": True, "brokerShadow": self.broker_shadow_on, "summary": self.broker.summary(),
                    "chain": self.broker.verify(full=full), "recent": self.broker.recent(limit),
                    "errors": self.broker.errors, "terms": list(broker_mod.TERMS), "enforced": False}
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "broker shadow read failed", "error": repr(e)[:200]}))
            return {"available": True, "brokerShadow": self.broker_shadow_on, "error": "the Broker record could not "
                    "be read", "errors": self.broker.errors, "enforced": False}

    def audit_write(self, method, path, status, claimed, body, developer, actor_token, asserted=None):
        """AuditTrail (api.py) after every write that passed Guard. `developer`: whether the request's Developer
        Unlock session was live when it arrived (so a lock is still credited to it). `asserted`: the raw X-CCD-Actor
        header (None when missing), for the Phase 2 shadow record. Records; never raises, never refuses."""
        if self.audit is None:
            return
        try:
            hit = self.actor_tokens.lookup(actor_token) if actor_token and self.actor_tokens else None
            asserted = asserted or None
            who = identity_mod.identify(claimed, bool(developer), hit["actor"] if hit else None,
                                        header_missing=asserted is None)
            shadow = None
            if self.identity_shadow_on:
                try:                 # a shadow-record failure must never cost the audit row
                    shadow = identity_mod.resolve(asserted, bool(developer), hit, self._write_project(path, body))
                except Exception:  # noqa: BLE001
                    self.audit.identity_errors += 1
            self.audit.record(actor=who["actor"], verified=who["verified"], via=who["via"],
                              token_actor=who["tokenActor"], method=method, path=path, status=status, body=body,
                              summary="actor token names a different actor" if who["mismatch"] else
                              audit_mod.SERVICE_NO_HEADER if who["via"] == "token" and not who["verified"] else "",
                              profile_hash=getattr(self.policy, "fingerprint", None), identity=shadow)
        except Exception as e:  # noqa: BLE001 — the audit trail is a record; it must never break a write
            log.warning(json.dumps({"msg": "audit write skipped", "path": str(path)[:100], "error": repr(e)[:200]}))

    def _audit_system(self, ticket, events):
        """What ccd itself did to a ticket in one pipeline step (gates opened, auto-merges, blocks), as system:ccd."""
        if self.audit is None:
            return
        try:
            for kind, text, _data in events:
                if kind == "pipeline.auto_deployed":
                    continue      # CC-128 F5: already written inside the ticket's own transaction
                self.audit.record(actor="system:ccd", verified=True, via="system", method="EVENT", path=str(kind),
                                  status=0, project=ticket.get("project"), ref=ticket.get("key"), summary=text,
                                  profile_hash=getattr(self.policy, "fingerprint", None))
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "audit (system) skipped", "key": ticket.get("key"), "error": repr(e)[:200]}))

    def audit_state(self, actor=None, verified=None, limit=100, full=False):
        if self.audit is None:
            return {"available": False, "events": [], "summary": {}, "chain": {}}
        return {"available": True, "events": self.audit.list(actor, verified, limit), "summary": self.audit.summary(),
                "chain": self.audit.verify(full=full), "identity": self.audit.identity_summary(),
                "identityChain": self.audit.verify_identity(full=full),
                "identityErrors": self.audit.identity_errors, "identityShadow": self.identity_shadow_on}

    def _write_project(self, path, body):
        """The project a write touches, for the shadow record: the project of the ticket the path names (any case, as
        ccd accepts it), else the body's `project` when the path names no ticket. None when neither names one. A body
        `project` never overrides the ticket actually written."""
        m = TICKET_PATH_RE.search(path or "")
        if m:
            if self.tasks is None:
                return None
            key = m.group(1).upper()
            row = self.tasks.db.execute("SELECT project FROM tickets WHERE key=?", (key,)).fetchone()
            if row is None:          # a key minted under a retired prefix (GM-014 → its project)
                row = self.tasks.db.execute("SELECT project FROM task_project_aliases WHERE prefix=?",
                                            (key.rsplit("-", 1)[0],)).fetchone()
            return row[0] if row else None
        if isinstance(body, dict) and isinstance(body.get("project"), str) \
                and identity_mod.PROJECT_RE.fullmatch(body["project"]):
            return body["project"]
        return None

    def actors_state(self):
        if self.actor_tokens is None:
            return {"available": False, "tokens": []}
        return {"available": True, "tokens": self.actor_tokens.list(), "header": "X-CCD-Actor-Token"}

    def act_actor_token(self, op, body, actor="jay", developer=False):
        """Jay issues or revokes an agent's actor token. Jay AND Developer Unlock: a token vouches for an agent."""
        if actor != "jay" or not developer:
            raise ActionError(403, f"Developer Unlock required: {op} an actor token")
        if self.actor_tokens is None:
            raise ActionError(503, "the task system is not enabled")
        try:
            if op == "issue":
                out = self.actor_tokens.issue(body.get("actor"), actor, body.get("ttlDays"), body.get("note") or "",
                                              project=body.get("project"))
                self._event("security", "actor_token.issued", f"Jay issued a {out['kind']} token for {out['actor']} "
                            f"({out['fingerprint']})", data={"actor": out["actor"], "id": out["id"],
                                                             "kind": out["kind"], "project": out["project"]})
                return out
            tid = body.get("id")
            if not isinstance(tid, int) or isinstance(tid, bool) or not -2 ** 62 < tid < 2 ** 62:
                raise ActionError(400, "id must be a number")
            out = self.actor_tokens.revoke(tid, actor)
            self._event("security", "actor_token.revoked", f"Jay revoked actor token {tid} ({out['actor']})",
                        data={"id": tid})
            return out
        except identity_mod.IdentityError as e:
            raise ActionError(e.status, e.message) from None

    def _meter_attribute(self, cwd, branch):
        """(project, ticket key) for a transcript's working directory and branch. A ticket's own worktree wins;
        then a ticket key in the branch or directory name that exists in that project."""
        if not cwd and not branch:
            return None, None
        project = model._pane_project({"cwd": cwd or ""}, self.cfg["projects"], (self.git or {}).get("worktrees")) \
            if cwd else None
        db = self.tasks.db
        if cwd:
            real = os.path.realpath(cwd)
            for r, proj, key in self._meter_worktrees():
                if real == r or real.startswith(r.rstrip("/") + "/"):
                    return proj, key
        for text in (branch or "", os.path.basename(cwd or "")):
            for m in meter_mod.KEY_IN_TEXT.finditer(text):
                row = db.execute("SELECT key, project FROM tickets WHERE key = ? COLLATE NOCASE", (m.group(1),)).fetchone()
                if row and (project is None or row[1] == project):
                    return row[1], row[0]
        return project, None

    def _meter_worktrees(self, ttl=60):
        """Ticket worktrees as (realpath, project, key), longest first, resolved at most once a minute."""
        now = time.monotonic()
        cached = getattr(self, "_mwt", None)
        if cached and now - cached[0] < ttl:
            return cached[1]
        rows = [(os.path.realpath(wt), proj, key) for key, proj, wt in self.tasks.db.execute(
            "SELECT t.key, t.project, w.worktree FROM ticket_work w JOIN tickets t ON t.id = w.ticket_id "
            "WHERE w.worktree IS NOT NULL")]
        rows.sort(key=lambda x: -len(x[0]))
        self._mwt = (now, rows)
        return rows

    def _meter_report(self, key, op, actor, body):
        """A work step's own `usage` (optional). Recorded as reported; never fails the step."""
        if self.meter is None:
            return
        try:
            u = body.get("usage")
            t = self.tasks.get(key) if self.tasks.exists(key) else {}
            ref = u.get("ref") if isinstance(u, dict) and isinstance(u.get("ref"), str) else \
                f"{key}:{op}:{body.get('session') or ''}:{time.time()}"
            self.meter.report(ref, t.get("project"), t.get("key"), actor, u)
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "usage report skipped", "key": str(key)[:40], "error": repr(e)[:200]}))

    METER_EVERY = 300

    async def meter_loop(self):
        """Read new usage from the agents' session logs every few minutes. Files are read off the event loop;
        rows are written on it (tasks.db is one connection)."""
        await asyncio.sleep(60)
        while not self._stopping and self.meter is not None:
            try:
                plan = self.meter.plan()
                results = await asyncio.to_thread(self.meter.read, plan)
                n = self.meter.store(results)
                self.meter_read_at = time.time()          # budgets treat spend as Unknown when this is old (D-024 cl. 17)
                if n:
                    log.info(json.dumps({"msg": "usage metered", "rows": n}))
                self.budget_tick()
            except Exception as e:  # noqa: BLE001 — metering is a record; it never affects anything else
                log.warning(json.dumps({"msg": "usage scan failed", "error": repr(e)[:200]}))
            await asyncio.sleep(self.METER_EVERY)

    def _profile_budgets(self):
        """project key → its profile's [target.budget], for valid profiles that set one."""
        budgets = {}
        for key, rec in (getattr(self.policy, "profiles", None) or {}).items():
            b = ((rec.get("profile") or {}).get("target") or {}).get("budget") if rec.get("valid", True) else None
            if isinstance(b, dict) and b:
                budgets[key] = b
        return budgets

    # ---------- the weekly budget (CC-064 a) ----------

    def _budget_apps(self):
        return {p["key"]: p.get("name") or p["key"] for p in self._projects()}

    def _budget_paused(self):
        return [k for k in self._budget_apps() if registry.paused(k)]

    def _budget_settings(self):
        """The newest saved weekly budget body, or None: with none there are no weekly lines and no alerts."""
        db = getattr(self.tasks, "db", None)
        row = self.tasks.latest_budget_change("settings") if db is not None else None
        return row["body"] if row else None

    def budget_lines(self, project, now=None):
        if not self.budget_holds_on:
            return []
        return [line for line in self.budget_week_state(now)["lines"]
                if line["holdLevel"] and (line["scope"] == "account" or line["key"] == project)]

    def budget_level(self, project, now=None):
        return max((line["holdLevel"] for line in self.budget_lines(project, now)), default=0)

    def _reminder_hold(self, project, now=None):
        try:
            return self.budget_level(project, now)
        except Exception as e:  # CC-086: a failed read must not send a reminder or stop the loop.
            log.warning("budget hold read failed for %s: %s", project, repr(e)[:160])
            return None

    def budget_gate(self, op, project, ticket, actor, model=None, fields=None):
        if actor == "jay" or not self.budget_holds_on:
            return
        fields = fields or {}
        # CC-086: a legacy status edit can start work without going through the pipeline.
        starts_work = (op == "edit" and fields.get("status") in workmode_mod.STARTED
                       and ticket.get("status") not in workmode_mod.STARTED)
        if op in ("edit", "criteria") and not starts_work:
            # Most edits are result steps. Read the budget only for a possible priority or exemption change.
            if not fields.keys() & {"priority", "type", "labels", "flags", "needs_jay"}:
                return
        lines = self.budget_lines(project)
        if not lines:
            return
        line = max(lines, key=lambda item: item["holdLevel"])
        level = line["holdLevel"]
        priorities = workmode_mod.PRIORITY_RANK
        labels = fields.get("labels")
        flags = fields.get("flags")
        raises_priority = priorities.get(str(fields.get("priority")), 4) < priorities.get(ticket.get("priority"), 4)
        adds_exemption = (
            (fields.get("type") == "SECURITY" and ticket.get("type") != "SECURITY")
            or (isinstance(labels, list) and any(isinstance(label, str) and label in workmode_mod.EXEMPT_LABELS
                and label not in (ticket.get("labels") or ()) for label in labels))
            or ("needs_jay" not in (ticket.get("flags") or ()) and
                (fields.get("needs_jay") if "needs_jay" in fields else
                 isinstance(flags, dict) and flags.get("needs_jay")))
        )
        # CC-086: intake requires an initial priority even for tickets already exempt from holds.
        initial_intake = op == "intake" and ticket.get("priority") == "NO_PRIORITY"
        if op == "create" or adds_exemption:
            allowed = False
        elif workmode_mod.budget_exempt(ticket) and (initial_intake or not raises_priority):
            allowed = True
        elif raises_priority:
            allowed = False
        elif level >= 95 and (starts_work or op in ("intake", "start")):
            allowed = False
        elif op in ("edit", "criteria") and not starts_work:
            allowed = True
        else:
            allowed = workmode_mod.budget_movable(ticket, level)
            if allowed and op == "role" and isinstance(model, str):
                model = model.lower().strip()
                if model.startswith("fable"):
                    allowed = False
                elif model.startswith("opus"):
                    size = self.pipeline.flow_of(ticket["key"], ticket)[0]["size"]
                    allowed = size == "risky" or "needs_jay" in (ticket.get("flags") or ())
        if not allowed:
            raise ActionError(409, f"Budget hold (Estimate): {line['name']} at {level}% this week. "
                                   "Jay can release it on Budgets.")

    def budget_press(self, op, project, over_budget_ok, *, lines=None):
        if lines is None:
            lines = self.budget_lines(project)
        if not lines:
            return None
        if over_budget_ok is not True:
            # Messages already renders period and pct; the weekly report uses spentUsd for assessed spend.
            return {"ok": False, "needsApproval": True, "overBudget": [
                        dict(line, period="week", assessedUsd=line["spentUsd"]) for line in lines],
                    "error": "Estimate: this press is over the weekly budget. Agents remain held on LOW and "
                             "MEDIUM work and night-shift reminders stay off. See Release on Budgets.",
                    "releasePath": "#/budgets"}
        self._event("budget", "budget.over_budget_press", f"Jay approved {op} over budget",
                    project=project, severity="warn", data={"operation": op, "count": len(lines)})
        return None

    def budget_week_state(self, now=None, *, include_holds=True):
        """The weekly budget for /api/usage: lines with levels, the settings, who last saved them. Works with the
        onboarding groundwork off. Every dollar figure is an estimate and says so."""
        now = time.time() if now is None else now
        db = getattr(self.tasks, "db", None)
        apps = self._budget_apps()
        if db is None:
            return {"enabled": False, "lines": [], "apps": [], "currency": "USD", "estimate": True,
                    "holds": {"on": self.budget_holds_on},
                    "note": budgets_mod.ESTIMATE}
        changes = self.tasks.list_budget_changes(limit=11)
        row = changes[0] if changes else None
        settings = row["body"] if row else None
        # An app added after the last save has no share yet (0); one that no longer exists drops out.
        if settings is not None:
            # CC-064: a paused app owns no share, even if it was paused after the save (its line reads "no budget").
            settings = dict(settings, shares={a: 0 if registry.paused(a) else settings["shares"].get(a, 0) for a in apps})
        releases = None
        if settings is not None and include_holds and self.budget_holds_on:
            releases = self.tasks.budget_releases(budgets_mod.week_key(now, settings.get("week")))
        out = budgets_mod.week_report(db, now, settings, apps, meter_at=self.meter_read_at, names=apps,
                                      releases=releases)
        out["holds"] = {"on": self.budget_holds_on}
        if releases is None:
            for line in out["lines"]:
                line.update(holdLevel=0, release=None)
        out["apps"] = [{"key": k, "name": n, "paused": bool(registry.paused(k))} for k, n in apps.items()]
        out["defaultWeek"] = dict(budgets_mod.DEFAULT_WEEK)
        out["changedAt"], out["changedBy"] = (row["at"], row["actor"]) if row else (None, None)
        out["changes"] = [
            {**{k: change[k] for k in ("at", "actor", "via", "jayMessageId")},
             "moved": budgets_mod.share_diff(
                 changes[i + 1]["body"]["shares"] if i + 1 < len(changes) else {}, change["body"]["shares"])}
            for i, change in enumerate(changes[:10])
        ]
        return out

    def budget_release(self, body, actor="jay", developer=False):
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: the budget is Jay's")
        ts = self._need_tasks()
        try:
            release = budgets_mod.clean_release(body)
        except budgets_mod.BudgetError as e:
            raise ActionError(400, str(e))
        now = time.time()
        state = self.budget_week_state(now)
        if release["week"] != (state.get("weekKey") or budgets_mod.week_key(now)):
            raise ActionError(400, "release must name the current budget week")
        line = next((line for line in state["lines"] if
                     (line["scope"], line["key"]) == (release["scope"], release["key"])), None)
        if not line or not line["holdLevel"]:
            raise ActionError(409, "Estimate: this line has no hold to release on Budgets")
        ts.add_budget_change(actor, "hq", "release", release)
        self._event("budget", "budget.release", "weekly budget release saved", data=release)
        return {"ok": True, "budgetWeek": self.budget_week_state(now)}

    def budget_settings_set(self, body, actor="jay", developer=False):
        """POST /api/budgets/week {weekUsd, weekTokens?, shares, week?}: Jay with Developer Unlock saves the
        weekly estimated-dollar budget and each app's share (whole percent, summing to 100). Appends a
        budget_changes row; changes no work and holds nothing."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: the budget is Jay's")
        ts = self._need_tasks()          # CC-064: task system off is a controlled 503 like every task route, not a 500
        try:
            clean = budgets_mod.clean_settings(body, list(self._budget_apps()), paused=self._budget_paused())
        except budgets_mod.BudgetError as e:
            raise ActionError(400, str(e))
        ts.add_budget_change(actor, "hq", "settings", clean)
        self._event("action", "action.budget_settings", "weekly budget saved", data={"kind": "budget_settings"})
        return self.budget_week_state()

    def budget_shares_set(self, body, actor):
        """CC-087: one budget-share write on Jay's cited, proven CTO instruction."""
        mid = body.get("jayMessageId") if isinstance(body, dict) else None
        try:
            moved = self._record_budget_shares(body, actor)
        except (ActionError, tasks_mod.TaskError) as e:
            # A refusal can name the cite and a fixed reason, never the cited text or submitted values.
            self._event("budget", "budget.shares_refused", "CTO share change refused", severity="warn",
                        data={"kind": "budget_shares_refused", "status": e.status, "reason": e.message,
                              "messageId": mid if type(mid) is int and 0 < mid < chat_mod.ID_MAX else None})
            raise ActionError(e.status, e.message) from None
        apps = self._budget_apps()
        summary = ", ".join(f"{apps[m['app']]} {m['from']}% → {m['to']}%" for m in moved)
        text = (f"The CTO changed the weekly shares on your message #{mid}: {summary}. "
                "Estimate, not your bill. To undo, move the sliders on Budgets.")
        # The committed budget row is authoritative even if one of the notices is unavailable.
        try:
            self.chat.add(chat_mod.CTO, "lead", "ccd", text, via="cli")
        except (OSError, sqlite3.Error, chat_mod.ChatError) as e:
            log.warning("CC-087 share change notice not posted: %s", type(e).__name__)
        try:
            self._event("budget", "budget.shares", text, data={"kind": "budget_shares", "messageId": mid})
        except sqlite3.Error as e:
            log.warning("CC-087 share change event not posted: %s", type(e).__name__)
        return self.budget_week_state()

    def _record_budget_shares(self, body, actor):
        if actor != "agent:cto":
            raise ActionError(403, "only the CTO moves shares on Jay's message; Jay uses the sliders")
        if not isinstance(body, dict) or set(body) - {"shares", "jayMessageId"}:
            raise ActionError(400, "only shares and jayMessageId may be submitted")
        mid = body.get("jayMessageId")
        if type(mid) is not int or not 0 < mid < chat_mod.ID_MAX:
            raise ActionError(400, "cite Jay's CTO instruction with a valid jayMessageId")
        ts = self._need_tasks()
        if self.chat is None:
            raise ActionError(503, "Messages is unavailable; no shares were changed")
        try:
            msg = self.chat.get(mid)
        except chat_mod.ChatError:
            raise ActionError(403, "cite Jay's own message in the CTO conversation") from None
        if msg["conversation"] != chat_mod.CTO or msg["ref"] not in (None, chat_mod.REQUEST_SOURCE_REF):
            # CC-093 marks Jay's own proven top-level words as a direct request; any other ref is a relay.
            raise ActionError(403, "cite Jay's own unrelayed message in the CTO conversation")
        proof = self.chat.proof(mid)
        if msg["side"] != "jay" or msg["author"] != "jay" or not proof \
                or {"app": "developer", "slack": "slack"}.get(msg["via"]) != proof:
            raise ActionError(403, "that message is not proven to be Jay's; ask him in Slack or HQ with Developer Unlock")
        apps = self._budget_apps()
        with ts.batch():
            now = time.time()
            if not 0 <= now - msg["at"] <= 24 * 3600:
                raise ActionError(409, "ask Jay for a fresh instruction less than 24 hours old")
            row = ts.latest_budget_change()
            if row is None:
                raise ActionError(409, "set a weekly budget first")
            if ts.budget_message_used(mid):
                raise ActionError(409, "that message already moved shares; ask Jay for a new instruction")
            if msg["at"] <= row["at"]:
                raise ActionError(409, "the budget changed after that message; ask Jay for a new instruction")
            before = row["body"]
            try:
                clean = budgets_mod.clean_settings(dict(before, shares=body.get("shares")), apps, self._budget_paused())
            except budgets_mod.BudgetError as e:
                raise ActionError(400, str(e)) from None
            moved = budgets_mod.share_diff(before["shares"], clean["shares"])
            if any(not m["from"] or not m["to"] for m in moved):
                raise ActionError(400, "only Jay can set a share to zero or raise it from zero")
            if not 1 <= sum(max(0, m["to"] - m["from"]) for m in moved) <= 25:
                raise ActionError(400, "move between 1 and 25 percentage points")
            if not re.search(r"\bshares?\b", msg["text"], re.IGNORECASE):
                raise ActionError(403, "Jay's message must ask for a share change")
            for m in moved:
                app = m["app"]
                project = registry.PROJECTS.get(app) or {}
                names = (project.get("name"), project.get("prefix"))
                if not any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", msg["text"], re.IGNORECASE)
                           for name in names if name):
                    raise ActionError(403, f"Jay's message must name every changed app, including {app}")
            ts.add_budget_change(actor, "cto", "settings", clean, jay_message_id=mid, at=now)
        return moved

    def budget_tick(self, now=None):
        """After each meter pass: post one Messages alert per line and level per week (50, 80, 95, 100). Nothing is
        posted until the meter has read the logs lately (the spend is then unknown), except that the alert record
        (the event) still owed for an alert already posted is retried first, stale or not; Slack gets it only where
        ccd's Slack routing sends that alert. Post first, then record. A failed post is tried again
        next tick, but only in the same week (CC-064, Codex round 2, finding 2: a failure at the last reading before
        the reset loses that week's alert), and a post whose row was saved but could not be read back looks failed, so
        the next tick posts it again (finding 1). Once the Messages row exists, ccd keeps what it still owes (the event, the
        marker) in memory and retries only those every tick, so a failing event store or marker never repeats the
        row or the Slack message. A ccd restart forgets that memory: an event still unwritten at the restart is lost,
        so Slack never gets that alert, while its Messages row stays and, once the marker was written, is not posted
        again; and each restart while the marker still cannot be written posts the row once more and, when that
        row's event is written, sends its Slack message once more (the marker is then the only record). Returns the
        alerts posted."""
        now = time.time() if now is None else now
        posted = []
        try:
            if self.chat is None or getattr(self.tasks, "db", None) is None or self._budget_settings() is None:
                return posted
            for k, o in list(self._budget_owed.items()):   # what an earlier tick posted but could not write yet
                self._budget_settle(k, o)
            state = self.budget_week_state(now, include_holds=False)
            if state["stale"]:
                return posted
            for line in state["lines"]:
                conv = chat_mod.CTO if line["scope"] == "account" else line["key"]
                if conv not in self.chat_ids():
                    continue
                key = f"budget:alerts:{line['scope']}:{line['key']}:{state['weekKey']}"
                owed = self._budget_owed.get(key)
                rec = self.store.get(key)[0]
                if owed:                                    # still unwritten: memory is the record, not the store
                    rec = {"sent": sorted(set((rec or {}).get("sent", [])) | set(owed["rec"]["sent"]))}
                level, rec = budgets_mod.alert_due(line, rec)
                if level is None:
                    continue
                text = budgets_mod.alert_text(line, state["weekKey"])
                try:
                    msg = self.chat.add(conv, "lead", "ccd", text, via="cli")
                except Exception as e:  # noqa: BLE001 — not recorded, so the next tick tries again
                    log.warning(json.dumps({"msg": "budget alert not posted", "line": key, "error": repr(e)[:160]}))
                    continue
                posted.append({"line": key, "level": level, "conversation": conv, "messageId": msg["id"]})
                # budget.alert, not chat.reply: no lead wrote it, and Slack posts it as the app (notify.py).
                ev = (("budget", "budget.alert", text), {
                    "severity": "warn" if level >= 95 else "info", "project": None if conv == chat_mod.CTO else conv,
                    "data": {"kind": "budget_alert", "conversation": conv, "messageId": msg["id"]}})
                # A later level keeps an earlier level's unwritten event (it is a different message).
                owed = {"rec": rec, "wrote": False, "events": (owed["events"] if owed else []) + [ev]}
                self._budget_owed[key] = owed
                self._budget_settle(key, owed)
        except Exception as e:  # noqa: BLE001 — an alert is a notice; it never affects the meter loop
            log.warning(json.dumps({"msg": "budget tick failed", "error": repr(e)[:200]}))
        return posted

    def _budget_settle(self, key, owed):
        """Write what a posted alert still owes: its event (Slack follows it) and its once-per-week marker. Each is
        tried on its own and again on every tick until it lands, and nothing here posts a Messages row, so a failing
        event store or marker can never repeat the alert (CC-064, Codex round 1). Done: the entry is dropped."""
        while owed["events"]:
            args, kw = owed["events"][0]
            try:
                self._event(*args, **kw)
                owed["events"].pop(0)
            except Exception as e:  # noqa: BLE001
                log.warning(json.dumps({"msg": "budget alert event not recorded", "line": key, "error": repr(e)[:160]}))
                break
        if not owed["wrote"]:
            try:
                self.store.put(key, owed["rec"])
                owed["wrote"] = True
            except Exception as e:  # noqa: BLE001
                log.warning(json.dumps({"msg": "budget alert not recorded", "line": key, "error": repr(e)[:160]}))
        if owed["wrote"] and not owed["events"]:
            self._budget_owed.pop(key, None)

    def usage_state(self, days=14):
        if self.meter is None:
            return {"available": False, "budgetWeek": self.budget_week_state()}
        budgets = self._profile_budgets()
        return dict(self.meter.summary(days, budgets), available=True, budgetWeek=self.budget_week_state(),
                    note="Estimate at Anthropic list prices; subscription plans are not billed per token. "
                         "Codex usage is counted in tokens only. " +
                         ("Weekly budget holds are on." if self.budget_holds_on else "Budgets are shown, not enforced."))

    def _ledger_start(self):
        """At start: Jay's policy decisions become Decision records; every open gate gets its pending Approval."""
        if self.ledger is None:
            return
        try:
            seeded = self.ledger.seed_policy(self.policy)
            rows = self.tasks.db.execute(
                "SELECT t.id, t.project, t.key, t.status, t.archived FROM tickets t WHERE t.id IN ("
                "SELECT ticket_id FROM ticket_work WHERE gate IS NOT NULL UNION "
                "SELECT ticket_id FROM approvals WHERE state IN ('pending', 'approved'))").fetchall()
            backfilled = self.ledger.reconcile(
                [(tid, project, key, self.pipeline.work(key), bool(archived) or status in pipeline_mod.CLOSED_STATUSES)
                 for tid, project, key, status, archived in rows], self.policy.fingerprint)
            if seeded or backfilled:
                self._event("tasks", "ledger.start", f"recorded {seeded} policy decision(s) and {backfilled} open gate(s)",
                            data={"decisions": seeded, "approvals": backfilled})
        except Exception as e:  # noqa: BLE001 — the ledger is a record; it must never stop ccd starting
            log.warning(json.dumps({"msg": "ledger start skipped", "error": repr(e)[:200]}))

    def _ledger_record(self, ticket, events):
        """Mirror one pipeline step into Approval and Decision records. Never raises, never changes the step."""
        if self.ledger is None:
            return
        try:
            key = ticket["key"]
            tid = self.tasks._id_of(key)
            if not self.ledger.needs_look(tid, events):
                return
            status, archived = self.tasks.db.execute("SELECT status, archived FROM tickets WHERE id=?", (tid,)).fetchone()
            self.ledger.observe(tid, ticket["project"], key, self.pipeline.work(key), events, self.policy.fingerprint,
                                closed=bool(archived) or status in pipeline_mod.CLOSED_STATUSES)
        except Exception as e:  # noqa: BLE001
            log.warning(json.dumps({"msg": "ledger skipped a step", "key": ticket.get("key"), "error": repr(e)[:200]}))

    def ledger_state(self, project=None, state=None, limit=100):
        """GET /api/decisions: Decision and Approval records. Read-only."""
        if self.ledger is None:
            return {"available": False, "decisions": [], "approvals": [], "counts": {}}
        return {"available": True, "decisions": self.ledger.decisions(project, limit),
                "approvals": self.ledger.approvals(state, limit, project), "counts": self.ledger.counts(project)}

    def autonomy_state(self):
        """GET /api/autonomy: the shadow record's summary. Read-only."""
        if self.shadow is None:
            return {"mode": "shadow", "engine": autonomy.ENGINE_VERSION, "total": 0, "agree": 0, "disagree": 0,
                    "counts": {}, "missing": {}, "disagreements": [], "available": False}
        return dict(self.shadow.summary(), available=True, policy=self.policy.fingerprint)

    def task_comment(self, key, body, actor="jay"):
        ticket = self._wrap(self._need_tasks().comment, key, body, actor)
        self._task_event("task.commented", ticket, "note added", {"count": len(ticket["comments"])})
        return self._with_work([ticket])[0]

    def task_relate(self, key, kind, target, remove=False, actor="jay"):
        ticket, changed = self._wrap(self._need_tasks().relate, key, kind, target, actor, remove)
        if changed:
            other = self._wrap(self._need_tasks().get, target)
            for t in (ticket, other):
                self._task_event("task.updated", t, "relations changed", {"kind": "relations"})
        return self._with_work([ticket])[0]

    def task_link(self, key, body, actor="jay"):
        provider = str(body.get("provider") or "github")
        if provider == "messages":
            raise ActionError(400, "Message request links are recorded only when filing the request.")
        kind = str(body.get("kind") or "pr")
        # CC-073: a kind=pr link (add or remove) decides which PR moves, reviews or merges an unpinned ticket
        # (_ticket_prs, _ticket_automation), so only the lead or Jay may write one; the lead pins with
        # pipeline_cli link. Allow-list on LEADS, checked before any write, on the same `kind` tasks.link gets.
        # Limit: `actor` is the self-asserted X-CCD-Actor (a caller that omits it is jay), so this stops
        # honest or mis-scoped agents, not a hostile one; required actor tokens (Phase 2) close that.
        if kind == "pr" and actor not in pipeline_mod.LEADS:
            raise ActionError(403, "a PR link is the lead's or Jay's: the lead pins it "
                                   "(pipeline_cli link KEY --pr owner/repo#N)")
        ticket, changed = self._wrap(self._need_tasks().link, key, provider,
                                     kind, body.get("ref"), body.get("url"),
                                     body.get("title"), actor, None, bool(body.get("remove")))
        if changed:
            self._task_event("task.updated", ticket, f"{'unlinked' if body.get('remove') else 'linked'} "
                             f"{kind} {body.get('ref')}", {"kind": "links"})
        return self._with_work([ticket])[0]

    def task_import_preview(self):
        """Runs in a worker thread, on its own read-only connection to tasks.db."""
        reader = self._need_tasks().reader()
        try:
            return importer.preview(self.cfg["projects"], self._gh_data(), reader)
        finally:
            if reader is not self.tasks:
                reader.close()

    def _auto(self, key, frm, to, trigger):
        """One automatic status move, if the ticket is still in `frm` and Jay has not overridden it.

        Jay wins: if the last status change was a manual edit (no trigger recorded)
        moving the ticket away from `to`, automation does not move it back. A pipeline
        step (rework, review, ...) always records a trigger, so it is not an override.
        Actor system:automation, trigger recorded with the change.
        """
        t = self.tasks.get(key)
        if t["status"] not in frm:
            return t
        last = self.tasks.last_status_event(key)
        if last and not last["actor"].startswith("system:") and last["trigger"] is None and last["from"] == to:
            return t
        ticket, changes = self.tasks.update(key, {"status": to}, "system:automation", trigger=trigger)
        self._announce(ticket, changes)
        return ticket

    def _replaced_pr(self, k, branch0, ref, pr, data, fresh, repo):
        """CC-174: the PR the ticket names, when this snapshot proves it closed and `ref` is its replacement; else None
        and sync_pr is called exactly as before. Closed is only ever seen as absent, so every guard must hold: a fresh
        poll, a complete open list (a cut-short list could hide a still-open PR), the named PR in neither the open nor
        the merged list, this PR newer (numbers only grow, so a late node of an older PR never qualifies) and on the
        branch the ticket already had. A pinned ticket never gets here (the pin loop skips it).
        CC-220: and a same-repo PR. GitHub gives a fork PR's headRefName without its owner, so the branch check alone
        would let an outside fork take over the ticket's review. Fail closed: isCrossRepository must be False."""
        if (not fresh or data.get("prsTruncated") is not False or not branch0 or pr.get("headRefName") != branch0
                or pr.get("isCrossRepository") is not False):
            return None
        a = self.pipeline.named_pr(k)
        pa, pb = pipeline_mod.Pipeline._pr_number(a), pipeline_mod.Pipeline._pr_number(ref)
        if not (pa and pb and pa[0] == pb[0] == repo.lower() and pb[1] > pa[1]):
            return None
        listed = {f"{repo}#{x.get('number')}".lower() for key in ("prs", "merged") for x in (data.get(key) or [])
                  if isinstance(x, dict)}
        return None if a.lower() in listed else a

    def _ticket_automation(self):
        """GitHub → tickets, only on deterministic triggers.

          open PR whose title or branch LEADS with a key (same project) → link it, set branch
          ...ticket READY_TO_IMPLEMENT or IN_PROGRESS                      → IN_REVIEW
          linked PR approved, no failing or pending check ("–": no checks at all, said as such), not draft,
          ticket IN_REVIEW                                                 → READY_TO_MERGE
          linked PR no longer ready, ticket READY_TO_MERGE                 → IN_REVIEW
          linked PR merged into the project's delivery branch, IN_REVIEW/READY_TO_MERGE → VERIFYING
          (a PR merged into another branch is linked as related work and moves nothing)

        A merge moves a ticket once; a reopened ticket waits for a new merge. GitHub keeps listing a merged PR,
        so the move is skipped when automation already made it for that PR (a status event with trigger
        "PR #n merged"), or when the pipeline already recorded that merge. Known gap: a by-hand move to
        VERIFYING leaves no automation event, so an old merge can still fire after a later reopen.

        Once per fresh GitHub poll per project. Never closes a ticket
        (VERIFYING → DONE is a verifier's or Jay's call) and never undoes a
        status Jay set by hand.
        """
        if self.tasks is None:
            return
        prefixes = self.tasks.key_prefixes()  # a retired prefix still owns its old keys
        # CC-071: pinned PRs (lowercase ref -> owner key) and the tickets that hold any pin, once per run. A pinned
        # PR moves only its owner; a pinned ticket ignores every other PR, key-led or linked by hand.
        pins, pinned = self.pipeline.pins(), self.pipeline.pinned_keys()
        for p in self.cfg["projects"]:
            g = self.gh.get(p["key"]) or {}
            if g.get("error") or not g.get("data") or self._auto_seen.get(p["key"]) == g.get("asOf"):
                continue
            self._auto_seen[p["key"]] = g.get("asOf")
            data = g["data"]
            # CC-076: only a merge into the delivery branch is delivery; a stacked PR's merge is related work.
            target = p.get("branch") or "main"
            # Stored data from before this process started never moves a pinned ticket.
            fresh = bool(g.get("asOf")) and g["asOf"] >= self.started

            def mine(k):
                return prefixes.get(k.rsplit("-", 1)[0]) == p["key"] and self.tasks.exists(k)

            for pr in data.get("prs") if isinstance(data.get("prs"), list) else []:
                try:
                    n = pr["number"]
                    ref = f"{p['repo']}#{n}"
                    if ref.lower() in pins:
                        if fresh:
                            self._base_alert(pins[ref.lower()], ref, pr.get("baseRefName"), "before_merge")  # CC-110
                            self._pin_open(pins[ref.lower()], pr, ref, g.get("asOf"))
                        continue
                    keys = [k for k in self.tasks.pr_keys(pr.get("title", ""), pr.get("headRefName", "")) if mine(k)
                            and k not in pinned]
                    keys += [k for k in self.tasks.keys_linked("github", "pr", ref) if k not in keys and mine(k)
                             and k not in pinned]
                    ci = model.ci_mark(pr.get("statusCheckRollup"))
                    ready = pr.get("reviewDecision") == "APPROVED" and ci in ("✓", "–") and not pr.get("isDraft")
                    # What the pipeline needs to tie a recorded review to this PR's current head.
                    # "–" (no checks configured) counts as ready, as for GitHub approvals above, but the
                    # pipeline says "no CI checks" for it, never "green" (ciNone).
                    # CC-112: with the changed files too (as _pin_open does), so the board and the gates read one route.
                    pr_state = self._pr_of(ref, pr, g.get("asOf"))
                    for k in keys:
                        if not self.tasks.has_link(k, "github", "pr", ref):
                            t, _ = self.tasks.link(k, "github", "pr", ref, github.pr_ref_url(ref), pr.get("title"),
                                                   "system:automation", trigger=f"PR #{n} title or branch leads with {k}")
                            self._task_event("task.updated", t, f"linked PR #{n}", {"kind": "links"})
                        if pr.get("baseRefName") and pr["baseRefName"] != target:
                            if fresh and self.pipeline.participating(k) and self.pipeline.approved_at_head(k, pr_state["head"], ref):
                                self._base_alert(k, ref, pr["baseRefName"], "before_merge")  # CC-110
                            continue  # linked for context; a stacked PR is not this ticket's delivery
                        if self.pipeline.participating(k) and not self.pipeline.poll_fresh(k, pr_state):
                            continue  # CC-112 c2: a stale poll result moves nothing, the move to review included
                        t = self.tasks.get(k)
                        branch0 = t["branch"]       # CC-174: the branch as recorded before this poll fills it
                        if not t["branch"] and pr.get("headRefName"):
                            t, ch = self.tasks.update(k, {"branch": pr["headRefName"]}, "system:automation",
                                                      trigger=f"PR #{n} head branch")
                            self._announce(t, ch)
                        # A pipeline ticket reaches review only through `start` (branch, worktree, lane):
                        # a PR opened before start waits; the next poll after start moves it.
                        frm = ("IN_PROGRESS",) if self.pipeline.participating(k) else ("READY_TO_IMPLEMENT", "IN_PROGRESS")
                        if not self.pipeline.participating(k):
                            self._auto(k, frm, "IN_REVIEW", f"PR #{n} is open")
                        elif self.pipeline.new_head(k, pr_state):
                            # After a rework the ticket returns to review only on a PR or head that neither the
                            # review nor the rework (its recorded open PRs) has seen.
                            sha = pr_state["head"][:7]
                            why = (f"PR #{n} new head {sha} after rework" if self.pipeline.rework_prs(k) is not None
                                   else f"PR #{n} new head {sha}" if self.pipeline.review_head(k)
                                   else f"PR #{n} is open")
                            self._auto(k, frm, "IN_REVIEW", why)
                        if self.pipeline.participating(k):
                            # A pipeline ticket: only its recorded review, tied to this PR's head, decides.
                            self._pipeline_result(*self.pipeline.sync_pr(
                                k, self._with_base_merge(k, p["repo"], pr_state), ordered=True,
                                replaces=self._replaced_pr(k, branch0, ref, pr, data, fresh, p["repo"])))
                        elif ready:
                            self._auto(k, ("IN_REVIEW",), "READY_TO_MERGE",
                                       f"PR #{n} approved, {'no CI checks' if ci == '–' else 'checks green'}, not draft")
                        else:
                            self._auto(k, ("READY_TO_MERGE",), "IN_REVIEW",
                                       f"PR #{n} no longer approved with green checks")
                except Exception as e:  # noqa: BLE001 — one odd PR must not fail the snapshot
                    log.warning(json.dumps({"msg": "ticket automation skipped a PR", "error": repr(e)[:200]}))
            for m in data.get("merged") if isinstance(data.get("merged"), list) else []:
                try:
                    ref = f"{p['repo']}#{m['number']}"
                    why = f"PR #{m['number']} merged"
                    # CC-071's pin is checked before CC-076's delivery-branch rule: the lead named this PR as the
                    # ticket's delivery, and pin_merged still needs an approval at the merged head.
                    if ref.lower() in pins:
                        if fresh:
                            self._base_alert(pins[ref.lower()], ref, m.get("baseRefName"), "after_merge")  # CC-110
                            self._pipeline_result(*self.pipeline.pin_merged(
                                pins[ref.lower()], ref, m.get("headRefOid"), self._commit_oid(m)))
                        continue
                    base = m.get("baseRefName")
                    if base != target:
                        for k in self.tasks.pr_keys(m.get("title", ""), m.get("headRefName") or "") + \
                                self.tasks.keys_linked("github", "pr", ref):
                            if fresh and mine(k) and k not in pinned and self.pipeline.participating(k) \
                                    and self.pipeline.approved_at_head(k, m.get("headRefOid"), ref):
                                self._base_alert(k, ref, base, "after_merge")  # CC-110
                        if base:
                            # Merged into a feature branch (a stacked PR) before it was ever seen open: keep it as
                            # related work, once (has_link makes a later poll a no-op), and move nothing.
                            for k in self.tasks.pr_keys(m.get("title", ""), m.get("headRefName") or ""):
                                if mine(k) and k not in pinned and not self.tasks.has_link(k, "github", "pr", ref):
                                    t, _ = self.tasks.link(k, "github", "pr", ref, github.pr_ref_url(ref),
                                                           m.get("title"), "system:automation",
                                                           trigger=f"PR #{m['number']} merged into {base}")
                                    self._task_event("task.updated", t, f"linked PR #{m['number']} (merged into {base})",
                                                     {"kind": "links"})
                        continue  # an unknown base (null) waits for a poll that knows it
                    for k in self.tasks.keys_linked("github", "pr", ref):
                        if k in pinned or not mine(k):
                            continue
                        # A merge moves a ticket once. GitHub keeps listing a merged PR for a while, so after a
                        # reopen or rework the old merge must not send the ticket on to VERIFYING again.
                        if self.tasks.moved_by(k, "VERIFYING", why) or (
                                self.pipeline.participating(k) and self.pipeline.merged_pr(k) == ref):
                            continue
                        # CC-117: read the commit id before the move: a mergeCommit that is not an object raised after
                        # the ticket was in VERIFYING, leaving that merge with no allowedBy record.
                        sha = self._commit_oid(m)
                        self._auto(k, ("IN_REVIEW", "READY_TO_MERGE"), "VERIFYING", why)
                        if self.pipeline.participating(k):
                            self._pipeline_result(*self.pipeline.merged(k, ref, sha, head=m.get("headRefOid")))
                except Exception as e:  # noqa: BLE001
                    log.warning(json.dumps({"msg": "ticket automation skipped a merge", "error": repr(e)[:200]}))
        # Repositories only a pin points at (jay-dev): pinned refs only, never key-led, independent of any project's
        # poll, each gated on its own error and asOf.
        for slug, entry in list(self.gh_repos.items()):
            if entry.get("error") or not entry.get("data") or not entry.get("asOf") or entry["asOf"] < self.started \
                    or self._auto_seen.get(("repo", slug)) == entry["asOf"]:
                continue
            self._auto_seen[("repo", slug)] = entry["asOf"]
            data = entry["data"]
            for pr in data.get("prs") if isinstance(data.get("prs"), list) else []:
                try:
                    ref = f"{entry['slug']}#{pr['number']}"
                    if ref.lower() in pins:
                        self._base_alert(pins[ref.lower()], ref, pr.get("baseRefName"), "before_merge")  # CC-110
                        self._pin_open(pins[ref.lower()], pr, ref, entry["asOf"])
                except Exception as e:  # noqa: BLE001
                    log.warning(json.dumps({"msg": "ticket automation skipped a pinned PR", "error": repr(e)[:200]}))
            for m in data.get("merged") if isinstance(data.get("merged"), list) else []:
                try:
                    ref = f"{entry['slug']}#{m['number']}"
                    if ref.lower() in pins:
                        self._base_alert(pins[ref.lower()], ref, m.get("baseRefName"), "after_merge")  # CC-110
                        self._pipeline_result(*self.pipeline.pin_merged(
                            pins[ref.lower()], ref, m.get("headRefOid"), self._commit_oid(m)))
                except Exception as e:  # noqa: BLE001
                    log.warning(json.dumps({"msg": "ticket automation skipped a pinned merge", "error": repr(e)[:200]}))

    @staticmethod
    def _commit_oid(m):
        """CC-117: the merge commit id of a polled merged node; anything that is not an object counts as no id."""
        c = m.get("mergeCommit")
        return c.get("oid") if isinstance(c, dict) else None

    def _base_alert(self, owner, pr_ref, base, stage):
        """CC-110: a delivery PR (approved or pinned) whose base is not the project branch. Called only from the GitHub
        poll; the pipeline writes it once per (PR, base, stage) and the notifier posts it."""
        if not base or not owner or not self.tasks.exists(owner):
            return
        target = (self._project(self.tasks.get(owner)["project"]) or {}).get("branch") or "main"
        if base == target:
            return
        self._pipeline_result(*self.pipeline.base_changed(owner, pr_ref, base, target, stage))

    def _pin_open(self, owner, pr, ref, seq=None):
        """CC-071: a pinned PR is open: its owner reaches review on the PR's first or a new head, and its recorded
        review is tied to the head (sync_pr), exactly as for a key-led PR but with the pin's own spelling of the ref."""
        pin = self.pipeline.pin_of(owner)
        st = dict(self._pr_of(pin or ref, pr, seq))
        if not pin or not self.tasks.exists(owner):
            return
        if pr.get("baseRefName") and pr["baseRefName"] != ((self._project(self.tasks.get(owner)["project"]) or {}).get("branch") or "main"):
            return  # CC-110: a retargeted pin is not this ticket's delivery; the poll's base alert says so once
        # CC-071 (Codex round 5): a poll node without a head is not an observation; "" would count as a new
        # head and move the pinned ticket to review.
        if not st["head"]:
            return
        # CC-112 c2: the ordering check comes before anything this poll writes, new_head's move to review included.
        if not self.pipeline.poll_fresh(owner, st):
            return
        if self.pipeline.new_head(owner, st):
            sha = st["head"][:7]
            why = (f"PR #{pr['number']} new head {sha} after rework" if self.pipeline.rework_prs(owner) is not None
                   else f"PR #{pr['number']} new head {sha}" if self.pipeline.review_head(owner)
                   else f"PR #{pr['number']} is open")
            self._auto(owner, ("IN_PROGRESS",), "IN_REVIEW", why)
        self._pipeline_result(*self.pipeline.sync_pr(
            owner, self._with_base_merge(owner, ref.rsplit("#", 1)[0], st), ordered=True))

    # ---------- auto-merge (CC-025, docs/adr/0007-auto-merge-policy.md) ----------

    AUTO_MERGE_WAIT_LIMIT = 30 * 60   # seconds a PR may stay pending (CI running, mergeability unknown) before a gate

    AUTO_MERGE_FIELDS = ("state,isDraft,mergeable,baseRefName,headRefOid,isCrossRepository,files,additions,deletions,"
                         "statusCheckRollup")

    def _auto_merge_projects(self):
        """Registry projects whose merge policy is low-risk AND that have an allowlist: the only ones ccd merges for."""
        return [k for k in registry.PROJECTS
                if pipeline_mod.policy({"project": k}, k)["merge"] == "low-risk" and merge_policy.ALLOW.get(k)]

    def _log_merge_policy(self):
        """Startup: whether ccd may merge anything, as a security event (the audit trail of the first GitHub write)."""
        self._event("security", "merge.policy", self._merge_policy_text(), data={"status": self._merge_policy_state()})

    def _log_policy(self):
        """Startup: which policy files ccd read (their combined SHA-256) and whether any is broken or drifts."""
        n = len(self.policy.problems())
        self._event("security", "policy.loaded",
                    f"policy {self.policy.fingerprint[:12]}: {len(self.policy.profiles)} project profiles, "
                    f"{len(self.policy.decisions)} decisions" + (f", {n} problem(s)" if n else ""),
                    data={"status": "problems" if n else "ok", "count": n})

    def _merge_policy_state(self):
        return "enabled" if self.auto_merge_on and self._auto_merge_projects() else "disabled"

    def _merge_policy_text(self):
        projects = ", ".join(self._auto_merge_projects()) or "none"
        stopped = " (stop file present)" if self._auto_merge_stopped() else ""
        return (f"auto-merge {'ON' if self.auto_merge_on else 'OFF'} (config auto_merge); "
                f"low-risk projects in the registry: {projects}{stopped}")

    def _auto_merge_stopped(self):
        """The kill switch: the stop file exists. Anything but "does not exist" counts as stopped."""
        try:
            return Path(self.auto_merge_stop).exists()
        except OSError:
            return True

    def _gh_json(self, args):
        code, out, err = self.gh_cli(args)
        if code != 0:
            raise OSError((err.strip().splitlines() or ["gh failed"])[-1][:160])
        return json.loads(out)

    async def _auto_merge(self):
        """Merge the reviewed PRs of low-risk projects that the classifier accepts. Runs after _ticket_automation.

        Needs BOTH switches (config `auto_merge` true, registry merge "low-risk") and no stop file. For each
        READY_TO_MERGE ticket with no gate: a fresh `gh pr view`, merge_policy.classify, then either the merge
        (`gh pr merge N --repo R --merge --match-head-commit <reviewed head>`: GitHub refuses it if the head moved) or
        a merge gate in Needs Jay with the reason. gh runs in a worker thread, so the event loop never waits on it.
        A hold or a failure is final for that head (Pipeline.merge_candidates): never retried, never --admin.
        """
        if self.tasks is None or not self.auto_merge_on or self._am_busy:
            return
        self._am_busy = True
        try:
            todo = [(p, self.pipeline.merge_candidates(p)) for p in self._auto_merge_projects()]
            live = {k for _, keys in todo for k in keys}
            for key in [k for k in self._am_waiting if k not in live]:
                del self._am_waiting[key]    # left READY_TO_MERGE (or was decided): a return starts a new clock
            for key in [k for k in self._shadow_pr if k not in live]:
                del self._shadow_pr[key]
            for project, keys in todo:
                for key in keys:
                    if self._auto_merge_stopped() or self._stopping:
                        return
                    try:
                        await self._auto_merge_one(project, key)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001 — one ticket must not stop the others or the derive
                        log.warning(json.dumps({"msg": "auto-merge skipped a ticket", "key": key, "error": repr(e)[:200]}))
        finally:
            self._am_busy = False

    async def _auto_merge_one(self, project, key):
        if self._am_next.get(key, 0) > time.monotonic():
            return
        repo = registry.github_of(project)
        t = self.tasks.get(key)
        w = self.pipeline.work(key)
        rv = w["review"]
        head = rv["head"]
        # CC-071: a PR pinned by hand is merged by Jay; no gh call, no policy read. CC-216: a developer's handoff --pr
        # pin already passed CC-194 limits a-d, so the low-risk policy judges it; but a ticket the lead or Jay ever
        # pinned (even if a handoff later replaced that pin, CC-217) stays Jay's merge.
        pin = self.pipeline.pin_record(key)
        if pin and (pin[1] != "agent:implementer" or pin[2]):
            self._auto_merge_hold(t, head, "its PR was linked by hand; Jay merges it")
            return
        open_prs = [p["ref"] for p in self._open_prs(t)]
        pr_ref = rv["pr"] if rv.get("pr") and rv["pr"].rpartition("#")[0] == repo else (open_prs[0] if len(open_prs) == 1 else None)
        number = (pr_ref or "").rpartition("#")[2]
        if not number.isdigit():
            self._auto_merge_hold(t, head, "no single open PR to merge was found for this ticket")
            return
        try:
            pr = await asyncio.to_thread(self._gh_json, ["gh", "pr", "view", number, "--repo", repo,
                                                         "--json", self.AUTO_MERGE_FIELDS])
        except (OSError, ValueError) as e:   # gh or GitHub is down: look again in a few minutes, change nothing
            self._am_next[key] = time.monotonic() + 300
            self._event("tasks", "task.pipeline", f"{key} auto-merge could not read PR #{number}: {e}"[:300], severity="warn",
                        project=project, ref=key, data={"kind": "pipeline.auto_merge_unreadable"})
            return
        if not isinstance(pr, dict) or pr.get("state") == "MERGED":
            return    # merged already (by Jay, or by us a moment ago): the GitHub poll moves the ticket
        if pr.get("headRefOid") != head:   # a newer head: the GitHub poll sends the ticket back to review; nothing to hold
            self._am_next[key] = time.monotonic() + 60
            return
        self._shadow_pr[key] = pr    # shadow mode only: the engine reads the changed files of the reviewed head from it
        d = merge_policy.classify(project, t, w, pr, pr_ref, open_prs, pipeline_mod.policy(t, project)["merge"])
        if d.wait:
            stamp = self._review_stamp(w)
            since = self._am_waiting.setdefault(key, (stamp, time.monotonic()))
            if since[0] != stamp:
                since = self._am_waiting[key] = (stamp, time.monotonic())
            if time.monotonic() - since[1] > self.AUTO_MERGE_WAIT_LIMIT:
                self._am_waiting.pop(key, None)
                self._auto_merge_hold(t, head, f"{'; '.join(d.reasons[:2])} for over "
                                               f"{self.AUTO_MERGE_WAIT_LIMIT // 60} minutes")
                return
            self._am_next[key] = time.monotonic() + 60
            return
        self._am_waiting.pop(key, None)
        if not d.ok:
            self._auto_merge_hold(t, head, "; ".join(d.reasons[:3]))
            return
        # Everything above awaited: re-read the ticket, re-check it, then the kill switch, then merge, with no await
        # between. A label or flag added while `gh pr view` ran (a `ui` label, needs:jay) holds the merge here.
        t2 = self.tasks.get(key)
        w2 = self.pipeline.work(key)
        if t2["status"] != "READY_TO_MERGE" or w2["gate"] or w2["review"]["head"] != head \
                or w2["review"]["verdict"] != "APPROVE":
            return
        # CC-071: a pin, a re-linked PR or another review PR during the awaited gh call means the merge was decided
        # for something else (the heads are identical, so the head check above cannot see it).
        if w2["review"].get("pr") != rv.get("pr") or self.pipeline.pin_record(key) != pin \
                or [p["ref"] for p in self._ticket_prs(t2)] != [pr_ref]:
            return
        late = merge_policy.ticket_reasons(t2, w2)
        if late:
            self._auto_merge_hold(t2, head, "; ".join(late[:3]))
            return
        if self._auto_merge_stopped():
            return
        self._broker("pr.merge", project, f"{pr_ref} @ {head[:12]} ({key})",
                     {"engine": self._broker_engine_merge(project, t2, w2, pr)})
        code, out, err = await asyncio.to_thread(self.gh_cli, ["gh", "pr", "merge", number, "--repo", repo, "--merge",
                                                              "--match-head-commit", head])
        if code != 0:
            why = (err.strip().splitlines() or ["gh pr merge failed"])[-1][:200]
            self._auto_merge_hold(t, head, f"gh could not merge it: {why}", failed=True)
            return
        self._event("security", "merge.auto", f"ccd merged {pr_ref} for {key} at {head[:7]} ({'no CI checks' if d.ci == 'none' else 'CI green'})",
                    project=project, ref=key, data={"number": int(number), "ci": d.ci})
        self._pipeline_result(*self.pipeline.auto_merged(key, head, pr_ref, d.ci))

    @staticmethod
    def _review_stamp(w):
        """What the pending clock is for: the reviewed head, its PR and when the reviewer was recorded. A new
        review (even at the same head) or a new head starts a new clock."""
        rv = w["review"]
        return (rv.get("head"), rv.get("pr"), ((w.get("roles") or {}).get("reviewer") or {}).get("at"))

    def _auto_merge_hold(self, ticket, head, reason, failed=False):
        """Open the merge gate with the reason (once per head) and tell the owner queue."""
        ticket, changes, events = self.pipeline.hold_merge(ticket["key"], head, reason, failed)
        if events:
            self._event("security", "merge.auto", f"ccd {'could not merge' if failed else 'held'} {ticket['key']}: {reason}"[:300],
                        project=ticket["project"], ref=ticket["key"], data={"reason": reason[:200]})
        self._pipeline_result(ticket, changes, events)

    # ---------- read API ----------

    def state(self):
        snap = dict(self.snap or {})
        # `seq` is the log position this state reflects, not the newest event:
        # replaying WS events from it is what keeps a client exact.
        snap.setdefault("seq", 0)
        snap.update(latestSeq=self.seq, version=__version__, health=self.health(short=True))
        snap.setdefault("alerts", self.alerts)
        if self.tasks is not None:
            # Ticket flags (needs:jay, needs:legal, …) join the one Needs-Jay queue.
            # Read live from tasks.db, so a flag shows the moment it is set.
            gates = self.pipeline.needs()
            gated = {g["ref"] for g in gates}
            # A pipeline gate is the one item for its ticket; a flag on the same ticket would repeat it.
            ticket_needs = gates + [n for n in self.tasks.needs() if n["ref"] not in gated]
            # CC-077: rebuilt from saved records on every call, so a due reset survives a restart and is DMed once.
            ticket_needs += self.leadreset.needs()
            snap["needs"] = list(snap.get("needs") or []) + ticket_needs
            totals = dict(snap.get("totals") or {})
            totals["needs"] = totals.get("needs", 0) + len(ticket_needs)
            totals["tickets"] = self.tasks.counts()
            snap["totals"] = totals
            srcs = dict(snap.get("sources") or {})
            srcs["tasks"] = {"ok": True, "asOf": self.tasks.last_change, "error": None}
            snap["sources"] = srcs
        if self.chat is not None:
            snap["chat"] = {"unread": self.chat_unread_total()}
        return snap

    def health(self, short=False):
        gh_ok = all(v["error"] is None for v in self.gh.values()) if self.gh else False
        h = {
            "ok": bool(self.herdr_state["ok"] and self.snap is not None),
            "herdr": {k: self.herdr_state[k] for k in ("ok", "connected", "error", "protocol", "lastSnapshotAt",
                                                       "lastEventAt", "reconnects", "resyncs", "eventsReceived",
                                                       "warning")},
            "gh": {"ok": gh_ok, "projects": {k: {"asOf": v["asOf"], "error": v["error"]} for k, v in self.gh.items()}},
            "git": {"asOf": self.git["asOf"], "error": self.git["error"]},
            "host": {"asOf": self.host["asOf"], "error": self.host["error"]},
            "tasks": {"enabled": self.tasks is not None,
                      "schemaVersion": tasks_mod.SCHEMA_VERSION if self.tasks is not None else None},
            "gates": self.pipeline.gate_counts() if self.pipeline is not None else {"open": 0, "last": 0},
            "seq": self.seq,
            "uptimeS": round(_now() - self.started, 1),
            "version": __version__,
        }
        if not short:
            h["pid"] = os.getpid()
            h["subscribers"] = len(self.subscribers)
            h["calls"] = dict(sources.CALLS)
            h["dbBytes"] = self.store.size_bytes()
            h["lastPollAges"] = {
                "herdrSnapshot": round(_now() - self.herdr_state["lastSnapshotAt"], 1) if self.herdr_state["lastSnapshotAt"] else None,
                "github": {k: round(_now() - v["asOf"], 1) if v["asOf"] else None for k, v in self.gh.items()},
                "git": round(_now() - self.git["asOf"], 1) if self.git["asOf"] else None,
                "host": round(_now() - self.host["asOf"], 1) if self.host["asOf"] else None,
            }
        return h

    def find_agent(self, ident):
        for p in sources.agent_panes(self.panes):
            if ident in (p["pane_id"], p.get("agent_name")):
                return p
        return None

    async def tail(self, ident, lines):
        from .security import redact
        agent = self.find_agent(ident)
        if not agent:
            raise ActionError(404, "no such live agent")
        if not self.herdr_state["ok"]:
            raise ActionError(503, "herdr unreachable")
        lines = max(1, min(int(lines), 200))
        got = await self.herdr.read_tail(agent["pane_id"], lines)
        text, n = redact(got["text"])
        # ccd's own credentials have no recognisable shape; redact their exact values.
        for secret in getattr(self, "secret_values", ()) or ():
            if secret and secret in text:
                n += text.count(secret)
                text = text.replace(secret, "[redacted]")
        return {"agentId": agent["pane_id"], "name": agent.get("agent_name") or None, "lines": lines,
                "text": text, "redactions": n, "truncated": got["truncated"]}

    # ---------- actions (the whole list; nothing else exists) ----------

    def _throttle(self, key, seconds=1.0):
        now = _now()
        if now - self._last_action.get(key, 0) < seconds:
            raise ActionError(429, "too many requests for this target; wait a second")
        self._last_action[key] = now

    async def adopt_coordinator(self, project, session_id):
        """Bind an EXISTING Claude at the project root as its coordinator (Workspace → Adopt).

        Nothing is started, resumed, renamed or typed into; only the binding file changes."""
        proj = self._project(project)
        if not proj:
            raise ActionError(404, "unknown project")
        if not self.herdr_state["ok"]:
            raise ActionError(503, "herdr unreachable")
        self._throttle(f"adopt:{project}", 2.0)
        await self.resync("action")
        try:
            r = coordid.adopt(project, coordinators.root_of(proj), sources.agent_panes(self.panes), session_id)
        except ValueError as e:
            raise ActionError(409, str(e))
        self._event("action", "action.adopt", f"{coordinators.canonical(proj)} coordinator adopted",
                    project=project, agent_id=r["paneId"])
        await self.resync("action")
        return {"ok": True, "coordinator": coordinators.public_resolution(r)}

    PANE_SKIPPED = object()

    def pane_lock(self, pid):
        return self._pane_locks.setdefault(pid, asyncio.Lock())

    def _reset_gate(self, pid):
        """CC-070: Jay's presses get 409 at once while a lead reset holds the pane, before any action.* event or
        broker row, so nothing is audited as sent that was not."""
        if pid in self._resetting:
            raise ActionError(409, "lead reset in progress")

    async def _pane_send(self, pid, op, *, jay):
        """CC-070: every ccd write into a pane goes through here, so a lead reset's /clear is never interleaved with
        another keystroke. Jay's press gets 409; an automatic sender gets PANE_SKIPPED and does not count the tick."""
        def held():
            if pid not in self._resetting:
                return None
            if jay:
                raise ActionError(409, "lead reset in progress")
            return self.PANE_SKIPPED
        if (r := held()) is not None:
            return r
        async with self.pane_lock(pid):
            if (r := held()) is not None:       # a reset may have taken the pane while this waited for the lock
                return r
            return await op()

    async def _fresh_agent(self, ident):
        if not self.herdr_state["ok"]:
            raise ActionError(503, "herdr unreachable")
        await self.resync("action")  # act on herdr's state now, not on a cached one
        agent = self.find_agent(ident)
        if not agent:
            raise ActionError(404, "no such live agent")
        return agent

    async def act_answer(self, ident, text):
        if not isinstance(text, str) or not ANSWER_RE.match(text):
            raise ActionError(400, "answer must be 1–2000 printable characters on one line")
        self._throttle(f"answer:{ident}")
        agent = await self._fresh_agent(ident)
        if agent["status"] != "blocked":
            raise ActionError(409, f"agent is {agent['status']}, not blocked; nothing to answer")
        pid = agent["pane_id"]
        self._reset_gate(pid)
        # Audit first. The answer's text is not stored, only its length.
        self._event("action", "action.answer", f"answer sent to {agent.get('agent_name') or pid}",
                    project=agent.get("project"), agent_id=pid, data={"count": len(text)})
        self._broker("pane.input", agent.get("project"), f"answer -> pane {pid}")
        try:
            await self._pane_send(pid, lambda: self.herdr.send_answer(pid, text), jay=True)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            self._event("action", "action.failed", f"answer to {pid} failed", severity="warn", agent_id=pid,
                        data={"kind": "answer", "error": str(e)[:160]})
            raise ActionError(502, f"herdr refused: {e}")
        return {"ok": True, "agentId": pid}

    PROMPT_RE = re.compile(r"^[^\x00-\x08\x0b-\x1f\x7f]{1,8000}$")
    KEYS = {"esc": "esc", "enter": "Enter"}

    async def act_prompt(self, ident, text):
        """Send Jay's message to an idle Claude pane (herdr agent.prompt). Developer-only at the API.
        herdr refuses a blocked agent (answer it instead) and a working one would interleave, so
        both are refused here. The text is not stored, only its length."""
        if not isinstance(text, str) or not self.PROMPT_RE.match(text) or not text.strip():
            raise ActionError(400, "message must be 1–8000 printable characters")
        self._throttle(f"prompt:{ident}")
        agent = await self._fresh_agent(ident)
        if agent["status"] == "blocked":
            raise ActionError(409, "the agent is waiting on a question; answer it instead")
        if agent["status"] == "working":
            raise ActionError(409, "the agent is working; wait until it is idle, or interrupt it first")
        pid = agent["pane_id"]
        self._reset_gate(pid)
        self._event("action", "action.prompt", f"message sent to {agent.get('agent_name') or pid}",
                    project=agent.get("project"), agent_id=pid, data={"count": len(text)})
        self._broker("pane.input", agent.get("project"), f"prompt -> pane {pid}")
        try:
            await self._pane_send(pid, lambda: self.herdr.prompt(pid, text), jay=True)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            raise ActionError(502, f"herdr refused: {e}")
        return {"ok": True, "agentId": pid}

    async def act_task_room_ask(self, project, ticket):
        """Ask the current lead to start a task session using the fixed CC-107 message."""
        proj = self._project(project)
        if proj is None:
            raise ActionError(404, "Unknown project.")
        if not isinstance(ticket, str) or not TICKET_KEY_RE.fullmatch(ticket):
            raise ActionError(400, "A valid ticket key is required.")
        tasks = self._need_tasks()
        if not tasks.exists(ticket):
            raise ActionError(404, "Unknown ticket.")
        if tasks.get(ticket)["project"] != project:
            raise ActionError(409, "That ticket belongs to another project.")
        self._not_paused(project, "task room requests")
        self._throttle(f"task-room-ask:{project}")
        if not self.herdr_state["ok"]:
            raise ActionError(503, "herdr unreachable")

        await self.resync("action")
        r = coordinators.resolution(proj, self.panes)
        if r["state"] == "multiple":
            raise ActionError(409, "Several possible project leads are running. Select the lead in Workspace and try again.")
        if r["state"] != "ready":
            raise ActionError(409, "No project lead is identified. Check the project lead in Workspace and try again.")
        pid = r["paneId"]
        moved = "The project lead moved or left its pane. Try again."
        try:
            agent = await self._fresh_agent(pid)
        except ActionError as e:
            if e.status != 404:
                raise
            raise ActionError(409, moved) from None
        # CC-109: _fresh_agent takes a second snapshot. A different Claude can now occupy the same pane.
        current = coordinators.resolution(proj, self.panes)
        if (current["state"], current["paneId"], current["sessionId"]) != ("ready", pid, r["sessionId"]):
            raise ActionError(409, moved)
        if agent["status"] == "blocked":
            raise ActionError(409, "The project lead is waiting on a question. Answer it before trying again.")
        if agent["status"] not in ("idle", "done"):
            raise ActionError(409, "The project lead is not idle. Wait until it is idle and try again.")

        self._reset_gate(pid)
        lead, key = coordinators.canonical(proj), ticket.lower()
        text = (f"Start the Claude task session for {ticket}. "
                f"Start Claude in a new herdr pane, then name that new agent {key} (herdr agent rename <new pane> {key}); "
                f"Command Center's Task Room attaches to that name. The project lead (canonical name {lead}) never "
                f"renames its own agent or pane: Command Center finds it by its recorded session, then by that name. "
                f"Then continue {ticket} in that new session from its recorded work state "
                f"(python -m ccd.pipeline_cli work {ticket}).")
        self._event("action", "action.task_room_ask", f"task session requested from {lead}", project=project,
                    ref=ticket, agent_id=pid, data={"count": len(text)})
        self._broker("pane.input", project, f"task room {ticket} -> coordinator pane {pid}")
        try:
            await self._pane_send(pid, lambda: self.herdr.prompt(pid, text), jay=True)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            # CC-130: a failed delivery is logged as action.failed, as _to_coordinator does (the audit trail must show it).
            self._event("action", "action.failed", f"task room ask to {lead} failed", severity="warn",
                        project=project, ref=ticket, agent_id=pid,
                        # CC-130 review: HerdrError can carry the remote's own text; the audit event stores only the
                        # exception class, never its message (EventStore.append keeps the error key unsanitized).
                        data={"kind": "task_room_ask", "error": type(e).__name__})
            raise ActionError(502, "herdr could not deliver the task room message.") from None
        return {"ok": True}

    async def act_key(self, ident, key):
        """One whitelisted key into a Claude pane: esc (interrupt) or enter."""
        k = self.KEYS.get(str(key or "").lower())
        if not k:
            raise ActionError(400, "key must be esc or enter")
        self._throttle(f"key:{ident}", 0.3)
        agent = await self._fresh_agent(ident)
        pid = agent["pane_id"]
        self._reset_gate(pid)       # CC-070: Esc too: it would cancel the /clear the reset is about to confirm
        self._event("action", "action.key", f"{k} sent to {agent.get('agent_name') or pid}",
                    project=agent.get("project"), agent_id=pid, data={"key": k})
        self._broker("pane.input", agent.get("project"), f"key {k} -> pane {pid}")
        try:
            await self._pane_send(pid, lambda: self.herdr.call("pane.send_keys", {"pane_id": pid, "keys": [k]}),
                                  jay=True)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            raise ActionError(502, f"herdr refused: {e}")
        return {"ok": True, "agentId": pid}

    async def act_focus_layout(self, workspace_id=None, tab_id=None):
        """Bring a herdr workspace or tab forward in Jay's attached herdr client. Changes no layout."""
        target = tab_id or workspace_id
        if not isinstance(target, str) or not re.match(r"^[A-Za-z0-9]{1,8}(:t[A-Za-z0-9]{1,8})?$", target):
            raise ActionError(400, "workspaceId or tabId required")
        self._throttle(f"focus:{target}", 0.3)
        if not self.herdr_state["ok"]:
            raise ActionError(503, "herdr unreachable")
        await self.resync("action")
        known = {w["id"] for w in self.layout.get("workspaces") or []} | {t["id"] for t in self.layout.get("tabs") or []}
        if target not in known:
            raise ActionError(404, "no such workspace or tab")
        self._event("action", "action.focus", f"focus {'tab' if tab_id else 'workspace'} {target}", ref=target)
        try:
            if tab_id:
                await self.herdr.focus_tab(tab_id)
            else:
                await self.herdr.focus_workspace(workspace_id)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            raise ActionError(502, f"herdr refused: {e}")
        return {"ok": True, "target": target}

    async def act_focus(self, ident):
        self._throttle(f"focus:{ident}", 0.3)
        agent = await self._fresh_agent(ident)
        pid = agent["pane_id"]
        self._event("action", "action.focus", f"focus {agent.get('agent_name') or pid}",
                    project=agent.get("project"), agent_id=pid)
        try:
            await self.herdr.focus(pid)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            raise ActionError(502, f"herdr refused: {e}")
        return {"ok": True, "agentId": pid}

    async def act_ack(self, alert_id):
        if not isinstance(alert_id, str) or not alert_id or len(alert_id) > 200:
            raise ActionError(400, "alertId required")
        if not self.store.ack(alert_id):
            raise ActionError(404, "no such active alert")
        self._event("action", "action.ack", f"alert acknowledged: {alert_id}", ref=alert_id)
        self.alerts = self.store.alerts()
        if self.snap is not None:
            self.snap["alerts"] = self.alerts
        return {"ok": True, "alertId": alert_id}

    def _plan_for(self, task):
        plans = Path(self.cfg.get("plans_dir") or (STATE_DIR.parent / "plans"))
        if task.startswith("#"):
            return None
        for f in sorted(plans.glob(f"{task}*")) if plans.exists() else []:
            if f.is_file():
                return str(f.resolve())
        return None

    def task_check_text(self, project):
        """The task-check message for `project`, with its open tickets (and how many there are)."""
        ts = self._need_tasks()
        open_ = sorted((t for t in ts.list(project=project) if t["status"] not in tasks_mod.CLOSED),
                       key=lambda t: t["number"])
        lines, used = [], 0
        for t in open_:
            title = CONTROL_RE.sub(" ", str(t["title"])).strip()[:100]
            line = f"- {t['key']} [{t['status']}] {title}"
            if used + len(line) > TASK_CHECK_LIST_MAX:
                lines.append(f"- … {len(open_) - len(lines)} more: python -m ccd.pipeline_cli tasks {project}")
                break
            lines.append(line)
            used += len(line) + 1
        return TASK_CHECK_TEMPLATE.format(project=project, n=len(open_), tasks="\n".join(lines) or "- (none)"), len(open_)

    def _projects(self):
        """Every project Jay works in: the polled ones plus ticket-only ones (config task_projects, e.g. commandcenter)."""
        return config_mod.task_projects(self.cfg)

    def _project(self, key):
        return next((p for p in self._projects() if p["key"] == key), None)

    @staticmethod
    def _not_paused(project, what="work"):
        why = registry.paused(project)
        if why:
            raise ActionError(409, f"{project} is paused ({why}); no {what} until Jay resumes it")

    async def _to_coordinator(self, project, what, text, data):
        """One fixed message from Jay to the project's idle coordinator Claude (task check, night shift)."""
        proj = self._project(project)
        if proj is None:
            raise ActionError(404, "unknown project")
        self._throttle(f"{what}:{project}", 5.0)
        if not self.herdr_state["ok"]:
            raise ActionError(503, "herdr unreachable")
        await self.resync("action")
        name = coordinators.canonical(proj)
        r = coordinators.resolution(proj, self.panes)
        if r["state"] != "ready":
            raise ActionError(409, f"{project}'s coordinator Claude is not identified ({r['state']}); open its Project "
                                   f"Console and adopt it, or use Copy prompt")
        agent = await self._fresh_agent(r["paneId"])
        if agent["status"] not in ("idle", "done"):
            raise ActionError(409, f"{name} is {agent['status']}; the {what.replace('-', ' ')} goes only to an idle coordinator")
        self._reset_gate(agent["pane_id"])
        self._event("action", f"action.{what.replace('-', '_')}", f"{what.replace('-', ' ')} → {name}", project=project,
                    agent_id=agent["pane_id"], data={"kind": what.replace("-", "_"), **data})
        self._broker("pane.input", project, f"{what} -> coordinator pane {agent['pane_id']}")
        try:
            await self._pane_send(agent["pane_id"], lambda: self.herdr.prompt(agent["pane_id"], text), jay=True)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            self._event("action", "action.failed", f"{what.replace('-', ' ')} to {name} failed", severity="warn",
                        project=project, data={"kind": what.replace("-", "_"), "error": str(e)[:160]})
            raise ActionError(502, f"herdr refused: {e}")
        return name

    async def act_night_shift(self, project, actor="jay", developer=False, copy=False, over_budget_ok=False):
        """Night shift: the project's idle coordinator works its open tasks under the pipeline until morning —
        plan, implement, review, verify; never merge or deploy (skills/night-shift/SKILL.md). Jay with
        Developer Unlock. With copy, nothing is sent: the message comes back to paste by hand."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: the night shift sends a message to Claude")
        self._need_tasks()
        if self._project(project) is None:
            raise ActionError(404, "unknown project")
        self._not_paused(project, "night shift")
        text = night_shift_text(project)
        if copy:
            return {"ok": True, "project": project, "coordinator": None, "text": text}
        approval = self.budget_press("night shift", project, over_budget_ok)
        if approval:
            return approval
        name = await self._to_coordinator(project, "night-shift", text, {})
        if self.night is not None:
            self.night.start(project)
        return {"ok": True, "project": project, "coordinator": name}

    async def act_ui_test(self, project, actor="jay", developer=False, copy=False, over_budget_ok=False):
        """A UI test run, when Jay asks: the project's idle coordinator tests the UI features merged since its last
        run with Playwright, keeps the tests, and reports findings for Jay to decide (skills/ui-test/SKILL.md)."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: a UI test run sends a message to Claude")
        self._need_tasks()
        if self._project(project) is None:
            raise ActionError(404, "unknown project")
        self._not_paused(project, "UI test run")
        text = ui_test_text(project)
        if copy:
            return {"ok": True, "project": project, "coordinator": None, "text": text}
        approval = self.budget_press("UI test", project, over_budget_ok)
        if approval:
            return approval
        name = await self._to_coordinator(project, "ui-test", text, {})
        return {"ok": True, "project": project, "coordinator": name}

    def qc_state(self, repo=None, only=None):
        """The HQ QC cards (CC-122). A card is a Command Center ticket that has a line in docs/jay/UI_TESTS.md (what Jay
        must check) and whose PR merge commit is in the release web/current serves (cto's rule; release time: the
        earliest kept release that has it). Each card carries the plan's summary, the recorded user check, its
        screenshots and links, and Jay's latest pass or fail (sent or not). Read only; runs on a thread (api.py), never
        on the event loop. only: one ticket key, for the one card a fail needs."""
        if self.tasks is None:
            raise ActionError(503, "the task system is off")
        from . import qc as qc_mod
        # Runs on a worker thread: its own read-only connection, closed after the read (as task_import_preview does).
        reader = self.tasks.reader()
        def read(db, repo):
            share = Path(os.environ.get("CCD_SHARE_DIR", Path.home() / ".local" / "share" / "command-center"))
            stamp, live_sha = qc_mod.live_release(share / "web" / "current")
            repo = Path(repo) if repo else Path(__file__).resolve().parents[2]
            ui_lines = qc_mod.ui_test_lines(self._qc_ui_text())
            wanted = {line["ticket"] for line in ui_lines}
            if only:
                wanted &= {str(only).upper()}
            has_flow = self.pipeline is not None and self.pipeline._has_flow()
            # Whether a recorded check counts is flow.user_check_owed's answer (CC-116), on the ticket's own flow; the card
            # shows that answer and who checked on which head, and never reads the check's result itself.
            checks = {}
            if has_flow:
                for tid, key in db.execute("SELECT t.id, t.key FROM ticket_flow f JOIN tickets t ON t.id=f.ticket_id "
                                           "WHERE f.user_check IS NOT NULL").fetchall():
                    f = self.pipeline._flow(tid)
                    uc = f.get("userCheck") or {}
                    if uc:
                        # CC-104: the label's UI requirement counts here too, so QC agrees with the guards.
                        tickets = getattr(self.pipeline, "ts", None)
                        owed = flow_mod.user_check_owed(f, head=uc.get("head"),
                                                        ui=bool(tickets and pipeline_mod.policy(tickets.get(key)).get("ui")))
                        checks[key] = {"by": uc.get("by"), "head": uc.get("head"), "owed": owed}
            shots = {}
            for key, ref in db.execute(
                    "SELECT t.key, e.ref FROM ticket_evidence e JOIN tickets t ON t.id=e.ticket_id "
                    "WHERE e.kind IN ('screenshot','image','link') ORDER BY e.id"):
                shots.setdefault(key, []).append(ref)
            merges = []
            for tid, key, title, plan, merge in db.execute(
                    "SELECT t.id, t.key, t.title, w.plan, w.merge FROM tickets t JOIN ticket_work w ON w.ticket_id=t.id "
                    "WHERE w.merge IS NOT NULL AND t.project='commandcenter' ORDER BY t.id DESC LIMIT 2000").fetchall():
                if key not in wanted:
                    continue
                # The expected result: the ticket's acceptance criteria, as written (the first 400 characters).
                criteria = [str(c.get("text") or "").strip() for c in (self.pipeline._flow(tid).get("criteria") or [])
                            if isinstance(c, dict)] if has_flow else []
                expected = "; ".join(x for x in criteria if x)[:400]
                m = json.loads(merge or "{}")
                if not m.get("sha"):
                    continue
                uc = checks.get(key)
                user_check = (f"user check {'counts' if uc['owed'] is None else 'does not count yet (' + uc['owed'] + ')'}"
                              f" by {uc['by']} on {str(uc['head'] or '')[:7]}" if uc else "")
                merges.append({"key": key, "title": title, "sha": m["sha"],
                               "changed": (json.loads(plan or "{}") or {}).get("summary") or "",
                               "expected": expected, "userCheck": user_check, "screenshots": shots.get(key, [])[-10:]})
            shipped = []
            if live_sha:
                releases = qc_mod.release_names(share / "web" / "releases")
                shipped = qc_mod.shipped_records(repo, merges, releases, live_sha)
                for s_ in shipped:
                    s_["version"] = live_sha
            verdicts = {}
            for key, kind, data in db.execute(
                    "SELECT t.key, e.kind, e.data FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                    "WHERE e.kind IN ('qc.pass','qc.fail','qc.sent') ORDER BY e.id"):
                v = verdicts.setdefault(key, {"result": None, "note": "", "sent": False})
                if kind == "qc.sent":
                    v["sent"] = v["result"] == "fail" and json.loads(data or "{}").get("delivery") in qc_mod.DELIVERED
                    continue
                v.update(result="pass" if kind == "qc.pass" else "fail", note=json.loads(data or "{}").get("note", ""),
                         sent=False)
            cards = qc_mod.build_cards(shipped, [l for l in ui_lines if l["ticket"] in wanted], verdicts)
            return {"live": {"stamp": stamp, "sha": live_sha}, "cards": cards}
        try:
            return read(reader.db, repo)
        finally:
            if reader is not self.tasks:
                reader.close()

    def qc_sent(self, key, delivery, actor="jay"):
        """Records where a fail went (qc.sent): only a delivery the lead received counts, so a fail that did not reach
        the lead can be sent again (act_qc allows it)."""
        tid = self.tasks._id_of(str(key).upper())
        at = tasks_mod._now()
        db = self.tasks.db
        db.execute("BEGIN IMMEDIATE")
        try:
            self.tasks._audit(tid, actor, "qc.sent", data={"delivery": delivery}, at=at)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def act_qc(self, key, result, note, actor="jay", developer=False):
        """Jay's pass or fail on one QC card (CC-122). Recorded as a ticket event, so it survives a restart. Only a card
        can be decided (a Command Center ticket with a UI_TESTS line and a merged PR). A fail needs a note; a fail is
        refused again only while the last one is known to have reached the lead (qc.sent), so a fail that did not get
        through can be sent again."""
        from . import qc as qc_mod
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: deciding a QC card")
        if self.tasks is None:
            raise ActionError(503, "the task system is off")
        if result not in ("pass", "fail"):
            raise ActionError(400, "result must be pass or fail")
        # A note is text or nothing: a list or an object would be stored as its Python repr in the lead's message.
        if note is not None and not isinstance(note, str):
            raise ActionError(400, "the note must be text")
        try:
            text = qc_mod.check_note(note)
        except ValueError as e:
            raise ActionError(400, str(e))
        if result == "fail" and not text:
            raise ActionError(400, "a fail needs a note")
        key = str(key or "").upper()
        db = self.tasks.db
        row = db.execute("SELECT t.id, t.project, w.merge FROM tickets t LEFT JOIN ticket_work w ON w.ticket_id=t.id "
                         "WHERE t.key=?", (key,)).fetchone()
        if row is None:
            raise ActionError(404, "no such ticket")
        tid, project, merge = row
        if project != "commandcenter" or not json.loads(merge or "{}").get("sha") \
                or key not in {l["ticket"] for l in qc_mod.ui_test_lines(self._qc_ui_text())}:
            raise ActionError(409, "not a QC card: only a Command Center ticket with a UI_TESTS line and a merged PR")
        # A card exists only once its merge is in the live release (qc_state's rule). Merged but not live is not decided.
        # Merged is not enough: the change must be in the live release (qc_state's rule), or the card is not decided yet.
        share = Path(os.environ.get("CCD_SHARE_DIR", Path.home() / ".local" / "share" / "command-center"))
        _stamp, live_sha = qc_mod.live_release(share / "web" / "current")
        shipped = []
        if live_sha:
            shipped = qc_mod.shipped_records(Path(__file__).resolve().parents[2],
                                             [{"key": key, "sha": json.loads(merge)["sha"]}],
                                             qc_mod.release_names(share / "web" / "releases"), live_sha)
        if not any(r.get("key") == key for r in shipped):
            raise ActionError(409, "not live yet: this change is merged but is not in the live release")
        last = db.execute("SELECT id, kind FROM ticket_events WHERE ticket_id=? AND kind IN ('qc.pass','qc.fail') "
                          "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        if result == "fail" and last and last[1] == "qc.fail":
            reached = [json.loads(d or "{}").get("delivery") for (d,) in db.execute(
                "SELECT data FROM ticket_events WHERE ticket_id=? AND kind='qc.sent' AND id > ?", (tid, last[0]))]
            if any(d in qc_mod.DELIVERED for d in reached):
                raise ActionError(409, "this card already failed and the lead has the note")
        at = tasks_mod._now()
        db.execute("BEGIN IMMEDIATE")
        try:
            self.tasks._audit(tid, actor, f"qc.{result}", data={"note": text}, at=at)
            self.tasks._touch(tid, at)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return {"ok": True, "key": key, "result": result, "project": project}

    def _qc_ui_text(self):
        try:
            return (Path(__file__).resolve().parents[2] / "docs" / "jay" / "UI_TESTS.md").read_text(encoding="utf-8")
        except OSError:
            return ""

    def ui_tests_state(self):
        """Every project's latest UI test run (report, findings with Jay's decisions), its fix mode, recent runs."""
        out = {}
        for p in self._projects():
            key = p["key"]
            out[key] = {"paused": registry.paused(key), "fixMode": registry.ui_fix(key),
                        "runs": self.uitests.runs(key)[:10] if self.uitests else [],
                        "latest": self.uitests.latest(key) if self.uitests else None}
        return {"projects": out}

    UI_PRIORITY = {"showstopper": "URGENT", "major": "HIGH", "minor": "LOW"}

    def act_ui_decide(self, project, run, finding, decision, actor="jay", developer=False):
        """Jay's decision on one UI test finding. fix: a BUG ticket labelled ui-finding enters the pipeline (the night
        shift or the coordinator plans and fixes it, under the repo's merge rules); skip: recorded."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: deciding a UI finding")
        if self.uitests is None:
            raise ActionError(503, "UI test runs are not configured")
        if self._project(project) is None:
            raise ActionError(404, "unknown project")
        if decision not in uitests_mod.DECISIONS:
            raise ActionError(400, "decision must be fix or skip")
        r = self.uitests.run(project, str(run or ""))
        f = next((x for x in (r or {}).get("findings") or [] if x["id"] == finding), None)
        if f is None:
            raise ActionError(404, f"no finding {finding} in {project}'s run {run}")
        if f["decision"]:
            raise ActionError(409, f"{finding} is already decided: {f['decision']['decision']}")
        ticket = None
        if decision == "fix":
            if registry.paused(project):
                raise ActionError(409, f"{project} is paused; resume it before fixing")
            lines = [f"From the UI test run {run} ({f['id']}, {f['severity']}).", ""]
            if f["feature"]:
                lines.append(f"Feature: {f['feature']}")
            if f["steps"]:
                lines += ["", "Steps:"] + [f"{i}. {x}" for i, x in enumerate(f["steps"], 1)]
            lines += ["", f"Expected: {f['expected'] or '—'}", f"Actual: {f['actual'] or '—'}"]
            if f["evidence"]:
                lines.append(f"Evidence: {f['evidence']}")
            lines += ["", "Jay chose: fix it. When fixed, the test marked expected-to-fail for this finding must pass."]
            t = self.task_create({"project": project, "title": f"UI: {f['title']}"[:200], "description": "\n".join(lines),
                                  "type": "BUG", "priority": self.UI_PRIORITY[f["severity"]], "labels": ["ui-finding"]},
                                 actor)
            ticket = t["key"]
        d = self.uitests.decide(project, run, finding, decision, ticket)
        self._event("tasks", "task.ui_finding", f"{project} {finding}: {decision}" + (f" → {ticket}" if ticket else ""),
                    project=project, ref=ticket, data={"kind": "ui_finding", "run": run, "decision": decision})
        return {"ok": True, "finding": finding, **d}

    def _protected_paths(self, project):
        """CC-193: the globs the project's policy profile says need Jay (target.self_protection.require_jay_for_paths):
        a list, [] when the profile lists none, None when the profile is missing or the value is not a list of strings
        (the gate then holds the PR). Read-only: the profile is the shadow engine's table, and this only adds a hold."""
        try:
            prof = self.policy.profile(project)
        except Exception:      # noqa: BLE001 — an unreadable profile is "unknown", never "nothing protected"
            return None
        if prof is None:
            return None
        if not isinstance(prof, dict):
            return None
        target = prof.get("target")
        if target is None:
            return []
        if not isinstance(target, dict):
            return None
        sp = target.get("self_protection")
        if sp is None:
            return []
        if not isinstance(sp, dict):
            return None
        paths = sp.get("require_jay_for_paths")
        if paths is None:
            return []
        if isinstance(paths, list) and all(isinstance(p, str) and p for p in paths):
            return list(paths)
        return None

    def _merge_hold(self, t, w):
        """Why a Ready to Merge ticket's user check does not count, with the way out, or None (CC-116: the one rule,
        flow.user_check_owed, behind merge_batch, act_merge and Slack's merge)."""
        f = {"userCheck": w.get("userCheck"), "criteria": w.get("criteria"), "requirements": w.get("requirements")}
        code = flow_mod.user_check_owed(f, tuple(w["flow"]["route"]), head=w["review"].get("head"),
                                        ui=bool(pipeline_mod.policy(t).get("ui")))
        if not code:
            # CC-193: the user check counts; a protected-path PR also needs the security sign-off at this head.
            # CC-210: asked at the approved head itself, never at work()'s securityGate, which now follows the newest
            # head: a pass at a newer head must not release a row that is unsigned at the head Jay approved.
            return self.pipeline.security_owed(t["id"], t, w["review"].get("head"))
        if not w.get("criteria"):
            way = "the lead has no criteria to pass: it replans the ticket (pipeline_cli replan) and adds one"
        else:
            way = pipeline_mod.Pipeline.way_out(pipeline_mod.policy(t))     # one place for the advice (CC-112)
        if code in ("proof", "observations"):
            # CC-104 c8: proof owed. The row stays where it is, with its history; the way back is the one above.
            way = "proof owed: " + way
        return f"{flow_mod.OWED[code]}; {way}"

    def merge_batch(self, project, keys=None):
        """The project's Ready-to-Merge tickets Jay can merge now, in merge order, and the ones that cannot.

        Mergeable: READY_TO_MERGE, an APPROVE recorded for a head, and the last GitHub poll sees exactly that
        PR open at that head, green and not a draft. Order: a ticket another one is blocked by goes first, then
        oldest PR first. Returns (ready [{key, title, pr, head, gate}], skipped [{key, reason}])."""
        ts = self._need_tasks()
        wanted = {str(k).upper() for k in keys} if keys else None
        ready, skipped = [], []
        for row in ts.list(project=project):
            if row["status"] != "READY_TO_MERGE" or (wanted is not None and row["key"] not in wanted):
                continue
            t = ts.get(row["key"])
            w = self.pipeline.work(t["key"])
            rv = w["review"]
            prs = {p["ref"]: p for p in self._open_prs(t)}
            ref = rv.get("pr") or (next(iter(prs)) if len(prs) == 1 else None)
            pr = prs.get(ref) if ref else None
            pin = self.pipeline.pin_of(t["key"])
            hold = self._merge_hold(t, w)
            foreign = bool(pin) and pin.rpartition("#")[0].lower() != str(registry.github_of(t["project"]) or "").lower()
            # A convenience press, never a bypass: an open gate other than the merge gate itself (plan, UI,
            # deploy, failure) keeps the ticket out, exactly as it would keep it out of a merge by hand.
            reason = ("an open " + str(w["gate"]) + " gate" if w["gate"] not in (None, "merge")
                      else "no approved review" if rv["verdict"] != "APPROVE" or not rv["head"]
                      else hold if hold
                      else "its PR is in another repository; merge it by hand" if foreign
                      else "the review was not on its pinned PR" if pin and str(rv.get("pr") or "").lower() != pin.lower()
                      else "its PR is not open (or several are linked)" if not pr
                      else "the PR head changed since the review" if pr["head"] != rv["head"]
                      else "CI is not green" if not pr["ciGreen"]
                      else "the PR is a draft" if pr["draft"] else None)
            if reason:
                skipped.append({"key": t["key"], "reason": reason})
                continue
            title = CONTROL_RE.sub(" ", str(t["title"])).strip()[:90]
            ready.append({"key": t["key"], "title": title, "pr": ref, "head": rv["head"], "gate": w["gate"],
                          "blockedBy": t.get("blockedBy") or []})
        if wanted:
            found = {r["key"] for r in ready} | {s_["key"] for s_ in skipped}
            skipped += [{"key": k, "reason": "not Ready to Merge"} for k in sorted(wanted - found)]

        def pr_no(r):
            try:
                return int(str(r["pr"]).rsplit("#", 1)[1])
            except (IndexError, ValueError):
                return 10 ** 9
        ready.sort(key=pr_no)
        ordered, placed = [], set()
        keys_ready = {r["key"] for r in ready}

        def place(r, seen=()):
            if r["key"] in placed or r["key"] in seen:
                return
            for b in r["blockedBy"]:
                if b in keys_ready:
                    place(next(x for x in ready if x["key"] == b), seen + (r["key"],))
            placed.add(r["key"])
            ordered.append(r)
        for r in ready:
            place(r)
        return [{k: v for k, v in r.items() if k != "blockedBy"} for r in ordered], skipped

    UPDATE_PROJECT = "commandcenter"      # CC-204: Command Center tickets only; other projects are their own ticket
    UPDATE_STATES = ("IN_REVIEW", "READY_TO_MERGE")

    def _poll_node(self, project, ref):
        """The raw GitHub poll node for a PR ref (owner/repo#N), or None. `_pr_of` drops fields the press needs."""
        num = str(ref).rpartition("#")[2]
        for pr in ((self.gh.get(project) or {}).get("data") or {}).get("prs") or []:
            if isinstance(pr, dict) and str(pr.get("number")) == num:
                return pr
        return None

    def behind_list(self, project):
        """CC-204: the tickets whose one open PR the last poll saw BEHIND main, for the Update from main list. Display
        only: Merge ready (merge_batch) and its gates are not touched. Empty outside the project the press serves."""
        if project != self.UPDATE_PROJECT or self.tasks is None:
            return []
        out = []
        for row in self.tasks.list(project=project):
            if row["status"] not in self.UPDATE_STATES:
                continue
            t = self.tasks.get(row["key"])
            prs = self._open_prs(t)
            if len(prs) != 1:
                continue
            node = self._poll_node(project, prs[0]["ref"]) or {}
            if node.get("mergeStateStatus") != "BEHIND" or not str(node.get("headRefName") or "").startswith(t["key"] + "-"):
                continue
            out.append({"key": t["key"], "pr": prs[0]["ref"], "head": prs[0]["head"], "branch": node["headRefName"]})
        return out

    async def act_update_branch(self, project, key, head, actor="jay", developer=False):
        """Update from main (CC-204, Jay's third press): GitHub merges main into the ticket's PR branch, with the head
        Jay saw as expected_head_sha. Never a rebase, never a force, nothing pushed from a checkout. Every refusal runs
        before the one write. The press writes no status: the CC-192 carry decides about the records once CI is green on
        the merge commit."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: Update from main writes to a pull request branch")
        self._need_tasks()
        if self._project(project) is None:
            raise ActionError(404, "unknown project")
        self._not_paused(project, "update from main")
        if project != self.UPDATE_PROJECT:
            raise ActionError(409, "Update from main is for Command Center tickets only")
        if not isinstance(key, str) or not TICKET_KEY_RE.match(key) or not key.startswith("CC-"):
            raise ActionError(400, "key must be a Command Center ticket key")
        if not isinstance(head, str) or not pipeline_mod.SHA_RE.fullmatch(head):
            raise ActionError(400, "head must be the full 40-character head the board showed")
        if not self.tasks.exists(key) or self.tasks.get(key)["project"] != project:
            raise ActionError(404, "no such ticket in this project")
        t = self.tasks.get(key)
        if t["status"] not in self.UPDATE_STATES:
            raise ActionError(409, f"{key} is {t['status']}; Update from main needs IN_REVIEW or READY_TO_MERGE")
        prs = self._open_prs(t)
        if len(prs) != 1:
            raise ActionError(409, "the ticket needs exactly one open PR; it has " + str(len(prs)))
        ref = prs[0]["ref"]
        repo, _, num = ref.rpartition("#")
        node = self._poll_node(project, ref) or {}
        branch = str(t.get("branch") or "")
        if not branch.startswith(key + "-") or branch != node.get("headRefName"):
            raise ActionError(409, "the ticket's branch is not the PR's branch; nothing was updated")
        target = (self._project(project) or {}).get("branch") or "main"
        if key in self._branch_updating:
            raise ActionError(409, "an update for this ticket is already running")
        self._branch_updating.add(key)
        try:
            return await self._update_branch(t, ref, repo, num, head, target)
        finally:
            self._branch_updating.discard(key)

    async def _update_branch(self, t, ref, repo, num, head, target):
        key, project = t["key"], t["project"]

        def gh(args):
            return asyncio.to_thread(self.gh_cli, args)
        code, out, err = await gh(["gh", "pr", "view", num, "--repo", repo, "--json",
                                   "state,headRefName,headRefOid,baseRefName,isCrossRepository"])
        try:
            view = json.loads(out) if code == 0 else None
        except ValueError:
            view = None
        if not isinstance(view, dict):
            raise ActionError(409, "GitHub did not answer; nothing was updated")
        if view.get("state") != "OPEN":
            raise ActionError(409, f"{ref} is not open; nothing was updated")
        if view.get("isCrossRepository") is not False:
            raise ActionError(409, f"{ref} comes from another repository; nothing was updated")
        if view.get("baseRefName") != target:
            raise ActionError(409, f"{ref} does not target {target}; nothing was updated")
        if view.get("headRefName") != t.get("branch"):
            raise ActionError(409, "the PR's branch is not the ticket's branch; nothing was updated")
        if view.get("headRefOid") != head:
            raise ActionError(409, "the PR head changed since you looked; open the board again")
        code, out, err = await gh(["gh", "api", f"repos/{repo}/compare/{target}...{head}", "--jq", ".behind_by"])
        try:
            behind = int(out.strip()) if code == 0 else None
        except ValueError:
            behind = None
        if behind is None:
            raise ActionError(409, "GitHub did not say how far behind it is; nothing was updated")
        if behind <= 0:
            raise ActionError(409, f"{ref} is not behind {target}; nothing was updated")
        self._event("security", "pr.update_branch", f"Jay asked GitHub to merge {target} into {ref} at {head[:7]} ({key})",
                    project=project, ref=key, data={"pr": ref, "head": head, "stage": "request"})
        code, out, err = await gh(["gh", "api", "-X", "PUT", f"repos/{repo}/pulls/{num}/update-branch",
                                   "-f", f"expected_head_sha={head}"])
        if code != 0:
            why = (err.strip().splitlines() or ["GitHub refused the update"])[-1][:200]
            self._event("security", "pr.update_branch", f"GitHub refused the update of {ref} at {head[:7]}: {why}"[:300],
                        project=project, ref=key, data={"pr": ref, "head": head, "stage": "refused"}, severity="warn")
            raise ActionError(409, f"GitHub refused the update: {why}")
        self._event("security", "pr.update_branch", f"GitHub accepted the update of {ref} at {head[:7]} ({key})",
                    project=project, ref=key, data={"pr": ref, "head": head, "stage": "accepted"})
        self._pipeline_result(*self.pipeline.branch_updated(key, ref, head), actor="jay")
        return {"ok": True, "key": key, "pr": ref, "from": head}

    @staticmethod
    def _merge_item(i, r):
        """CC-057: one numbered item for MERGE_TEMPLATE: the ticket line, then its own merge command alone on the
        next line. PR and SHA both come from the same row r, and are refused unless they are exactly owner/repo#N
        and 40 lowercase hex: a command without the full head precondition is never sent. The title is free text,
        so it is folded to one line (str.split also splits U+2028/U+2029/U+0085) and never becomes a command."""
        pr, head = r.get("pr"), r.get("head")
        m = MERGE_PR_RE.fullmatch(pr) if isinstance(pr, str) else None
        if not m or not isinstance(head, str) or not MERGE_SHA_RE.fullmatch(head):
            raise ActionError(409, f"{r.get('key')}: its PR or head is not in the form a merge command needs; "
                                   "nothing was sent")
        title = " ".join(str(r.get("title") or "").split())
        return (f"{i}. {r['key']} — {pr} — head {head} — {title}\n"
                f"   gh pr merge {m['num']} --repo {m['repo']} --match-head-commit {head}")

    async def act_merge(self, project, items=None, actor="jay", developer=False, via=None):
        """Merge: Jay approves exactly the (ticket, head) pairs the confirm box listed (`items`) that are still
        mergeable at those very heads (merge_batch), and asks the project's idle coordinator to merge them one at a
        time in that order (MERGE_TEMPLATE). ccd merges nothing itself.

        Like Go Live: every check that can refuse (403/404/409/400) runs before the message; after it, a ticket that
        cannot be approved (its head or gate moved during the send) is reported in `errors` and never undoes the
        others. A ticket whose head or readiness changed since the box was shown is skipped, never approved.
        `via="slack"`: Jay's reply in his Slack DM (Daemon.slack_merge) instead of Developer Unlock; never from the
        API."""
        if actor != "jay" or not (developer or via == "slack"):
            raise ActionError(403, "Developer Unlock required: Merge approves and merges pull requests")
        self._need_tasks()
        if self._project(project) is None:
            raise ActionError(404, "unknown project")
        self._not_paused(project, "merge")
        if not isinstance(items, list) or not items or len(items) > 50 or not all(
                isinstance(i, dict) and isinstance(i.get("key"), str) and TICKET_KEY_RE.match(i["key"].upper())
                and isinstance(i.get("head"), str) and pipeline_mod.SHA_RE.fullmatch(i["head"]) for i in items):
            raise ActionError(400, "items must be the [{key, head}] pairs the confirm box listed")
        shown = {i["key"].upper(): i["head"] for i in items}
        listed, skipped = self.merge_batch(project, list(shown))
        ready = [r for r in listed if r["head"] == shown.get(r["key"])]
        skipped += [{"key": r["key"], "reason": "its PR head changed since you looked; open Merge ready again"}
                    for r in listed if r["head"] != shown.get(r["key"])]
        if not ready:
            why = "; ".join(f"{x['key']}: {x['reason']}" for x in skipped)[:300]
            raise ActionError(409, f"{project} has nothing ready to merge" + (f" ({why})" if why else ""))
        lines = "\n".join(self._merge_item(i, r) for i, r in enumerate(ready, 1))
        text = MERGE_TEMPLATE.format(project=project, items=lines,
                                     via="Slack (his own reply in his DM)" if via == "slack" else "command-center")
        for r in ready:
            self._broker("pr.merge", project, f"{r['pr']} @ {r['head'][:12]} ({r['key']}; Merge, by the coordinator)")
        name = await self._to_coordinator(project, "merge", text, {"keys": [r["key"] for r in ready]})
        errors = []
        for r in ready:
            # CC-116: the message went out first, so every ticket (gate or not) is read again: a scope edit or a
            # hand move during the send leaves it not Ready to Merge or its check owed, and it is an error here
            # (the coordinator's step 1 checks the same before merging).
            t2 = self.tasks.get(r["key"])
            w2 = self.pipeline.work(r["key"])
            hold = self._merge_hold(t2, w2) if t2["status"] == "READY_TO_MERGE" else None
            if t2["status"] != "READY_TO_MERGE" or hold:
                errors.append({"key": r["key"], "error": f"it is no longer ready to merge: "
                                                         f"{hold or t2['status'].replace('_', ' ').lower()}; not approved"})
                continue
            # CC-116 finding 2: head and approval are rechecked for BOTH gate states (a ticket with no gate used to
            # skip this), together with the eligibility above, so a `ui` label added during the send is caught.
            if w2["review"]["verdict"] != "APPROVE" or self.pipeline.review_head(r["key"]) != r["head"]:
                errors.append({"key": r["key"], "error": "its reviewed head or approval changed while the message "
                                                        "was sent; not approved"})
                continue
            if r["gate"] != "merge":
                continue
            # Jay's authorisation, recorded for this exact head (merge:<sha>) — only if the review still covers it.
            try:
                self._pipeline_result(*self._wrap(self.pipeline.confirm, r["key"], "merge", actor, via),
                                      actor=actor)
            except ActionError as e:
                errors.append({"key": r["key"], "error": e.message})
        return {"ok": True, "project": project, "coordinator": name,
                "merging": [{k: r[k] for k in ("key", "pr", "head")} for r in ready], "skipped": skipped,
                "errors": errors}

    async def act_go_live(self, project, actor="jay", developer=False, keys=None):
        """Go Live: Jay approves the live-deploy gates the confirm box showed (`keys`) that are still open, and asks
        the project's idle coordinator to PREPARE the deploy by the repository's runbook and wait
        (GO_LIVE_TEMPLATE). Jay confirms the deploy himself in the coordinator's pane. ccd runs no deploy itself."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: Go Live approves live deploys and messages Claude")
        self._need_tasks()
        if not any(p["key"] == project for p in self.cfg["projects"]):
            raise ActionError(404, "unknown project")
        self._not_paused(project, "deploy")
        if not isinstance(keys, list) or len(keys) > 200 or not all(
                isinstance(k, str) and re.fullmatch(r"[A-Za-z]{1,8}-\d{1,6}", k) for k in keys):
            raise ActionError(400, "keys must be the list of ticket keys the confirm box showed")
        shown = [k.upper() for k in dict.fromkeys(keys)]
        # CC-128: the 30-minute guard only counts once a press is delivered (went_live), so two overlapping presses
        # could both pass it and the second replace the first's launch ID. One press per project at a time; a second
        # one is refused at once (never queued: a hung delivery must not hold later presses). No await sits between
        # locked() and the acquire, so two presses cannot both get in.
        lock = self._go_live_locks.setdefault(project, asyncio.Lock())
        if lock.locked():
            raise ActionError(409, "Go Live is already being sent")
        async with lock:
            return await self._go_live_locked(project, actor, shown)

    async def _go_live_locked(self, project, actor, shown):
        blocked = self._go_live_blocked(project)
        if blocked:
            raise ActionError(409, blocked)
        # Approve only what Jay saw AND is still open: a gate that opened after the page loaded stays open for him.
        open_now = [a["key"] for a in self.go_live_review(project)["approves"]]
        pending = [k for k in shown if k in open_now]
        try:
            pulled = releasemail.pulled(self.store, project)
        except Exception as e:  # noqa: BLE001 — unreadable pulls: nothing approved, nothing sent (CC-128, Codex p3)
            raise ActionError(503, "Go Live could not run: the Slack pulls could not be read, nothing was sent") from e
        skipped = [{"key": k, "reason": releasemail.PULL_REASON if k in pulled
                    else "its live-deploy gate is no longer open"} for k in shown if k not in open_now]
        # CC-128 x CC-088 order: the pull checks above run first, so a press they stop stores no launch ID and
        # replaces no older one. The ID is only made here; it is stored right before the message, below.
        launch_id = self._issue_launch_id(project)
        self._broker("go_live.approve", project, ("Go Live: " + (", ".join(pending) or "none"))[:200])
        # The coordinator must be reachable before anything is approved: no approval without the message. Every
        # check that can refuse (409) runs before it; after it, a ticket that cannot be approved (its gate moved
        # since the page loaded) is reported in `errors` and never undoes the others.
        # CC-088: no Slack pull from here until went_live (ReleaseMail.pull refuses it while any press runs: a counter,
        # so an overlapping press cannot clear another's hold), so the message's list of
        # approved tickets stays true (Codex round 1). Nothing awaits between the check above and this line.
        self.going_live += 1
        try:
            # CC-128: before the message, with the hold on, so the stored set of merged tickets is taken at the same
            # point as before. With the policy on a store failure sends nothing (503; the finally below gives the
            # counter back); only a CONFIRMED off sends the press without an ID (security read L3, Codex p3).
            launch_id, prior = self._keep_launch_id(project, launch_id)
            try:
                # Inside the restore: a text that cannot be built must not leave this ID replacing the older press's.
                text = self._go_live_text(project, pending, launch_id)
                name = await self._to_coordinator(project, "go-live", text, {"approved": pending})
            except BaseException:
                self._restore_launch_id(project, launch_id, prior)   # a press that failed left the earlier ID valid
                raise
            approved, errors = [], []
            for key in pending:
                # Defense in depth (tech review A4): pulls are read again right before each approval.
                try:
                    held = key in releasemail.pulled(self.store, project)
                    reason = releasemail.PULL_REASON
                except Exception:  # noqa: BLE001 — unreadable counts as pulled: not approved, its gate stays open
                    held, reason = True, "the Slack pulls could not be read, so it was not approved"
                if held:
                    skipped.append({"key": key, "reason": reason})
                    continue
                try:
                    self._pipeline_result(*self._wrap(self.pipeline.confirm, key, "deploy", actor, "go-live"),
                                          actor=actor)
                    approved.append(key)
                except Exception as e:  # noqa: BLE001 — one ticket must not stop the others
                    errors.append({"key": key, "error": str(e)[:160]})
            if self.night is not None:
                self.night.went_live(project, approved)
        finally:
            self.going_live -= 1
        return {"ok": True, "project": project, "coordinator": name, "approved": approved, "skipped": skipped,
                "errors": errors}

    def go_live_review(self, project):
        """What Go Live would approve in `project` (tickets whose live-deploy gate is open), and what Jay should
        look at first: tickets merged into main (VERIFYING) that are not verified, or still wait for a UI review.
        Go Live prepares the deploy of main as it is, so those ride along. An item Jay pulled from the release by
        Slack (CC-088) is never approved: it is a warning, because its code still ships until reverted."""
        out = {"approves": [], "warnings": []}
        if self.tasks is None or self.pipeline is None:
            return out
        open_ = sorted((t for t in self.tasks.list(project=project) if t["status"] not in tasks_mod.CLOSED),
                       key=lambda t: t["number"])
        marks = self.pipeline.compact(t["id"] for t in open_)
        try:
            pulled = releasemail.pulled(self.store, project)
        except Exception:  # noqa: BLE001 — the HQ page must not break: approve nothing and say why
            out["warnings"].append({"key": "Slack", "title": "Slack pulls",
                                    "reason": "the Slack pulls could not be read: nothing can be approved until they can"})
            return out
        for t in open_:
            m = marks.get(t["id"]) or {}
            row = {"key": t["key"], "title": CONTROL_RE.sub(" ", str(t["title"])).strip()[:100]}
            is_pulled = t["key"] in pulled
            reasons = [releasemail.PULL_REASON] if is_pulled else []
            if m.get("gate") == "deploy" and not is_pulled:
                out["approves"].append(row)
            # CC-154: a pulled VERIFYING ticket used to skip these checks (a continue), hiding that its merged
            # code is unverified; one row per ticket, the pull reason first.
            if t["status"] == "VERIFYING":
                if m.get("gate") == "ui":
                    reasons.append("UI review still open")
                elif (m.get("verification") or {}).get("result") != "pass":
                    reasons.append("merged, not verified")
            if reasons:
                out["warnings"].append(dict(row, reason="; ".join(reasons)))
        return out

    GO_LIVE_GAP = 1800            # s: no second Go Live this soon after the first
    GO_LIVE_OPEN_MAX = 12 * 3600  # s: an unfinished Go Live blocks the next one for at most this long

    def _go_live_blocked(self, project):
        """Why Go Live must not run now (409 text), or None: a night shift is running, or a Go Live was sent
        recently, or is unfinished (a ticket it approved is not recorded deployed yet)."""
        if self.night is None:
            return None
        if self.night.active(project):
            return f"{project}'s night shift is still running; end it first"
        st = self.night.get(project)
        at = st.get("goLiveAt")
        age = _now() - at if at else None
        if age is None or age >= self.GO_LIVE_OPEN_MAX:
            return None
        if age < self.GO_LIVE_GAP:
            return f"Go Live was sent for {project} {int(age // 60)} min ago; let the coordinator finish"
        for key in st.get("goLiveKeys") or []:
            try:
                t = self.tasks.get(key)
                d = self.pipeline.work(key).get("deploy") or {}
            except tasks_mod.TaskError:
                continue
            if t["status"] not in tasks_mod.CLOSED and d.get("approvedAt") and not d.get("result"):
                return f"the last Go Live for {project} is unfinished: {key} is approved but not recorded deployed yet"
        return None

    async def act_task_check(self, project, actor="jay", developer=False, copy=False, over_budget_ok=False):
        """Ask the project's coordinator Claude to check its open tasks against the repo (TASK_CHECK_TEMPLATE).
        Jay with Developer Unlock (it types into Claude). Never into a busy or blocked coordinator. With copy,
        nothing is sent: the message comes back for Jay to paste into any Claude in that repo."""
        if actor != "jay" or not developer:
            raise ActionError(403, "Developer Unlock required: the task check sends a message to Claude")
        self._need_tasks()
        proj = self._project(project)
        if proj is None:
            raise ActionError(404, "unknown project")
        self._not_paused(project, "task check")
        if copy:
            text, n = self.task_check_text(project)
            return {"ok": True, "project": project, "coordinator": None, "openTasks": n, "text": text}
        text, n = self.task_check_text(project)
        approval = self.budget_press("task check", project, over_budget_ok)
        if approval:
            return approval
        name = await self._to_coordinator(project, "task-check", text, {"count": n})
        return {"ok": True, "project": project, "coordinator": name, "openTasks": n}

    async def act_dispatch(self, project, task, verb, note="", actor="jay", over_budget_ok=False):
        """Send one task to a coordinator, under the dispatch skill's rules.

        Coordinators only (lanes are the coordinator's call), canonical name
        only, never into a busy or blocked agent, and the message carries the
        skill's non-authorisation preamble word for word.
        """
        allowed = set(self.cfg.get("dispatch_projects") or ("samvision", "gauzemate"))
        proj = self._project(project)
        if proj is None:
            raise ActionError(404, "unknown project")
        if project not in allowed:
            raise ActionError(409, f"{project} has no coordinator; tasks go to a lane (see the dispatch skill)")
        self._not_paused(project, "dispatch")
        if verb not in DISPATCH_VERBS:
            raise ActionError(400, f"verb must be one of {', '.join(DISPATCH_VERBS)}")
        is_ticket = isinstance(task, str) and self.tasks is not None and bool(TICKET_KEY_RE.match(task)) \
            and self.tasks.exists(task)
        if not isinstance(task, str) or not (TASK_ID_RE.match(task) or is_ticket):
            raise ActionError(400, f"taskId must look like {registry.prefix_of('samvision')}-056, GYST-VN-009 or "
                                   f"#42, or be an existing ticket key")
        if is_ticket and self.tasks.get(task)["project"] != project:
            raise ActionError(409, f"{task} belongs to another project")
        if not isinstance(note, str) or not NOTE_RE.match(note):
            raise ActionError(400, "note must be printable, one line, at most 500 characters")
        # CC-086 R1: stopping work must remain possible during a hold for both Jay and agents.
        if verb != "stop":
            if actor == "jay":
                approval = self.budget_press("dispatch", project, over_budget_ok)
                if approval:
                    return approval
            else:
                self.budget_gate("dispatch", project, self.tasks.get(task) if is_ticket else {}, actor)
        self._throttle(f"dispatch:{project}", 5.0)
        name = coordinators.canonical(proj)
        # The one resolver decides which Claude is the coordinator (a session binding, not a name).
        if not self.herdr_state["ok"]:
            raise ActionError(503, "herdr unreachable")
        await self.resync("action")
        r = coordinators.resolution(proj, self.panes)
        if r["state"] != "ready":
            raise ActionError(409, f"{project}'s coordinator is not identified ({r['state']}); adopt it in Workspace")
        agent = await self._fresh_agent(r["paneId"])
        if agent["status"] not in ("idle", "done"):
            raise ActionError(409, f"{name} is {agent['status']}; dispatch only goes to an idle coordinator")
        plan = self._plan_for(task) or "none – plan it first per your workflow"
        text = DISPATCH_TEMPLATE.format(verb=verb, task=task, plan=plan, note=note.replace('"', "'"))
        self._reset_gate(agent["pane_id"])
        self._event("action", "action.dispatch", f"{verb} {task} → {name}", project=project, agent_id=agent["pane_id"],
                    ref=task, data={"kind": verb})
        self._broker("pane.input", project, f"dispatch {verb} {task} -> coordinator pane {agent['pane_id']}")
        try:
            await self._pane_send(agent["pane_id"], lambda: self.herdr.prompt(agent["pane_id"], text), jay=True)
        except (OSError, herdr_mod.HerdrError, asyncio.TimeoutError) as e:
            self._event("action", "action.failed", f"dispatch to {name} failed", severity="warn",
                        project=project, data={"kind": "dispatch", "error": str(e)[:160]})
            raise ActionError(502, f"herdr refused: {e}")
        if is_ticket:
            rule = DISPATCH_TRANSITIONS.get(verb)
            t = self.tasks.get(task)
            self._task_event("task.updated", t, f"dispatched: {verb} → {name}", {"kind": "dispatch"})
            # A pipeline ticket moves only through its own steps (start records branch, worktree, lane);
            # CC-183: start is the only way into IN_PROGRESS, so only "plan" has a rule here.
            if rule and not self.pipeline.participating(task):
                self._auto(task, rule[0], rule[1], f"dispatch '{verb}' accepted by idle coordinator {name}")
        return {"ok": True, "coordinator": name, "task": task, "verb": verb, "plan": plan}
