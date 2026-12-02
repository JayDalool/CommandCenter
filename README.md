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
  work every task that does not wait for Jay end to end, merge only where no gate
  is open (SamVision and GauzeMate: Jay merges), never deploy; **UI tests** (on
  request) sends the `/ui-test` skill: Playwright tests of the UI merged since the
  last run, kept in the repo, findings for Jay to Fix it / Skip. ccd then reminds an
  idle night-shift coordinator to continue until its morning report says
  `Status: complete` (or nothing moves after 3 reminders). A coordinator is never a task session.
  **Work mode** (Jay's switch per project, every project off until he turns it on): ccd reminds an idle
  project lead, at most every 10 minutes, of the tickets it can move without Jay, by key, stage, priority and due
  date (`server/ccd/workmode.py`). Same safety as the night shift: idle pane, empty input line, never over a
  draft; it rests after 3 reminders with no ticket change and stops for the day after 36.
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
  for production, secrets, Docker, destructive git, or config/rule changes. Merges and deploys
  are done by agents under the pipeline's gates; ccd only records them, and a
  LIVE deploy cannot be recorded before Jay approved it. Two **Jay presses**
  (`/api/jay/…`, Jay with Developer Unlock, a second confirm in the UI) are the
  only exceptions, and a test keeps it to these two: **Merge ready** approves
  exactly the reviewed, green PR heads and asks each repo's coordinator to merge
  them one at a time (CI on main between merges); **Go Live** **prepares only**
  (`POST /api/jay/go-live`): it approves the project's open live-deploy gates and
  asks its coordinator to prepare the deploy (runbook steps, checks, rollback
  plan) and wait. Jay confirms the deploy himself in the coordinator's pane. The
  message orders no deploy, but the approval it records is a full live-deploy
  approval, so that wait rests on the message text, not on ccd (ADR 0006). Merge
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

**Release check (CC-063).** After the restart `go-live.sh` runs `server/ccd/release_check.py` for up to about 3
minutes. It looks at three things only: the API answers healthy, ccd is running with the process systemd reports
(not crashed), and the page loads (`GET /` returns a whole HTML page). Anything not clearly healthy counts as failed.
One wrapper covers the whole run: the first error anywhere in it (setup, a check, the log write, the token read, the
post) ends the check as failed at once. An error in setup or a check is named `checker error: <class>` (the class
only, never the error text) in the pane, the log line and the alert. Later errors reach fewer places. A log write
error on a healthy run is named in the alert and the pane, and no log line is written. A token or post error is named
in the pane and, when the log write works, in the log line as `postError` (except the Latin-1 token case under
Known limits, which is named in neither). The alert text is built before the token is read and the post is made, so
it cannot carry that error. A log write error after a failed verdict appears only in the pane. An unusable pane ends the check
with exit 1 (go-live: 2). Nothing is retried, so at most one post is made, and an unanswered post is never
repeated. It changes nothing and rolls nothing back. Healthy: `release check: healthy` and exit 0. Failed: exit 3, the
alert in the pane, a line in the release log, and one post to Jay in Messages when it can be made. The alert names the
release and the failed checks, links the runbook index, and says when no previous release is recorded. A healthy run
whose log line cannot be written is failed, not a pass. Run go-live with the 10-minute Bash timeout. Exit 0: record
pass. Exit 3: record fail and wait for Jay. Any other exit: record nothing and wait for Jay.

How `go-live.sh` maps the checker's exit: 0 stays 0 (healthy) and 3 stays 3 (failed). A 4, which this checker no longer
uses, becomes 3 (failed). Any other code (1, 2, 5, a crash, a missing `python3`) becomes 2 (the check could not run),
with the runbook pointer printed. If the check was healthy but the ccd restart had failed earlier, go-live exits 1.

What cannot alert (the pane and the exit code are then all there is):

- `python3` missing, or `release_check.py` missing or broken: no check runs; go-live prints `the release check could not
  run (exit N)` and the runbook link, exit 2. It is never healthy. The exit mapping above says which code becomes
  which.
- A steps file that cannot be read is not lost: the run is failed (exit 3) as `checker error: <class>`, with a fixed
  pointer to the runbook index in place of its text, and alerts once as usual. Only bad command-line arguments stop
  the check with exit 2, before any output exists.
- go-live stopped before the check ran: exit 1, and the pane names the step.
- A kill signal, or the 10-minute Bash timeout, ending the run part-way: there may be no final verdict. A post or a
  log line already written stays (see the bullet on what the alert cannot carry).
- An unusable pane (output cannot be printed) is a known limit. On a healthy run the log line is already written as
  healthy, no alert is sent, and the print error ends the check with exit 1, which go-live reports as could not run
  (exit 2). On a failed run the post and the log line were already tried, but the print error replaces exit 3 with exit
  1, so go-live again reports exit 2. Either way the exit is non-zero.
- An unusable post (ccd down, the token file missing, unreadable or not UTF-8, an error or no answer from ccd): the
  pane alert and the log line remain, with `notified: false`. A token or post error also adds
  `release check: the Messages post failed: <class>; it is not retried` to the pane and `postError` to the log line;
  an error answer or silence adds `(not confirmed in Messages: ...)`. A post that timed out after leaving may still
  have been stored once.
- An unusable release log: the alert and the post are made, and the pane adds
  `release check: the release log could not be written: <class>`. A healthy run then ends as failed (exit 3), naming
  the class in its alert.
- The alert cannot carry the class of its own delivery error. When the log write works, that class is in the log line
  as `postError` and in the pane. The alert also cannot carry a log write error after a failed verdict; that one
  appears only in the pane. A kill after the post or after the log append can leave one or both records with no
  final verdict.
- Known limits, each of which still ends non-zero:
  - If building the alert text fails, nothing is posted, a fallback text (release, failed checks, runbook pointer) is
    printed, and the pane says the Messages post failed. Exit 3.
  - A rare timing race at a request's timeout can turn a no-answer into a checker error, so a release may be called
    failed by mistake (a false alarm). Exit 3.
  - A token file with characters outside Latin-1: the alert is not sent, and the pane and the log do not name the error
    class. The verdict stays failed. Exit 3.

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

