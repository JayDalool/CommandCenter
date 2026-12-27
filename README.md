# Command Center V2

The control plane for Jay's agent fleet on jay-server.

```
server/ccd/   the headless daemon: observes herdr, GitHub and the host; owns no agent
server/tests/ unit + integration tests (a fake herdr that speaks the real protocol)
scripts/      systemd user unit, installer, live canary
web/app/      the browser UI (P4B): React + TypeScript + Vite, served by ccd at /
web/prototypes/ P4A design review (historical)
docs/         API, security model, architecture
```

The legacy board in `~/command-center` keeps working throughout. When ccd
answers, it reads ccd's `/api/state` and makes no GitHub or git calls of its
own; when ccd is down, it builds locally exactly as before.

## Rules that do not bend

- **herdr owns every Claude pane.** ccd never starts, splits or supervises an
  agent, and never touches a coordinator's lifecycle. Stopping or restarting ccd
  affects no agent. Three deliberate exceptions (control room, spec §8–§9), all
  through herdr's existing `agent.prompt` on an idle pane: Jay's answers resume
  the ticket's EXISTING task session (`sv-071`), when a ticket closes (a
  pipeline step, or Jay with Developer Unlock) its task session is asked to
  `/exit` once idle, and **Check tasks** (Jay with Developer Unlock) sends a
  project's idle coordinator one fixed message asking it to propose stale
  tasks — only Jay's "Cancel it" cancels one; **Night shift** sends each idle
  coordinator the `/night-shift` skill (`server/ccd/skills/night-shift/SKILL.md`):
  work every task that does not wait for Jay end to end, never merge or deploy; **UI tests** (on
  request) sends the `/ui-test` skill: Playwright tests of the UI merged since the
  last run, kept in the repo, findings for Jay to Fix it / Skip. ccd then reminds an
  idle night-shift coordinator to continue until its morning report says
  `Status: complete` (or nothing moves after 3 reminders). A coordinator is never a task session.
  **Work mode** (Jay's switch per project, every project off until he turns it on): ccd reminds an idle
  project lead, at most every 10 minutes, of the tickets it can move without Jay, by key, stage, priority and due
  date (`server/ccd/workmode.py`). Same safety as the night shift: idle pane, empty input line, never over a
  draft; it rests after 3 reminders with no ticket change and stops for the day after 36.
  **Named lead reminders** (CC-176, `named_lead_reminders`, off until Jay turns it on): Messages nudges already reach
  a named lead (`claude -n cto`). With this on, the night-shift, work-mode and lead-reset checks also accept a named
  lead's input box. Read at start; only a JSON `true` counts.
  **Lead reset alerts** (CC-077, `lead_reset_alerts`, off until Jay turns it on): ccd works out when a project lead
  should be cleared (a ticket reached DONE with its closing note, evidence and the lead's notes saved, or the lead's
  context passed `lead_context_reset_tokens`, 200000) and the lead is idle with an empty input line, then saves
  "reset due" and raises one Needs Jay item. Alert only unless `lead_auto_reset` is also on.
  **Lead auto reset** (CC-070, `lead_auto_reset`, off until Jay turns it on; needs
  `lead_reset_alerts`; only a JSON `true` counts): ccd clears the idle lead itself, once per session (no retry: after an aborted or backspaced `/clear` the Needs Jay item says Jay types `/clear` himself). This is a
  fourth, deliberate exception to "ccd types nothing", and it is not `agent.prompt`: it types `/clear` WITHOUT Enter
  (`pane.send_text`), reads the input box back, and presses Enter only when the box holds exactly `/clear` with
  `/clear` highlighted in the slash menu; then it sends one fixed opener the same way. Anything else in the box (a
  draft of Jay's) means no Enter and no Backspace, and one Needs Jay item. Every ccd write into a pane takes the
  pane's lock, so Jay's presses get 409 "lead reset in progress" while it runs (`server/ccd/leadreset.py`).
  **Messages** (Jay's answers C1-C8): Jay's message to a project lead or the CTO is stored, and the idle lead gets one
  fixed nudge to read it with `scripts/cc-inbox` (never Jay's words in the pane). The one place ccd STARTS a Claude:
  Jay's Start in Messages, while `chat_start_leads` is true, after a budget check (`herdr workspace create` +
  `herdr agent start` in a new workspace; nothing in Jay's layout is split, moved or closed).
- **Waiting for Jay is per task.** A task does not start while it, or a task it
  is blocked by, has an open question, plan or blocker for Jay; everything else
  keeps moving (tasks that need a lawyer never hold anything).
- **Loopback only.** ccd binds `127.0.0.1:7777`, fixed in code. No public port,
  no Cloudflare, no Tailscale Serve, and the herdr socket is never bridged to TCP.
  The Windows client will reach it with `ssh -L 7777:127.0.0.1:7777 jay-server`.
  CommandCenter.exe also signs in over that SSH login (`scripts/cc-session`), so nothing is pasted.
- **No dangerous endpoints.** There is no API that merges or deploys, and none
  for production, secrets, Docker, destructive git, or config/rule changes. Jay decides every merge and
  the project's lead runs it only on his "merge it"; ccd cannot stop a merge typed by hand and does not record a
  word typed in a pane. A deploy is done by an agent under the pipeline's gates; ccd only records it, and a
  LIVE deploy cannot be recorded before Jay approved it. Three **Jay presses**
  (`/api/jay/…`, Jay with Developer Unlock, a second confirm in the UI) are the
  only exceptions, and a test keeps it to these three: **Merge ready** approves
  exactly the reviewed, green PR heads and asks each repo's coordinator to merge
  them one at a time (CI on main between merges), each with its own command carrying the approved full SHA as
  `--match-head-commit`, so GitHub refuses any other head; **Go Live** **prepares only**
  (`POST /api/jay/go-live`): it approves the project's open live-deploy gates and
  asks its coordinator to prepare the deploy (runbook steps, checks, rollback
  plan) and wait. Jay confirms the deploy himself in the coordinator's pane. The
  message orders no deploy, but the approval it records is a full live-deploy
  approval, so that wait rests on the message text, not on ccd (ADR 0006).
  **Update from main** (CC-204, `POST /api/jay/update-branch`) asks GitHub to merge main into a Command Center
  PR branch that is behind it, with the head Jay saw; never a rebase or force, and it writes no status: the
  CC-192 carry decides about the records once CI is green on the merge commit. Merge
  ready is a convenience, not a bypass: a ticket with any open gate other than
  the merge gate, no APPROVE at the PR's current head, red CI or a draft PR is
  listed as skipped and never sent. The per-ticket **Approve live deploy**
  button works the same way as Go Live: a real live-deploy approval, marked
  `jay:gate`, and a message that asks Claude to prepare and wait for Jay in the
  pane (the wait rests on the message text only). ccd itself deploys nothing and
  merges only what ADR 0007's low-risk policy allows. Terminals, Claude
  input, answers and file writes need a second credential, Developer Unlock
  (once per app session, [docs/SECURITY.md](docs/SECURITY.md)). A test asserts
  the route table exactly. See [docs/API.md](docs/API.md).
- **One project registry.** A project's name, ticket prefix and retired prefixes
  live in `server/ccd/registry.py` and nowhere else. GauzeMate is `GZ`; `GM-*`
  keys are history and keep working. A project with no registry row and no
  explicit prefix can hold no tickets.
- **SQLite holds operational metadata only.** No secrets, transcripts, pane
  output, property or licensed data. See [docs/SECURITY.md](docs/SECURITY.md).

## Run

```
cd server && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
../scripts/install-user-unit.sh            # install + start the user service
systemctl --user status ccd                # state
journal: ~/command-center/state/ccd.log    # JSON lines, rotated at 10 MB
```

Configuration comes from the legacy board's `config.json` (one project list
during migration); see `server/config.example.json`. State lives in
`~/command-center/state/ccd.db`; the local API token in
`~/.config/command-center/ccd.token` (0600).

## Test

```
cd server && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m unittest discover -s tests -t .
../scripts/ccd-canary.py check|stop-start|degrade|replay <seq>|ws-listen <s>|measure <s>
```

CI (`.github/workflows/ci.yml`) runs the backend unittest suite and the web typecheck and tests on every pull request to `main` and on every push to `main`.

## Web UI

```
cd web/app && npm ci && npm run build      # → web/app/dist, served by ccd at / (same origin)
npm test                                   # vitest: model, stream, controller, components
../../scripts/dev-ccd.py                   # dev ccd on 127.0.0.1:7788 (fake herdr, seeded tickets)
../../scripts/dev-ccd.py --port 7789       # a second preview beside a running one
```

From Windows: `ssh -N -L 7777:127.0.0.1:7777 jay-server`, open
http://127.0.0.1:7777, paste the token (`ssh jay-server cat
.config/command-center/ccd.token | clip`). Tickets live in
`~/command-center/data/tasks.db` — back it up as data.

## Go live (main)

```
scripts/go-live.sh --dry-run       # prints the origin/main sha, the new commits and the rollback runbook; changes nothing
scripts/go-live.sh                 # deploys origin/main: backs up tasks.db, switches the live checkout, builds the UI, restarts ccd
scripts/go-live.sh --branch <name> --i-know   # emergency hotfix only: another branch, not reviewed
scripts/reconcile-cc-ui.py         # dry run: what the control room does to the old CC UI tickets
scripts/reconcile-cc-ui.py --apply
```

main is the reviewed release line. `go-live.sh` never rolls back and prints no rollback commands (Q220, Q296): which
steps are safe depends on the schema the old release supports and on rows written since. It points at the runbook
index, [docs/runbooks/](docs/runbooks/) (pick the `tasks-db-vN-rollback.md` page for the schema in use), and never says
to copy the tasks.db backup back: that loses rows written since.

**Release check (CC-063).** After the restart, `go-live.sh` runs `server/ccd/release_check.py` for up to about 3
minutes. It checks three things: the API answers healthy, ccd is running as the process systemd reports, and `GET /`
returns a whole HTML page. Anything not clearly healthy counts as failed. It changes nothing and rolls nothing back. A
healthy run prints `release check: healthy` and writes a line to the release log. A failed run prints an alert in the
pane (naming the release and the failed checks, linking the runbook index), posts it once to Jay in Messages, and
writes a line to the release log.

Exit codes of `go-live.sh`: 0 healthy; 3 failed (including checker exit 4); 2 go-live
refused to start (a usage error, or a branch other than main without `--i-know`) or the check could not run (a
missing `python3`, a broken checker, any other checker exit code); 1 go-live stopped before the check, or the check
looked healthy but the ccd restart had failed. Record a pass only on 0.

An error part way through the check (for example a failed log write, a failed post, or an interrupted run) can leave
only some of the records (pane output, log line, alert); an interrupted run can also leave no final verdict.

## Roll back

`scripts/install-user-unit.sh --remove`. The legacy board falls back to local
builds on its own; nothing else depends on ccd yet.

## Deploying the UI

```
scripts/deploy-web.sh        # build → ~/.local/share/command-center/web/releases/<stamp>-<rev>/ → atomic `current` switch
```

ccd serves `~/.local/share/command-center/web/current` when it exists (else
`web/app/dist`), resolving the link per request, so a UI deploy needs no ccd
restart — except the very first, because ccd picks the directory when it
starts: restart ccd once after the first `deploy-web.sh`. Never `npm run build` into the served directory: Vite empties it, and
windows still running the previous build lose their lazy chunks ("Failed to
fetch dynamically imported module"). Each release carries the hashed assets of
the last 3 releases; `index.html` is `Cache-Control: no-cache`, hashed
`/assets/*` are `public, max-age=31536000, immutable`, and a missing asset is a
plain 404 (never the app shell). A window that still hits a missing chunk shows
"Command Center was updated" and reloads once (never over unsaved edits).

