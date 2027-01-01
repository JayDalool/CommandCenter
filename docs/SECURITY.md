# Security model (ccd, P2 + P4B)

## Exposure

- Binds `127.0.0.1:7777`. The host is a constant in `ccd/config.py`; there is
  no flag or environment variable to change it, and `__main__` refuses to run
  if it is edited to anything else. Verified live: every other interface
  (LAN, Tailscale, Docker bridges) refuses port 7777.
- No Cloudflare, no Funnel, no Tailscale Serve, no nginx vhost.
- The herdr socket is used only by ccd, as the same user, over its unix path.
  It is never bridged to TCP.

## Who may call it — and a deliberate deviation from the V2 plan

The plan (§13.4) said "authentication = SSH, no bearer token". That assumed
only SSH users can reach loopback. On this server that is not true: a second
login user, `minecraft-ai` (uid 1001), can open `127.0.0.1:7777` like anyone
else, and a web page in Jay's browser can aim requests at a tunnelled port.
So ccd adds, at no cost to Jay:

| Threat | Control |
|---|---|
| another local user, or a stray local process | per-install token, `~/.config/command-center/ccd.token`, 0600, required on everything but `/api/health` |
| DNS rebinding from a web page | `Host` must be `127.0.0.1:7777` / `localhost:7777`, or a tailnet address Jay names (below) |
| cross-site request from a web page (CSRF) | `Origin`, when present, must be the same origin; actions require `application/json`, which forces a CORS preflight ccd never approves; no CORS headers are ever sent |
| cross-site WebSocket hijacking | same Host/Origin/token checks on the upgrade |
| typing escape sequences into a pane | answers and notes must be printable, one line; control characters refused |

The token is never logged (uvicorn's access log is disabled because a WS token
can be a query string) and never returned by the API. The legacy board reads
the file directly; the Windows client will fetch it over the SSH connection
that carries the tunnel.

## Tokens

One place for every Command Center token: who issues it, where it is kept, how to renew it, and what other
processes of the same user can do with it. The detail stays in the sections linked here. No token value belongs in
this file, the repository, a ticket or a log.

| Token | Who issues it, and how | Where it is kept | Expiry and renewal | What it allows |
|---|---|---|---|---|
| ccd token | ccd, at start, when its file is missing, unreadable or shorter than 32 characters | `~/.config/command-center/ccd.token`; 0600 and a 0700 folder only when ccd writes a new file or creates the folder; an existing file it accepts, or an existing folder, keeps its mode | no expiry; rotate by hand (below) | every `/api` route but health: reads, ticket metadata, the guarded herdr actions |
| developer token | ccd, the same way, from its own file; ccd will not start if it equals the ccd token | `~/.config/command-center/developer.token`; 0600 and a 0700 folder only when ccd writes a new file or creates the folder; an existing file it accepts, or an existing folder, keeps its mode | no expiry; rotate by hand (below) | Developer Unlock, and through it file writes, uploads, attachments, terminals and prompts to Claude panes |
| identity (actor) token, typed as agent or service | Jay only, with Developer Unlock; shown once | ccd keeps only its SHA-256, expiry and fingerprint; the agent or service keeps the value | 30 days by default, at most 365; never deleted, revoked once | shows which agent or service made a write; nothing requires it yet |
| worker node token | ccd, once, when a node enrols; the node is unusable until Jay approves it | ccd keeps only its SHA-256; the node keeps the value | no renewal; a revoke is final and the name is never reused | proves which node sends a heartbeat; nothing else |
| fleet bearer token (CC-079) | Jay, by creating the file | the 0600 file `registry.py` names per app (`fleet.token_file`); ccd refuses a looser file | none in ccd; replace by hand (below) | ccd's read of one app's account counts |

Details: [Workspace, files and Developer Unlock](#workspace-files-and-developer-unlock-go-live),
[Audit trail, actor identity and metering](#audit-trail-actor-identity-and-metering-v2-phase-1-pr-7),
[Worker node tokens](#worker-node-tokens-v2-phase-1), [Fleet report](#fleet-report-cc-079) and
[docs/fleet-contract.md](fleet-contract.md).

**Safe storage.**

- Token files stay 0600 in a 0700 folder under `~/.config/command-center/`. Do not loosen them or copy them elsewhere.
- Never paste a token into a ticket, chat, Slack, a commit, a log, a URL or a screenshot. Ticket text has no
  redactor ([P4B additions](#p4b-additions)).
- ccd never logs the ccd token and never returns it from the API (above). The audit trail never records the body of
  the Developer Unlock routes, not even its hash.
- The browser keeps the ccd token in memory and `sessionStorage`, or `localStorage` if "remember" is ticked, for
  Command Center's own origin only, and never sends it in a URL ([P4B additions](#p4b-additions), Token in the browser).
- The developer token is typed once at Developer Unlock. The page keeps a session id, never the token.

**Renewal and rotation.**

1. ccd token: stop ccd, delete `ccd.token`, start ccd; it makes a new one. Paste the new token in every browser that
   remembered the old one, and give it to every enrolled worker node, which holds the ccd token as well as its own.
2. Developer token: stop ccd, delete `developer.token`, start ccd; it makes a new one. The new token ends every
   Developer session on every device, and the auto-deploy switch reads off (signature mismatch) until Jay switches it
   on again with the new token ([Auto-deploy policy](#auto-deploy-policy-cc-128-jays-dec-6-and-dec-7-decisions-off-by-default)).
3. Identity token: before it expires, Jay issues a new one with Developer Unlock and hands it to the agent or service
   directly, never through chat, a ticket or Slack; then he revokes the old one.
4. Worker node token: there is no renewal. Revoke the node and enrol it again under a new name; approve it only when
   the fingerprints match.
5. Fleet token: replace the file and the app's own copy together. Until both match, the app refuses ccd's call and is
   listed as did-not-respond.
6. Suspected leak: first **Lock all devices** in Settings (it needs a live Developer session, so do it before a new
   developer token ends them; it also ends unredeemed sign-in codes), then rotate the leaked token as above and
   revoke any identity or node token involved.

**Other processes of the same user.**

- Every process running as jay, agents and scripts included, can read `ccd.token` and `developer.token`. Mode 0600
  and the token check keep other Unix users out, not jay's own processes.
- `X-CCD-Actor` is self-asserted: a process holding the ccd token can claim any actor
  ([P4B additions](#p4b-additions), Attribution limit).
- Developer Unlock proves a click came from Jay at a screen. It does not stop code already running as jay, which can
  read `developer.token` itself ([Workspace, files and Developer Unlock](#workspace-files-and-developer-unlock-go-live)).
- Identity tokens live in the same Unix account, so they make a false claim visible, not impossible
  ([Audit trail, actor identity and metering](#audit-trail-actor-identity-and-metering-v2-phase-1-pr-7)).
- An enrolled worker node holds the ccd token, so enrol only machines that already hold it
  ([Worker node tokens](#worker-node-tokens-v2-phase-1)).
- The auto-deploy switch is a check against mistakes and stray rows, not against a process of that user
  ([Auto-deploy policy](#auto-deploy-policy-cc-128-jays-dec-6-and-dec-7-decisions-off-by-default)).

## Remote access over Tailscale (Jay, 2026-11-12)

D-006 kept ccd off the public internet and left remote access to a later, separately approved design. Jay chose
Tailscale Serve for it (HQ launch plan, question B1); a public tunnel such as Cloudflare is a separate decision.

- ccd still listens on `127.0.0.1` only. `tailscale serve` on jay-server forwards
  `https://<machine>.<tailnet>.ts.net` to it, and only devices signed in to Jay's tailnet can reach that name.
- `config.json` `"remote_origins"` lists those addresses exactly (`https://`, a `*.ts.net` name, no port, no path).
  Each adds one allowed `Host` and one allowed `Origin`; anything else in the list is refused and logged, never
  widened. With the list absent, nothing changes.
- A request carrying `Tailscale-Funnel-Request` (Tailscale's HTTP proxy adds it to traffic that arrives through
  Funnel, its public mode) is refused on every address, `/api/health` included. It is a backstop, not the control: in
  raw TCP modes (`--tcp`, `--tls-terminated-tcp`) no header is added, so the runbook allows plain HTTP Serve only and
  checks `tailscale funnel status`.
- "Only Jay's devices" depends on the tailnet's access rules and on jay-server not being shared to another tailnet;
  the runbook checks both before setup. The sign-in redeem endpoint (no ccd token, a 256-bit one-time code) is the
  only thing reachable without the token.
- The page's CSP names each tailnet origin's `wss://` address in `connect-src`, so live updates and terminals do not
  depend on a browser matching `'self'` to `wss:`.
- Not done, on purpose: requiring Tailscale's identity header (`Tailscale-User-Login`) for the remote Host. Anything
  that can reach ccd without Serve is already on jay-server's loopback, where it could send that header itself.
- The token, Developer Unlock, the JSON-only rule and every other check are unchanged. A phone or laptop on the tailnet
  still needs the ccd token, and Developer Unlock for anything that writes.

Setup and undo: `docs/runbooks/remote-access-tailscale.md`.

## What leaves ccd

Rendered state only: project keys, names, repo slugs and paths; agent pane
ids, canonical names, roles, states and working directories; PR/issue numbers,
titles, CI marks; checkbox counts and lines from `docs/jay/*.md`; host numbers.

**`/api/health` needs no token** and, since the launcher's tray notice (CC-023), carries `gates: {open, last}`:
two integers, the number of open owner gates and the id of the newest gate/blocked event. So another local
user or process can see how many items wait for Jay and roughly when the pipeline last needed him (the
activity rhythm). It reveals no ticket key, title, reason or project. The alternative was to give the
launcher a token, which `launcher/binary_test.go` forbids on purpose.

**`GET /api/night-shift` (token-gated) serves agent-written text**: the newest morning report of each project, up
to 64 KB (`nightshift.REPORT_MAX`), read as bytes from `~/command-center/night-shift/<project>/` (a plain `.md`
file, no symlink, project key matched against `^[a-z][a-z0-9_-]{0,31}$`). The coordinator Claude writes it, so
it can quote anything the coordinator saw: the page shows it as text, and the instructions tell it to copy no
licensed data, records or secrets into a report. It leaves ccd only to a client holding the ccd token, like the
rest of the API, and is never stored in SQLite or the log.

**Release email (CC-078, off until Jay switches it on).** One plain-text digest per live app, a day before its release
window, goes from ccd to Jay's SMTP provider: project name, window time, and ticket keys (with titles, except for a
client project, which carries keys only), passed through `redact()`. One recipient: `MAIL_TO` must be exactly one
address. TLS is verified or nothing is sent: port 465 implicit TLS, or 587 with STARTTLS (refused if the server does not
offer it); any other port is a config error; the default `ssl` context checks the certificate chain and host name. The
settings and Jay's address live only in `~/.config/command-center/mail.env` (`MAIL_HOST`, `MAIL_PORT`, `MAIL_USER`,
`MAIL_PASSWORD`, `MAIL_FROM`, `MAIL_TO`; path overridable by `CCD_MAIL_ENV` for tests), read at send time and refused
unless it is a plain file, owned by ccd's user, mode 0600 or stricter. They are never copied to the repo, ccd.db,
events, logs, alerts or `GET /api/notify`; a failure records only the step, the exception class and the SMTP code.
The mail path reads tickets and changes none: it cannot approve, request or record a deploy. The ledger
(`ccd.db` kv `release_mail:<project>`) keeps window, state, attempts, message id and the ticket keys each digest listed. A record that is not a list of rows (CC-159) is unreadable: ccd never writes over it, sends nothing for that app, refuses a Slack pull, and shows one "release mail record unreadable" alert.

**Pulls by Slack (CC-088).** After a digest is delivered, ccd DMs Jay one list per app (held until quiet hours end)
of the Scheduled keys, with titles unless a client project, as one message: if the keys do not fit one Slack message it
says "too many, use Command Center" and lists none, and Jay can still pull any item the emailed digest listed. Nothing in this path posts in quiet hours. Jay's reply in that thread with only ticket IDs from the
list pulls them. `Notifier.from_jay` is the only proof that a reply is his; a reply with attachments or files (a
forward or a share) never pulls, and only keys the emailed digest listed can be pulled (a key in neither is refused). A Slack pull only writes the ledger:
it records the key in the digest's ledger row (`pulls`, `ReleaseMail.pull`) and nothing else. It cannot approve, merge
or deploy anything, and it changes no gate, ticket or deploy record. It is refused while any Go Live is being
sent, and once this app's Go Live was sent after the digest. Go Live leaves a pulled key out of
what it approves, re-reads the pulls right before each approval, and shows it as a warning, because the code is on
main and still ships until reverted; a pull never blocks Go Live. Any other text in that thread (approve, ok, deploy,
merge, "add …") does nothing and gets a why: Slack never adds an item. A pull, or an urgent live deploy Jay approved
after the digest, sends one correction email by the digest's never-twice rules. A message that is not Jay's, in that
thread or anywhere, is dropped without a trace: no DM, no event, nothing stored. Jay's own reply that cannot pull
gets a why in the thread, except in quiet hours, when it gets none.

Never: the GitHub token, Claude credentials, the ntfy URL or any other config
value outside `PUBLIC_PROJECT_FIELDS`, `.env` contents, transcripts, and
**terminal titles** (Claude titles its terminal after the conversation, which
can quote anything).

Pane tails (`/api/agents/{id}/tail`) are the one path to raw output. They are
token-gated, on demand, bounded to 200 lines, passed through a credential
redactor, and never written to SQLite or the log. A redactor cannot recognise
licensed property data, which is why tails are opt-in and never persisted.

## What is stored (`~/command-center/state/ccd.db`)

Event kind, time, project key, pane id, PR/issue number and title-derived text,
from/to states, and a short whitelist of data keys (`store.EVENT_DATA_KEYS`).
Last-good GitHub responses (issue/PR metadata) and host numbers in `kv`.
Alert ids and acknowledgements. **Not stored:** pane output, blocked-agent
question text (shown live only), answer text (only its length), secrets.
Retention: 30 days, pruned daily; capped at 200,000 events.

## Actions

Allowed: answer a blocked agent, focus an agent, acknowledge an alert, dispatch
a task to an idle coordinator under the dispatch skill's rules. Every action is
audited before it runs. herdr methods outside an explicit allowlist
(`herdr.ALLOWED_METHODS`) are refused before they reach the socket — ccd cannot
close, split, start or move anything even by mistake. Since CC-070 every ccd write into a pane (`agent.prompt`,
`pane.send_text`, `pane.send_keys`) takes that pane's lock, so the optional lead auto reset ("Lead auto reset" below)
is never interleaved with another keystroke.

**Second GitHub write: Update from main (CC-204), Jay's press only.** `POST /api/jay/update-branch` (Jay with
Developer Unlock; no agent, poll, Slack reply or timer reaches it) runs one `gh api -X PUT repos/R/pulls/N/update-branch
-f expected_head_sha=<head>`: GitHub merges main into the PR branch, which is never rebased or forced, and ccd runs no
git command. Checks before the write: Command Center project only, the ticket IN_REVIEW or READY_TO_MERGE with one
open PR on its own `<KEY>-` branch, a fresh `gh pr view` (open, same repository, base main, head equal to the one Jay
saw) and a fresh compare that says the PR is behind. One press per ticket at a time. Audit: security events
`pr.update_branch` (request, then accepted or refused) and a ticket note; no status, review or gate is written. Broker
shadow verb: not added (broker.py is a D-007 rail, Jay's call).

**One GitHub write, off by default (CC-025, ADR 0007).** ccd can run `gh pr merge` for a reviewed, low-risk
Command Center PR. It needs all of: `auto_merge: true` in `config.json` (default `false`), registry merge policy
`low-risk` (only `commandcenter`), and no file `~/command-center/state/auto-merge.stop` (the kill switch, checked
immediately before every merge; `touch` it to stop at once, delete it to resume). `ccd/merge_policy.py` decides:
a small ticket (and its user check at the reviewed head when its route has one), a PR based on `main` whose
`ci/backend` and `ci/web` checks both report SUCCESS at its head (no checks at all is a hold, CC-080), and
only added or modified `server/tests/**/*.py`, `web/app/tests/**/*.ts(x)`, `docs/**/*.md` and `README.md` files, at most
10 files and 300 lines, never `server/ccd/**`, `scripts/**`, `launcher/**`, `.github/**`, `web/app/src/**`,
lockfiles, manifests, `plans/**`, `docs/SECURITY.md`, `docs/adr/**`, any dot-folder or dot-file at any depth (`.claude/`, `.mcp.json`, `.codex/`), `__pycache__`, or `AGENTS.md`, `AGENTS.override.md`, `AGENT.md`, `CLAUDE.md`, `CLAUDE.local.md`, `GEMINI.md`, `SKILL.md` anywhere.
The command is `gh pr merge N --repo <registry repo> --merge --match-head-commit <reviewed head>`: never `--admin`,
`--auto`, `--squash` or `--delete-branch`, and GitHub refuses it if the head changed. ccd uses the `gh` login of the
user it runs as; no token is read, stored or logged by ccd. Everything else (and any failure) opens a merge gate for
Jay. Audit: security events `merge.policy` (state at startup) and `merge.auto` (each merge, hold or failure), ticket
events `pipeline.auto_merged / auto_merge_held / auto_merge_failed` (actor `system:auto-merge`). Agents never merge without Jay's own "merge it" for that PR and head.

How strong that is, plainly: agents run as the same user as Jay, so they can write `config.json` and the state
folder, and their `gh` is logged in as Jay. "Agents never merge without Jay's merge it" and "Jay switches it on" are written rules plus
review, not technical blocks; ccd reads `auto_merge` only at start, so a config edit does nothing until ccd is
restarted. The reviewer's "fresh review" is self-reported: ccd checks the recorded APPROVE, its session name and
the exact head, not who really read the diff. Details and the missing separation (a second GitHub identity or
branch protection): ADR 0007. CC-080 keeps `auto_merge` off until it also detects a PR retargeted after approval.

**Automatic release, slice 1: a dry run that only records (CC-081, ADR 0011 proposed).** `ccd/autorelease.py`
records, for GYST and Command Center only (a constant, `ALLOWED`), what each weekly release window would ship (the
emailed CC-078 manifest), whether it would be eligible and why not. It records nothing about what was deployed. It
deploys, restarts, approves, rolls back and changes no gate or ticket status, whatever the config says: the release
stays Jay's Go Live press. Switches: `auto_release` in `config.json`, read at start, default `"off"`; only the exact
string `"dry_run"` turns it on, and `"on"`, `true` or anything else reads as off (logged). While
`~/command-center/state/auto-release.stop` exists, or a stat of it fails with anything but "no such file", it writes
nothing, and the stop file is checked again once each write lock is held, and once more right after the write, before it
commits (the row is undone if the file appeared), so a file created during a write still stops it. It records no deploy
outcome (slice 2). It runs no command and no git, and it checks no commit: the release target and the check that the shipped
range carries only manifest tickets come with slice 2, once the digest carries a sha (question 255). What it reads: the CC-078 digest ledger, CC-063's `~/command-center/deploys/<project>/releases.jsonl`
and `rehearsals.jsonl` (opened non-blocking, regular files only; the last 256 KB, read back further for a newest row longer than that: a newest row that is not the only row is read up to 1,310,718 bytes (LOG_MAX + ROW_MAX - 2 bytes of row, rows past it yield none); a newest row that is the only row in the file is read up to 1,310,719 bytes (the whole file, LOG_MAX + ROW_MAX - 1); reads are at most LOG_MAX + ROW_MAX (1,310,720 bytes) in total,
and split into rows on newline only (CC-146), so a U+2028 inside a row never cuts it; no healthy release recorded is a blocker, never
healthy), the policy profile's `capabilities` and the tickets' deploy records. What it writes: the kv ledger
`auto_release:<project>` in `ccd.db` and append-only ticket events `release.dry_run` (actor `system:auto-release`,
at most one per ticket, window and phase, only on that project's tickets) in tasks.db, with no Slack post,
notification or daemon event. Both hold ticket keys, fixed reason phrases and timestamps only: ticket titles are never read, who deployed is not copied, and a
manifest key not shaped like the project's own is counted, never stored. All of it runs in a worker thread on its
own SQLite connections (2 s busy timeout), and the loop waits at most 30 s for it. A failed or inconclusive release
holds the project in the ledger; deleting or appending to the agent-writable logs does not clear it, and this slice
has no clear at all (Jay's clear is slice 3). As with auto-merge, agents run as the same user and could edit
`config.json`, the stop file or the ledger: these are written rules plus review, which is acceptable only because
nothing here can act. Runbook: `docs/runbooks/auto-release.md`.

## P4B additions

**Served UI.** `GET /` and `/assets/*` serve `web/app/dist` without a token
(public code, no data), with `Content-Security-Policy: default-src 'self';
script-src 'self'; connect-src 'self' ws://127.0.0.1:<port> …; frame-ancestors
'none'`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`. Non-GET to a UI
path is 405. Host checks still apply. Every `/api/*` path except health still
needs the token.

**Token in the browser.** Pasted once; held in memory and `sessionStorage`
(or `localStorage` if "remember" is ticked) for the 127.0.0.1:7777 origin only.
Sent as a header for REST and as a WebSocket subprotocol — never a URL. The
same-origin policy keeps other sites from reading it; the CSP blocks injected
scripts.

**tasks.db** (`~/command-center/data/`, 0700 dir): Jay's ticket titles,
descriptions, notes and the audit trail. Product data: never pruned, not
secrets. Do not paste credentials or licensed property data into tickets; there
is no redactor on ticket text.

**Attribution limit.** Agents run as the same Unix user and can read the token,
so `X-CCD-Actor` is self-asserted: it keeps honest agents' writes from being
filed under Jay; it is not authentication. Since PR 7 every write is also
recorded with how far its actor is proven (below), but nothing is refused yet.
CC-073 adds one actor-based refusal: `POST /api/tasks/{key}/links` refuses a `kind: pr` add or remove
from any actor but `jay` and `agent:coordinator`. It stops an agent that names itself; it cannot stop one that omits the
header (recorded as jay) or claims `agent:coordinator`. Only required actor tokens (Phase 2) close that. A refusal changes no
ticket data, but the global request audit still records the refused request.

CC-234 (CC-225, PR A) refuses more, still on the self-asserted header. On the agent-seat steps (`handoff`, `role`,
`verify`, `plan`, `evidence`, `finding`, `review`, `plan-review`, `user-check`) a request with no `X-CCD-Actor` is not
Jay: it is refused 403 unless it carries Developer Unlock, and nothing is recorded as him (no ticket row, no usage row).
`handoff`, `role` and `verify` are accepted only under the writer's own seat session (the one its `role` step recorded),
a lead's session never becomes another seat, and a code review or security pass bars every other seat's session,
past seats included. Every other route keeps today's default (a missing header is jay) until Phase 2 actor tokens. An
agent that claims another seat's actor name, and then that seat's session, is still not stopped: that needs the tokens.

**Read-only by design.** The import preview reads files and cached GitHub data
on its own read-only SQLite connection; there is no apply endpoint. herdr's
allowlist gained only `workspace.focus` and `tab.focus`.

**Host data.** Top processes expose pid, `comm` and RSS — never command lines.


## P4B revision: Development and Console

**`GET /api/development`** joins data ccd already has — tickets, the cached
GitHub poll and local branch names — and adds no new reach. The one new
subprocess is `git log --format=%S --branches --not <default>` per repo per
`git_seconds`, read-only, in the repos already configured. Branch names and
commit counts are metadata, not content: no diff, no commit message, no file
ever leaves ccd through this route.

**The Console's Claude tab** uses the existing `GET /api/agents/{id}/tail`:
redacted, capped at 200 lines, fetched on demand, never stored. It polls only
while the page is on screen and `document.visibilityState` is `visible`, so a
forgotten tab stops reading a pane. Typing into a blocked agent is the same
guarded one-line action as before.

**The Console's shells are not implemented.** An interactive PTY is the one
change that would turn a leaked ccd token from "read operational metadata" into
"run commands as jay", so it is designed in
[ADR 0004](adr/0004-console-and-real-terminals.md) and waits for Jay rather than
shipping quietly with the UI. When it is built it must keep every rule here:
loopback only, the SSH tunnel, the same `Guard` (Host, Origin, token as a
WebSocket subprotocol, never in a URL or a log), session names derived from the
config rather than client-supplied paths, bounded output buffers with a dropped
client rather than a stalled PTY, and audit rows for session open/close/attach
only — never keystrokes, command lines or output, which can contain secrets.

No new listener, no port, no herdr socket bridge, and no allowlist of commands
Jay may type in his own shell: the terminal is Jay's shell. UI buttons outside a
terminal stay under the existing safe-action rules.


## Workspace, files and Developer Unlock (go-live)

Two credentials, two powers:

| Credential | Where | Allows |
|---|---|---|
| ccd token | `~/.config/command-center/ccd.token` (0600) | everything that reads, plus ticket metadata and the guarded herdr actions |
| developer token | `~/.config/command-center/developer.token` (0600, created on first start, must differ from the ccd token) | **also** saving and uploading repository files, adding and removing attachments |

The browser sends the developer token once to `POST /api/developer/unlock` and
gets a random session id. The token itself is never stored. **Once per app
session (control room, spec §27):** the session id is kept in the tab's
`sessionStorage` (so a reload does not ask again) and handed to Command Center's
own other windows — pop-out terminals and rooms, a second Workspace window — over
a same-origin `BroadcastChannel`; never a URL or the page. A plain unlock ends on
LOCK (in any window: every window locks), when the browser session ends, 2 h idle
or 8 h total. Five wrong developer tokens at unlock and handoff in five minutes
lock both for five minutes; both need the ccd token. Write routes answer 403 to
the ccd token alone. The ccd token reaches a pop-out window the same way when the
browser does not copy `sessionStorage` into it.

**Developer Unlock that lasts (contract §6, Jay 2026-11-14).** Unlock asked too often, so:

- **It survives a ccd restart.** Sessions are saved to `~/command-center/data/developer-sessions.json` (0600, written
  atomically). For each session the file holds an HMAC-SHA256 of its id keyed with the developer token, its kind,
  three times (made, last used, last proved) and a device label. **Never the session id, never the developer token.**
  The file also carries an HMAC of a fixed string under the same key, so a file written under another
  `developer.token` is ignored whole: changing `developer.token` ends every session. Consequences: reading the file
  gives no session (it holds no id, and the HMAC cannot be reversed); writing an entry into it without the token
  matches no id; the limits come from the kind in code, never from the file; and each row carries an HMAC over its
  kind, times, id and label, so an edited row (say, a plain session turned into a remembered one) is dropped. A time
  in the future is dropped too, and if the server clock goes backwards the sessions it would stretch end. A file another user can read or that
  another uid owns is ignored and replaced on the next save. "Last used" reaches the disk at most once a minute;
  unlock, lock, lock-all and expiry are written at once. If the file cannot be written, sessions keep working from
  memory and simply do not survive the next restart. Wrong-token counts stay in memory (a restart clears them;
  only jay can restart ccd).
- **"Remember this device"** (`remember: true` at unlock): 30 days, no idle limit. The browser is to keep that
  session id in `localStorage` (the unlock-dialog checkbox, the Settings device list and the re-entry prompt are the
  web side's part of contract §6 and land after this server change) instead of `sessionStorage` so it outlives the tab; anything running in Command Center's own
  origin could read either, so the defences against script injection (CSP, no third-party script, sanitised
  rendering) are what protect it, as they protect the ccd token beside it. Plain and SSH sessions keep their limits
  above.
- **The terminal and file writes keep short limits.** A remembered session older than 8 hours since the token was
  last typed can still approve and answer, but the live terminal (`WS /api/pty/*`), typing a free-text prompt into a Claude pane
  (`/api/action/prompt`, which can make that agent run anything; `/api/task-room/ask`, which asks the project lead to start a task session) and every file write
  (`/api/files/save|upload|mkdir|rename|duplicate|remove`, `/api/scm/*`) refuse it: 403 `{reenter: true}`, and an
  open terminal closes with code 4412. Typing the token again (`POST /api/developer/unlock` with the same
  `X-CCD-Developer`) re-proves that session in place for another 8 hours. The page sends `reprove: true` for this, so a session locked
  or replaced in another window a moment earlier is refused (409) instead of becoming a new 30-day one. Plain sessions (8 h) and SSH sign-in
  (12 h, proved by Jay's SSH key) are unaffected. So a stolen remembered id can do what Jay's clicks do for up to a
  month, but cannot open a shell, prompt an agent or change code past one working day, and Jay can end it at once with:
- **Lock all devices** (`POST /api/developer/lock-all`, Settings): every session on every device ends, with every
  unredeemed sign-in code, in memory and on disk. It needs a live Developer session, so the ccd token alone (which
  processes running as jay can read) cannot lock Jay out. Settings lists the devices holding a session
  (`GET /api/developer/devices`: label, kind, created, last used, expiry; never an id). LOCK ends just this one.

What the file does not defend against: a process running as jay can put back an older copy of it, which would
bring back sessions that Lock all ended. Such a process can also read `developer.token` itself, so the file adds no
new power; the unlock defends against clicks that do not come from Jay, not against code already running as jay
with the token in reach.

Why the unlock stays at all: on this server the ccd token is readable by every process running as jay, agents
included. Developer Unlock is the one proof that a click came from Jay at a screen and not from an agent approving
its own work, so it is made to last, not removed.

**SSH sign-in (control room).** Typing two tokens was the friction; an SSH key login is the stronger
proof and CommandCenter.exe already makes one for its tunnel. Over it the launcher runs the fixed helper
`scripts/cc-session`, which — as jay, the only user who can read `developer.token` — calls
`POST /api/developer/handoff` (ccd token + developer token). ccd mints a Developer session that lasts the
working day (12 h, no shorter idle limit) and a **one-time code, valid 120 s**. The launcher opens
`#/?signin=<code>` (a URL fragment: never sent to any server); the page strips it at once and trades it at
`POST /api/developer/redeem` — the one `/api` route that takes no ccd token, still behind the Host and
Origin checks, JSON-only — for the ccd token and the session. Wrong or reused codes are refused and not counted: a code is 256 random
bits, good once for 120 s, and counting tokenless guesses would let any local user lock Jay out. ccd logs that a code was issued, never the code.
A page cannot mint a code: minting needs both tokens, which only a process running as jay can read.
`commandcenter://unlock` (any web page can open it) can only make the launcher open Command Center's own
address with a fresh code, which only Command Center's own origin can read.

**What reaches a Claude pane.** Typing into Claude stays a Developer action:
`POST /api/action/prompt` (DEVELOPER), `POST /api/task-room/ask` (DEVELOPER; it asks the project lead to start a task session and never names a pane), the terminals (DEVELOPER), and Jay's
answers to Claude's questions — `POST /api/tasks/{key}/answers` needs `jay`
**and** Developer Unlock, and only ever goes to the ticket's EXISTING task
session (named after the key, e.g. `sv-071`, via herdr `agent.prompt` on an
idle pane); nothing is started when none runs. A pipeline step Jay takes
(rework, re-plan, approve a plan or a live deploy) tells that session what he
decided only when Developer Unlock is active. The one agent-initiated delivery
is a worktree handover WITH a checkpoint (`writer` step, spec §20): one fixed
sentence telling the task session to read the checkpoint with
`pipeline_cli work <KEY>` — the checkpoint's free text is never typed into
Claude. A task session is only ever a live Claude whose herdr name or label is
the key (never a terminal title), and never a pane that resolves as a
coordinator. When a ticket closes through a pipeline step, or by Jay with
Developer Unlock, its task terminals close and its task session is asked to
`/exit` once it is idle (checked for up to 10 minutes; a still-busy one is left
running and reported). A close by a plain edit with the ccd token alone stops
nothing: it records that the sessions were left running.

**Approvals from Slack (Jay, 2026-11-16): the one approval without Developer Unlock.** A reply in Jay's Slack DM
(`ccd/notify.py`, `Daemon.slack_confirm`) is proven by his Slack member ID (and the workspace, when `team_id` is set),
not by a click at a screen. It closes a plan gate always; a blocker or a UI review with `replyScope`
`answers_low_risk` or `all`; and only with `all`, a merge (`Daemon.slack_merge`: the Merge button's own checks, for
the one head the DM showed) and a live deploy. A Slack deploy takes two replies: the approval only asks the agent for
a plan (`pipeline.deploy_plan`, shown whole in the DM), and `deployed --result pass` is refused until Jay's
"deploy" reply on that plan's digest is recorded (`pipeline.deploy_go`, which also holds to the release window). Only
the words "merge" and "deploy" merge or deploy; a casual "ok" does neither. The scope changes only in CommandCenter with Developer Unlock, so a stolen
Slack login cannot widen it; the daemon checks the gate list, the scope and client projects again whatever the
notifier did. A plan is approved only as the DM showed it: its digest (`pipeline.plan_digest`) is checked by the
notifier and again inside the transaction that closes the gate. Jay accepted the risk (2026-11-16): with `all`, a
stolen Slack login can merge reviewed PRs and deploy a plan the agent prepared. Runbook:
docs/runbooks/slack-and-ntfy.md.

**Files to Slack (Jay, 2026-11-17).** A lead's Messages files are uploaded to Slack only for projects Jay switches on
(`slackFiles`, Developer Unlock); everywhere else Slack gets each file's name and size. SamVision (licensed WRREB data),
the CTO (cross-project) and client projects are never uploaded: `notify.NO_SLACK_FILES` and `client_projects`, fixed
in code, refused when the setting is saved and checked again on every send. SamVision and the CTO show a count of files,
never their names. Only a file the lead itself sent in that conversation is read, and a text file that `redact()`
would change is not uploaded. The upload sends the file's bytes to the signed URL Slack returns (only an https
`*.slack.com` host, no token) and needs the bot scope `files:write`.

**What a Slack failure may record (CC-106).** A failed Slack or Socket Mode call is written to `lastError`, the
`notify.failed` event, `GET /api/notify` and `ccd.log` as a line ccd chose, never as the error's own text: that text
can carry Slack's one-time connection URL, a signed upload path, a server file path or the words of a message. Another
exception is recorded as a name from a fixed table of the classes Slack, websockets, urllib/http, ssl, sockets and json raise (`notify.class_name`; any other class is "unexpected error", never its own name) and, when there is one, a number from a fixed place (the refusal's HTTP status,
the close code, errno). Slack's own `error` code is shown only when it is in `notify.SLACK_CODES`, else "unknown error".
`SlackWeb` turns every failure into a `SlackError` worded by ccd, with its cause suppressed; the socket's own library
logger is replaced by one that drops its records; `Retry-After` is read as a number held to 0 to 30 seconds. A test reads
the source of `notify.py`, `releasemail.py` and `milestone_cli.py` only: in them `_fail`'s second argument must be the
caught exception or a listed fixed line, and a `SlackError` message may interpolate only a method, an HTTP code, a
class, a file or a channel name. It does not see an alias made in another module, a new module, a nested function or
lambda, or a shadowed name. Known gap, own ticket: five replies in Jay's Slack thread (to a question sent back, an
unblock, an approval, a deploy confirmation and a message to the lead) still quote the exception's own words.

**Worktree removal (CC-024).** ccd deletes a directory on its own in exactly one
case: a DONE ticket's recorded worktree, at the end of ccd's git poll, and only when
every check holds (`ccd/worktree_cleanup.py`): the path is strictly inside
`/srv/server/worktrees/` or `<project root>/.claude/worktrees/` with no symlink
below those folders; git lists it as a linked worktree of the ticket's repo
(not the main checkout, not locked) with the ticket's own branch checked out (so
Claude Code's `agent-*` worktrees never match); `git status` is empty; no commit is
missing from the remotes ccd last saw (it never fetches, so a stale ref only keeps
more); no other worktree is nested inside it; one walk of the whole tree (symlinks not
followed, at most 200,000 folders, about 0.1 s for a 60,000-entry tree) finds no entry named
`.git` (folder, gitfile or symlink, in any tracked, untracked or ignored folder, however
empty its parent) and no folder shaped like a bare repository: git shows nothing inside
those and `worktree remove` would delete them; no tracked file is hidden from
`git status` (skip-worktree, assume-unchanged); no merge, rebase, cherry-pick, revert or
bisect is in progress; no commit is held only by the worktree's own HEAD reflog or
`refs/worktree/*` (both are deleted with it; commits that a branch reflog also names,
such as an amend or reset on the branch, do not count); every quick check is repeated
right before the removal, after the walk; herdr is connected and no pane and no process
has its working directory
inside it. The only command is `git -C <repo> worktree remove <path>`: no
`--force`, no `rm`, the branch is never deleted. Ignored files (node_modules, .venv,
local copies of secrets) go with the directory; the branch and its pushed commits
stay, so `git worktree add <path> <branch>` brings the work back. Any failed check
keeps the worktree and records `pipeline.worktree_kept` once per reason. No route,
no browser input and no agent can start it or name a path; the path is the one a
pipeline `start` recorded. Kill switch: `"worktree_cleanup": false` in config.json.

*Known limits of the removal.* (1) After a removal, a commit dropped by an amend or reset on
the branch survives only in the branch's reflog, until that reflog expires or the branch is
deleted; it is not on any remote. (2) A commit held only by a `refs/worktree/*` ref's reflog
(a contrived setup; the ref itself is checked) is not seen. (3) A squash or fixup rebase leaves
interim commits only in HEAD's reflog, so that worktree is kept: the safe direction. (4) The
herdr pane list is read once before the checks; a pane opened afterwards is caught only
through the `/proc` working-directory check. (5) Processes of other users cannot be read.
(6) Ignored files with real content (local databases, secret copies) go with the directory:
Jay's decision.

The night shift adds fixed messages to the **coordinator's** pane, all through herdr `agent.prompt` and never
into a pane that waits on a prompt (ADR 0006). Jay's presses need `jay` **and** Developer Unlock: Night shift
(the `/night-shift` rules), End night shift (one stop-safely sentence, no Esc) and Go Live (a message to PREPARE a
deploy, which authorizes no deploy: Jay confirms it himself in that pane). The one automatic sender is the
**supervisor** (`nightshift.py`, `Daemon.night_loop`): while a night shift Jay started runs, it types one fixed
reminder into an idle coordinator, at most every 10 minutes, counted only once delivered. herdr "idle" only
means ready for input, and `agent.prompt` pastes and presses Enter, so before each reminder ccd reads the pane's
text (not stored or logged) and skips the reminder, uncounted, unless Claude's prompt line is plainly empty or
shows its placeholder; a screen it cannot parse is skipped. This is a best-effort check on screen text: a draft
it misreads, or typed between the read and the paste, can still be submitted. The hard limits bound that risk:
it stops after 6 reminders in a shift, after the morning cutoff (07:00 local by default), when the report says
complete, or after 3 reminders with no ticket or report change. The reminder text is a constant; no report or
ticket text is ever typed. (Go Live, End night shift and the other buttons are Jay's own presses and do not
make this check.)

**What a Go Live approval is.** A live-deploy gate that Go Live confirms is a full approval in the pipeline:
afterwards any agent may record `deployed --env live` for that ticket. That the deploy waits for Jay's
confirmation in the coordinator's pane is enforced only by the message text, not by ccd. The record is marked
(`approvedBy: "jay:go-live"`, event "approved for a prepared deploy (Jay confirms in the pane)") and Go Live
approves only the tickets listed in the confirm box that are still open. The per-ticket **Approve live deploy**
button (and WorkPanel's) is the same: a real live-deploy approval, marked `approvedBy: "jay:gate"` with the same event
text, and the message typed into the task session (`daemon.GATE_DEPLOY_TEMPLATE`) asks Claude to PREPARE the deploy and
wait for Jay to confirm in the pane. That wait rests on the message text only; `deployed` checks just `approvedAt`.

*The Go Live record covers what the board knows.* (a) A merge that lands between opening the confirm box and pressing is covered, because the release must carry it; it went through the normal rules before the press. (b) The set is capped at 5000 entries; turning the policy off clears the way for Go Live. (c) If the press's ID cannot be stored, the press is refused unless the switch reads as confirmed off (read, off, nothing invalid); an unreadable or invalid switch is treated as On for this. (d) A ticket Jay pulled in Slack is kept out of the automatic record: the press stores the pulls it saw, the record checks the pulls again at the end and before each ticket, and a pull list that cannot be read, or an older press record without one, records nothing for that run. If the pulls become unreadable part-way through the records, what was already recorded stays and the rest is not recorded; the notice lists only those. A process of that user can change or forge the switch's records; the owner accepted that risk.

**Roots.** The explorer, editor and uploads reach only a registered project's
`root` in `ccd/registry.py`. The browser sends a project key and a relative
path, never a root. Every path is refused if it holds NUL, control characters,
a backslash, an absolute path, `..`, or a percent-encoded `.`/`..`/separator;
symlinks are resolved and anything whose real path leaves the root is refused.
`.git` is hidden and unwritable at any depth.

**Protected files** (listed with a lock, never read, downloaded, saved or
uploaded; checked on the requested path and again on the resolved path;
case-insensitive). The exact lists live in `ccd/files.py`:

- directories `.git .ssh .gnupg .aws .azure .kube .docker .password-store`
- dotenv files and every variant of them, except the `.example`, `.sample`,
  `.template` and `.dist` variants
- private-key names (`id_rsa`, `id_dsa`, `id_ecdsa`, `id_ed25519`), netrc,
  npmrc, pypirc, git-credentials, pgpass, htpasswd, `credentials`,
  `credentials.json`, `token`, `token.txt`, `secrets.{json,yaml,yml,toml}`
- extensions `.pem .key .p12 .pfx .jks .keystore .kdbx .gpg .asc .token`

**Writes.** Saves are atomic (temp file in the same folder, fsync, rename), keep
the file's mode, refuse symlinks and non-UTF-8/NUL files, and refuse if the
file's SHA-256 changed since it was opened (409). Uploads are raw
`application/octet-stream` (still a CORS-preflighted type), capped at
`upload_max_mb` (default 50), and never overwrite silently: the default fails
on a clash, `rename` and the default place the file with a hard link that
cannot clobber, and `replace` must be chosen explicitly.

**Attachments** live in `~/.local/share/command-center/attachments/` (0700),
named by a random 128-bit id; the original name is display metadata in
`~/command-center/data/attachments.db`. They never enter a repository. Downloads
are always `application/octet-stream`, `Content-Disposition: attachment`,
`CSP: default-src 'none'; sandbox`, so HTML/SVG are saved, never rendered.
The ticket audit trail records `attachment_added` / `attachment_removed` with
name and size only, never contents.

**Terminals (ADR 0004 phase 3).** `WS /api/pty/{name}` needs the ccd token
(subprotocol `ccd-token.<t>`), a Developer Unlock session (subprotocol
`ccd-dev.<id>`), a Host of `127.0.0.1:7777`/`localhost:7777` and an Origin that
is present and the same. Names are `repo:<PREFIX>` (cwd = the registry root),
`codex:<PREFIX>` (Codex if installed, else a shell saying so; same cwd),
`repo:<KEY>` / `codex:<KEY>` (a Task Room: cwd = that ticket's recorded worktree
only when it is a known git worktree of the project or inside its root, else the
root), `claude:<PREFIX>` / `claude:<KEY>` (the herdr attach client for the
existing coordinator / task session) or `server` (cwd = `$HOME`). Names are
matched against fixed patterns; nothing from the browser becomes a path. Each is one
login shell as jay in its own process group, started with a reduced
environment (PATH, LANG, LC_ALL, TZ, HOME, USER, SHELL, TERM) and with every
inherited descriptor above 2 closed, so no ccd socket, database or other
terminal leaks in. Output is a 256 KiB ring plus bounded per-viewer queues; a
viewer that falls behind is dropped, never the shell. A browser leaving only
detaches; CLOSE SESSION signals that one process group (HUP, then KILL), an
unattached shell ends after 12 h, and all end when ccd stops. Each shell runs
in its own transient systemd user scope (`cc-pty-<name>-<id>`), outside ccd's
cgroup, so a build in a terminal neither shares ccd's 256 MB MemoryMax nor can
get ccd OOM-killed. ccd's unit sets `NoNewPrivileges=yes`, which the shells
inherit: `sudo` cannot work in a Command Center terminal — by design, there is
no privilege escalation from the browser. Use an SSH session for sudo. Locking Developer
Mode closes open terminal views within seconds. The audit trail records
created / attached / detached / closed / expired with the session name and
viewer count — never input, output or commands.

**PTY session lifecycle.** Every way a session ends also stops that session's
own `cc-pty-*` systemd scope (never any other unit), so background and `nohup`
jobs started in a terminal do not outlive it.

| Event | Process | Scope |
| --- | --- | --- |
| Shell exits by itself (`exit`, Ctrl+D) | already gone | stopped at once |
| Browser disconnects / DETACH | keeps running | untouched |
| CLOSE SESSION | HUP to its group, KILL after 2 s | stopped |
| Idle expiry (unattached 12 h) | same as CLOSE SESSION | stopped |
| ccd stops | every session closed as CLOSE SESSION | stopped |
| `claude:` attach, nobody viewing for 60 s (counted from the last detach) | attach client closed; Claude and its herdr pane live on | stopped |
| Open while that session is closing | waits for it to end, then starts a fresh one | old one stopped |

**Source control** (`/api/scm/*`) runs plain git in a registered root with no
pager, prompt or editor and a timeout. Paths are single files (a folder is
refused, so a folder pathspec cannot reach protected files), passed after `--`
as `:(literal)` pathspecs. Stage all stages only the non-protected paths that
status lists — never `git add -A`. A commit needs the exact staged file list
the browser showed. There is no push, pull, fetch, reset, rebase, force or
hook bypass; repository hooks run as they would in a shell.

**Search** runs ripgrep when installed; otherwise a Python fallback does
fixed-string search only (a user regex is never run in-process, where
backtracking could stall ccd), bounded per file, per line, in hits and time.

**Writes are descriptor-relative.** After validation, every write walks the
resolved path from the root with `O_NOFOLLOW|O_DIRECTORY` and acts on the final
name through that directory descriptor, so a folder swapped for a symlink after
the check cannot redirect it (closes the L1 finding). New names are placed with
`link()`, which cannot clobber. Rename and folder delete check-then-act under
ccd's write lock: atomic against other ccd requests, not against an agent
editing the same tree at that instant.


## v2 Phase 1: policy files (D-007, D-008)

`policy/` holds the Project Operating Profiles and Jay's decisions. They grant nothing yet: `[target]` is read by
the shadow-mode engine only, and `[enforced]` must equal the registry. Who may change them: Jay. Controls today are
review plus visibility, not a technical block (agents still run as the same user): `policy/**` can never
auto-merge (merge_policy DENY), each load records every file's SHA-256 and a combined fingerprint as the
security event `policy.loaded`, and a broken, missing or drifting file raises the `policy:problems` alert. A
profile that fails validation is unusable (`Policy.profile()` returns None) and the engine will treat it as the
most restrictive policy. `GET /api/profiles` is token-gated and read-only; there is no write route.

## Worker node tokens (v2 Phase 1)

A worker node (e.g. the laptop) enrols with ccd's bearer token and receives its own node token once; ccd stores only
the token's SHA-256 and compares in constant time. A node is unusable until Jay approves it (Jay AND Developer
Unlock); a revoked node's token never works again and its name is never reused. The node token proves which node is
calling `POST /api/workers/heartbeat`; on its own it grants nothing else yet (but see below). Jobs and per-job tokens come in Phase 2.

**What a node really holds today.** Enrol and heartbeat both also need ccd's bearer token (every `/api` route
does), so an enrolled machine keeps ccd's token as well as its node token. ccd's token reads and steers everything
short of Developer Unlock and can claim any `X-CCD-Actor`, so only enrol machines that already hold it (Jay's own
laptop). Per-actor tokens (PR 7) and a heartbeat that needs only the node token are the fix.

**Approving the right machine.** Each node has a fingerprint (`abcd-ef01`, the start of its token's SHA-256). The
enrol response returns it for the node to print; Settings → Workers shows it with who enrolled the node and when.
Approve only when the two match: that check is the real guard. Enrol refuses an `agent:*` actor, but
`X-CCD-Actor` is self-asserted until PR 7, so that only stops an agent that names itself honestly. At most 10 nodes
can wait for approval. Anyone holding ccd's token can enrol a name first and so use it up for good (revoking is
final); that is within the boundary above, where ccd's token is already full power.

## Onboarding groundwork (D-024 proposed; off by default)

Jay (2026-10-23) allowed policy-independent groundwork behind a disabled flag and nothing more: no permission
granted, no agent started, no proposed policy enforced. `ccd/onboarding.py` and tasks.db v10 hold it.

- **Off unless `config.json` says `"onboarding_groundwork": true`** (the literal `true`, read at start). Off, every
  `/api/onboarding` route answers 404 before looking at anything else, nothing goes to the activity log, and the
  only difference from before is migration 10's empty tables (a refused write is still an audit row, like any write).
- **Records, not power.** An agent record is `registered` or `retired`; the schema has no active state, no grant
  table and no credential column. Registering issues no actor token and starts no session. Requested permissions are
  stored for review and checked against each permission's hard ceiling (`repo.merge`, `data.prod`, `infra.*`,
  `prod.browser_write` can never be more than `deny`); nothing reads them to allow anything.
- **Who writes.** Every write needs Jay AND Developer Unlock (daemon), any non-`jay` actor is refused (module), and
  the schema CHECKs `created_by`, `retired_by` and every event's actor to be `jay`. Because `X-CCD-Actor` is still
  self-asserted, Developer Unlock is the real check, as for WorkerNode approval.
- **No secrets.** A draft whose keys or values look like a token, key, password or credential URL is refused whole:
  nothing is stored, not even a scrubbed copy, and the error names only where it was found.
- **History.** Registrations, configuration versions, drafts and events are never deleted (triggers); a retired ID
  is never reused; a closed draft is final; each record lands with its event in one transaction; each HTTP write is
  also in the audit trail (body hash and keys only).
- **Budgets in shadow.** `GET /api/onboarding/budgets` reports where a D-033 hold would apply. It stops nothing.
  Missing data never makes spend look smaller: a reply with no known price counts at the highest listed price,
  usage tied to no project counts toward the company budget, and with no fresh meter reading for 15 minutes spend
  is Unknown and a scope at 80 % of its limit or more would hold. Each gap is named in `dataAlerts`.
- **Migration 10 and its way back.** v10 only adds four empty tables. `python -m ccd.migration_safety drill` proves
  on a copy that existing rows, indexes, triggers and the audit chain are unchanged, that an older ccd refuses the
  file, and that the rollback and the backup both return a file an older ccd opens. The rollback (ccd stopped) takes
  a backup first and refuses, changing nothing, while any onboarding table holds a row, so history is never
  dropped; after that point the way back is rolling forward, or the backup taken before the upgrade
  (`docs/runbooks/tasks-db-v10-rollback.md`). A drill report made with `--redact` names no path, host or user and
  never holds row contents; `--clean` deletes the copies of the data after the run.

## Lead reset alerts (CC-077; off by default)

`lead_reset_alerts` (config, read at start). ccd saves that a project lead's `/clear` is due and tells Jay; with
`lead_auto_reset` off (the default) it types and sends **nothing** into a pane, adds no herdr method
(`ALLOWED_METHODS` unchanged) and no route. The only pane access is `agent.read` of the lead's last 40 lines, answered
with one yes or no (empty input line). With `lead_auto_reset` on, see "Lead auto reset" below. To measure the
lead's context ccd reads the tail (last 256 KiB) of `~/.claude/projects/<folder>/<session id>.jsonl` for **integers**
(token counts) and stats that file and `<session id>/subagents/*.jsonl` for modification times. The session id must
be a UUID; every folder on the way and the file are opened with `O_NOFOLLOW`, so a symlink is refused (a symlinked
subagents folder counts as "running", never followed). No transcript or pane text is logged, stored, saved in an
event, served by the API, sent to Slack or typed into a pane. Saved records: ticket events `lead.reset_due`,
`_blocked`, `_superseded`, `_cleared` (guard names, session id, token count) and `ccd.db` kv `leadreset:*`.

## Lead auto reset (CC-070; off by default)

`lead_auto_reset` (config, read at start, only JSON `true` counts) acts only together with `lead_reset_alerts`; either
off leaves CC-077 alert-only. This is the one place ccd types into a lead's pane on its own, so the rule changes from
"ccd types nothing" to this, and only this:

- **What is sent.** Fixed texts through the existing `pane.send_text` and `pane.send_keys` (already allowed;
  `ALLOWED_METHODS` unchanged): `/clear` without Enter, Backspace, Enter, and one constant opener built from the
  registry name. No ticket, screen or transcript text is typed, logged, stored, saved in an event, served by the API,
  sent to Slack or put in Needs Jay text. Events are daemon `lead.reset` events with `data.kind` `sent`,
  `backspaced`, `aborted` or `unconfirmed`; each keystroke call is one broker `pane.input` row.
- **Enter only on proof.** After typing, ccd reads the box back (`agent.read` with `strip_ansi: false`, the only
  change to that call) and presses Enter only when the box holds exactly `/clear`, the cursor is after it and the
  slash menu highlights `/clear`. A draft, a multi-line draft, a cursor inside the text or an unreadable screen means
  no Enter. Backspace removes six characters only when the box is exactly `/clear`; Jay's characters are never
  deleted, and a leftover he owns raises one Needs Jay item.
- **Once.** At most one `/clear` per lead session id: the marker `leadreset:sent:<project>` is written before the
  keystroke, so a restart or a second tick cannot send another. No automatic retry, whatever happened to the
  keystroke (CC-070 review 5): after a backspaced or aborted `/clear` the Needs Jay item says ccd did not clear it and
  will not type again, and Jay types `/clear` himself.
- **Guards, re-run under the locks.** On a fresh resync, with `LeadReset.lock` and then the lead's pane lock held, ccd
  re-runs CC-077's guards (lead idle and quiet, empty input, no Messages waiting, no seat running, no recent
  transcript) and checks the session and pane against the due record. Pause, night shift, the flags, Messages and the
  session are checked again before `/clear`, before each Enter and before the opener.
- **One lock per pane.** All ten ccd pane senders (night shift, work mode, End night, answers, prompts, task room,
  key presses, coordinator messages, dispatch, Messages nudges) take it. While a reset holds a pane, Jay's presses get
  409 "lead reset in progress" before any audit event or broker row; automatic senders skip that tick uncounted.
- **Bounded.** The reset ends within about 70 seconds (the 60 second limit plus the 10 second cleanup limit); a hung herdr call cannot hold the pane.

*Known gaps.* (1) ccd does not check what runs under the lead (a background Codex or Claude process that writes no
transcript): Jay's choice, 2026-12-20. (2) Senders outside ccd (herdr agent prompts from other sessions, peer
messages, Jay's own herdr client, browser attach, `--rc`) do not take ccd's lock. (3) A key typed between the read-back
and Enter is submitted with `/clear`; a key typed between the read-back and Backspace is deleted with it. (4) A
Claude Code screen change, a lost label or a narrow pane fails closed: no Enter, and a Needs Jay item.

## Messages (Jay's answers C1-C8, 2026-11-12)

Jay talks to the CTO and each project lead in HQ's Messages (docs/API.md, Messages).

- **Nothing Jay writes is typed into a terminal** (C2 b). The lead gets one fixed nudge through herdr's `agent.prompt`,
  only while idle and only when its input line reads as empty (the night-shift check), so a half-typed draft is never
  submitted. The nudge names the conversation and the two commands; the lead reads the words with `cc-inbox`.
  The nudge's wording is neutral: it says a message is waiting and that the lead's usual rules, gates and approvals
  apply to anything it asks. A message is never an approval.
- **Who.** No Developer Unlock (C3). Jay's side is the ordinary ccd token with no `X-CCD-Actor`; an agent writes only as
  its own conversation's lead (`agent:lead-<conv>`, `agent:cto` for `cto`): it reads only through that conversation's
  inbox and only that conversation's files, cannot list conversations or read history, cannot mark Jay's side read
  and cannot start a lead. Any other agent actor is refused. Jay's side is limited to 30 messages a minute per
  conversation. As everywhere else, `X-CCD-Actor` is self-asserted: anything holding the token could write as Jay or
  as any lead. The binding stops one lead wandering into another's conversation by mistake; it is not a boundary
  against a hostile process, which waits for Phase 2 identity like every other route.
- **Storage.** `DATA_DIR/chat.db` (created `0600`) and `SHARE_DIR/chat-files/` (`0700`), apart from `ccd.db` and
  `tasks.db`, never in a repository. This is the one store that holds conversation text, because Jay asked to keep all
  history (C4). Text that looks like a token, key, password or credential URL is refused whole (`onboarding.SECRET_RE`).
  Text may not hold control or format characters (C0, C1, bidi overrides, zero-width) other than newline and tab.
  Events and the audit trail record which conversation and message, never the text.
- **Files** (C6). The type comes from the first bytes (PNG, JPEG, GIF, WebP, `%PDF-`), and a text file must also be
  named `.md`, `.markdown` or `.txt` and decode as UTF-8 with no control characters (so no terminal escape codes
  reach a lead's `cat`) and nothing that looks like a secret; SVG, HTML and everything else are refused before
  anything is kept. The stored name always ends in an extension of the detected type (`run.bat` → `run.bat.png`), so
  a file saved by `cc-inbox` or a browser never opens as something else. At most 20 unsent files per conversation
  and side; blobs left without a row by a crash are swept when ccd starts. `cc-inbox` saves only into a real
  `0700` folder of its own account (never through a symlink), and `cc-reply` checks a file's size before reading it. Names are display text only (the generated id is the path; no `/`, control or bidi
  characters). Downloads are `application/octet-stream` + `attachment` + `Content-Security-Policy: sandbox`. HQ shows
  an image by fetching its bytes and making a `blob:` of the stored image type; the UI's CSP gains `img-src blob:`
  for that, and nothing else. Markdown is shown as plain text, never rendered as HTML.
- **Answering a ticket's questions from Messages (CC-092).** ccd posts the open questions of a ticket in Jay's own
  projects as one lead-side `ccd` row (ref `questions:KEY`) and records that row's id in ccd.db kv `chat:questions`,
  which no route writes. A reply counts as Jay's answer only when it replies to such a row (row and record agree on
  key, conversation and a digest of the question text), carries Developer Unlock for Jay, the project is still
  own and not paused, and every recorded question is still open. It is recorded as `jay:messages` through
  `task_answers`, which refuses task-check questions and ignores `scopeChange` for Messages. A bound reply is never an
  approval: the bare-approve matcher is not called, and the question message says an answer approves no plan, merge or
  deploy. ccd's replies relay nothing to Slack and never quote Jay's words. Residual: a process running as `jay` can
  mint an unlock session or write chat.db and ccd.db directly.
- **Starting a lead** (C7) is the one place ccd starts a Claude. Only Jay, only from Messages, only while
  `chat_start_leads` is true, never for a paused project, and never when an unidentified Claude already sits in the
  lead's folder. An enabled weekly hold asks Jay to confirm the start and records his confirmation. It runs
  herdr's own CLI: `workspace create --no-focus` (a new workspace at the lead's folder) and `agent start <name>
  --kind claude` in its root pane. It splits, moves, closes and stops nothing; a failed start leaves the workspace
  for Jay to see.

## The weekly budget (CC-064 a, Jay 2026-11-23)

- **Estimates only.** One weekly dollar amount for all apps, split into per-app shares. Every figure is a list-price
  estimate of the usage ccd can see on this server, labelled "Estimate" and "Not your bill" in the API, the page and every
  alert. No card data, no payment action, nothing bought or cancelled. Amounts are exact decimals in US dollars (cents,
  half up); a share is a whole percent.
- **No budget by default.** With no saved row there is no weekly line, alert or hold. Weekly holds start at 80%
  when the startup flag `budget_holds` is on. The flag defaults to off.
- **Who sets it.** `POST /api/budgets/week` is Jay with Developer Unlock; an agent actor is refused. Every save is one
  row of the append-only `budget_changes` table (tasks.db v15: actor, route, time, body; triggers refuse update and delete;
  rollback runbook `docs/runbooks/tasks-db-v15-rollback.md`). `ccd.db` events keep only 30 days and a body hash, so the table
  is the durable record of who set the budget. `X-CCD-Actor` is self-asserted until Phase 2, like every Jay-only route; the
  Developer Unlock secret is the real gate.
- **CTO share changes (CC-087).** Only `agent:cto` can submit `POST /api/budgets/shares`. A cited message
  must be Jay's own unrelayed instruction in the CTO conversation. In HQ, both standalone messages and replies
  qualify when sent with Developer Unlock. In Slack, only top-level messages verified by the member and team
  checks qualify. Token-only messages, relays and mismatched proof/transport are refused. The text must name
  shares and every affected app. The message must be unused, at most 24 hours old and newer than the last
  settings save. The transaction consumes it once, moves at most 25 points with no zero transition, and keeps
  amount, token limit and reset unchanged. Budgets keeps the durable change with its message ID. The note and
  Slack event carry only that ID and the app/percent changes. A failed notification does not undo the recorded change.
  Actor identity remains self-asserted. A token holder posing as the CTO can spend a qualifying unused instruction
  within these limits. Processes sharing Jay's account can read developer credentials, and control of Jay's Slack
  login is also in scope for this trust model. Revisit the limit and zero rule before enabling budget holds.
  Proof is in the additive `chat.db` table `jay_proofs`. To roll back, stop ccd and revert the code. Leaving the
  table in place preserves provenance. If Jay opts to remove it after backup, remove only `jay_proofs` while ccd
  is stopped. Leave Messages and the append-only budget history intact.
- **Weekly holds (CC-086).** The gate only checks recorded agent starts, dispatch and edits that could bypass a
  hold. Model checks apply to `role --model`. Panes launched outside the pipeline remain outside this gate, and
  a hold never interrupts a running pane. Security and live incident tickets stay eligible at every level.
  The actor header is self-declared until Phase 2. A confirmed Jay press under a hold records
  `budget.over_budget_press`. A release requires Jay and Developer Unlock, is appended to the existing
  `budget_changes` table and applies to one named line for one week.
- **Alerts** are Messages rows written by ccd (author `ccd`, shown as CommandCenter), one per line and level per week
  (a change of amount, tokens or share never re-arms a level; changing the reset day starts a new week, so a level may
  post again then; changing the reset hour on the reset day, between the old and the new hour, may post a level once
  more for that week, Jay's answers 414 and 431), posted before they are recorded. A failed post is tried again on the
  next tick, but only while the same week lasts (limit, Codex round 2, finding 2): each tick works out the current
  week's alerts only, so if a post fails at the last reading before the weekly reset, that week's alert is lost and is
  not posted after the reset. Once the row exists ccd keeps what it still owes (the `budget.alert` event, so Slack, and
  the once-per-week marker in `kv`) in memory and retries only those on every tick, so while ccd keeps running a
  failing event store or marker never repeats the row or the Slack message (a restart is the exception, below). Two
  limits (Codex round 2, findings 1 and 3), stated rather than fixed: if the Messages row is saved but reading it back
  fails, ccd takes the post for failed and the next tick posts the same alert again, so Jay can see it twice (and Slack
  send it twice); and ccd keeps retrying the alert record (the `budget.alert` event) of a row already posted, even while the
  meter is stale, because owed events are settled before the staleness check; Slack gets it only where ccd's Slack
  routing sends that alert.
  A ccd restart forgets that memory: an event still unwritten at the restart is lost, so Slack never gets that
  alert, while its Messages row stays and, once the marker was written, is not posted again; and each restart while the
  marker still cannot be written posts the row once more and, when that row's event is written, sends its Slack message
  once more. No new alert is posted while the meter has not read the logs for 15 minutes. The event `budget.alert`
  carries the conversation and message ids and the alert text (amounts and the app's name, no ticket content). Slack
  gets it only where ccd's Slack routing sends that alert, and every mention of Slack above means that.
- **Speed limit of the weekly sum** (CC-064, Codex round 3, Jay's answer 446). Once a budget is saved, ccd adds up
  the week's spend synchronously on its event loop whenever the week's report is built (usage reads, a saved change, the
  alert check); this is an accepted limit. Each priced usage row is read and added one by one
  in Python, in exact decimals, and the tokens of unpriced rows are summed in SQL; this is done once for the account
  line and once for each app line. Codex measured about 0.3 s with 100,000 usage rows in the week and about 3 s with
  1,000,000; while it runs ccd answers nothing else. A faster grouped sum on a
  thread was built and taken back: it could not be proven to give the same cents for every price (Decimal rounding at
  28 digits), the thread opened new ordering questions with the meter's freshness and with settling owed events, and
  Jay chose the exact old sum with this stated limit instead.

## Audit trail, actor identity and metering (v2 Phase 1, PR 7)

**Audit trail** (`ccd/audit.py`, tasks.db v9 `audit_events`). One row for every write (`POST/PATCH/PUT/DELETE`)
that got past the token check, and for each pipeline event ccd itself produced (`system:ccd`). A row keeps: time,
claimed actor, how it is proven (`developer` = a live Developer Unlock session and the claim is `jay`; `token` = an
actor token, verified only when it names the claimed actor; `none`; `system`), method, path, response status,
project and ticket when the path or body names them, the policy fingerprint, the SHA-256 of the JSON body and its
top-level key names. **Never the body itself**, and for the Developer Unlock routes not even its hash (their body
is the developer secret). Requests without ccd's token are not recorded, so the table cannot be flooded from
outside; a failed sign-in-code redeem is not recorded either. Triggers refuse UPDATE and DELETE; each row also
carries `sha = sha256(prev_sha + row)`, so editing or removing any row but the newest breaks the chain. Settings → Audit checks rows added since
the last good check on every look, and the whole chain on request (`GET /api/audit?full=1`).
Recording happens after the response and never changes it; a failure to record is logged.

The Developer Unlock check used for recording is read-only (`DeveloperGate.peek`: it does not refresh the session's idle timer).

**Actor tokens** (`ccd/identity.py`, `actor_tokens`). Jay, with Developer Unlock, issues a token to one agent
(`agent:<name>`, never `jay`: Jay is proven by Developer Unlock). It is shown once (`cca_…`); ccd keeps its SHA-256,
an expiry (default 30 days, at most 365) and a fingerprint. Tokens are never deleted, and the only change allowed is
one revoke. An agent sends it as `X-CCD-Actor-Token` next to `X-CCD-Actor`. **Nothing requires it yet**: a write
without it, or with one naming a different actor, still happens and is recorded as unverified (a mismatch is flagged).
Settings → Audit shows what requiring it would refuse; turning that on is Phase 2 and needs Jay's decision. Limits:
an actor token lives wherever the agent keeps it, in the same Unix account as ccd's token, so it raises the bar for
honest mistakes and makes a false claim visible, not impossible; per-job tokens on separate workers (Phase 2) are
the stronger fix.

**Typed identity tokens and the shadow identity record** (Phase 2 shadow step 1, tasks.db v11; Jay 2026-10-25).
New tokens live in `identity_tokens` and are typed by prefix so a leaked one is recognisable: `cca_a_…` for an agent
(`agent:<name>`), `cca_s_…` for a service (`svc:<name>`); Jay may bind one to a single project. The same rules hold:
issued only by Jay with Developer Unlock, shown once, SHA-256 kept, expiry, never deleted, one revoke (triggers also refuse a replacing INSERT). Tokens from before v11 (`actor_tokens`) still verify and are
revoked by their negative id. From v11 every newly issued token is typed and stored here, whatever the flag below
says. `X-CCD-Actor` itself is unchanged (`jay` or `agent:<name>`): a service token holder sends no actor header, and
its write is recorded as the default actor with `via: token`, not verified, "service token; no actor header". With `config.json`
`"phase2_identity_shadow": true` (default **false**) every recorded write also gets an `identity_observations` row,
in the same transaction as its audit row and chained to it: the asserted actor (or none), the **resolved actor**
(`jay` only with Developer Unlock, a token's subject with a valid token, else `unknown`), and the reasons Phase 2
enforcement would refuse it (`missing_header`, `unverified`, `asserted_mismatch`, `jay_without_unlock`,
`project_mismatch`, judged on the project of the ticket the path names, in any case, or else, when the path names no
ticket, the body's `project`; a write that names neither is not checked). A service token with no actor header is judged by its own subject. **It refuses
nothing**: `enforced` is 0 and the table's CHECK refuses any other value, and a
shadow row that cannot be written is skipped without losing the audit row (`identityErrors` counts them). Enforcing
any of it is a separate decision for Jay.

**Worker node keys and signed heartbeats** (Phase 2 shadow step 2, tasks.db v12; Jay 2026-10-25; `ccd/nodekeys.py`).
With `config.json` `"phase2_node_shadow": true` (default **false**) a node may send an Ed25519 public key when it
enrols (`python -m ccd.nodekeys init --dir DIR` makes the pair; the private key is 0600 in a 0700 directory and never
leaves the node). ccd keeps the public key in `node_keys` with a 16-hex fingerprint, which enrol returns and
`GET /api/workers` lists. Settings → Workers does not show it yet, so **approving a node does not approve its key**:
every key stays `key_not_approved` until a later step adds a screen where Jay compares the fingerprint the node printed
and approves the key on purpose. Revoking a node revokes its key. Keys are never deleted or replaced, a node has at
most one live key (a second one is recorded as `node_has_key`), a key is never reused across nodes (`duplicate_key`),
and the database refuses a row added as `agent:*` (that name is the caller's own claim until Phase 2 enforces
identity, so this is a guard, not a proof). Each heartbeat
may carry `X-CCD-Node-Signature: v1 ts=… nonce=… sig=…` over `ccd-node-v1`, the method, path, node id, time, nonce
and the SHA-256 of the canonical JSON body. ccd checks it and appends a `node_observations` row (its own hash chain)
with the reasons Phase 2 would refuse it: `unsigned`, `malformed`, `no_key`, `key_not_approved`, `bad_signature`,
`stale_timestamp` (more than 60 s off), `replayed_nonce` (seen in the last 10 minutes; only a verified signature
records a nonce, so forgeries cannot burn one), `node_pending`, `node_revoked`, `bad_node_token`, `bad_key`,
`duplicate_key`, `node_has_key`. The canonical body is Python's `json.dumps(sort_keys=True, separators=(",", ":"),
ensure_ascii=True)` (non-ASCII text as `\uXXXX` escapes); a non-Python node must match it exactly. The signed path is the path ccd sees, so a proxy that
rewrites a path prefix would make every signature fail (none does today).
**It refuses nothing**: every heartbeat and enrolment answers exactly as before, `enforced` is 0 (CHECK), and a check
that fails is counted (`shadow.errors`), never raised. Not covered yet: the server node (ccd's own host heartbeats
in-process), capability claims beyond what Jay approved, job claims and key rotation; existing nodes must re-enrol to
get a key, under a new name (revoked names are never reused). Observations are kept for good, like the audit trail (about 200 bytes each; a retention rule comes with
enforcement). Verification uses PyCA `cryptography` (pinned in requirements.txt); if it is missing, ccd still starts and
logs a warning with the check off.

**Capability Broker, recorded only** (Phase 2 shadow step 3, tasks.db v13; Jay 2026-10-25; `ccd/broker.py`). With
`config.json` `"phase2_broker_shadow": true` (default **false**) ccd records, just before each action that exercises
authority, what the Phase 2 Broker would decide. The design's eight checks are each `ok`, `n/a`, `deny` or `unknown`,
and unknown counts as deny:
- `actor`: who the request proves to be (`identity.resolve`, as in the identity shadow); ccd acting on its own is
  `system:ccd`;
- `agent_grant` and `task_mode`: these do not exist yet, so they are `unknown` for every agent;
- `project`: the profile is present, valid and the project not paused;
- `node`: today every action runs on the server;
- `capability`: which kinds of actor may use the verb at all. Writes inside Jay's own checkout (`repo.write`, the
  Workspace's stage/unstage/discard/commit/branch, and `worktree.remove`) are denied for everyone, because Phase 2
  moves them to a mirror the Broker owns;
- `approval`: Jay's live Developer Unlock for his own actions, the Autonomy Engine's verdict "auto" for a merge ccd
  makes itself (`gh pr merge` in auto-merge), and the ticket's recorded deploy approval for `deploy.record`;
- `egress`: no recorded verb sends data out, so `n/a`.

Verbs and where they are recorded: `pr.merge` (auto-merge, and Jay's Merge for each PR the coordinator is asked to
merge), `go_live.approve`, `deploy.request` and `deploy.record` (pipeline steps), `pane.input` (answer, prompt and
key from the UI, Task nudges, dispatch, coordinator messages, night-shift nudges and end), `repo.write` and
`worktree.remove` (recorded after git removed it; the cleanup decides inside its own thread). Each row goes into
`broker_observations`, which has its own hash chain, `enforced` fixed at 0 by a CHECK, and append-only triggers.
A row is an attempt as the Broker would see it, not proof the action completed: a few are written before a check
that can still refuse the request (a pipeline step's own 400/403/409, or no idle coordinator for Merge and Go Live);
the audit trail and events say what happened. `GET /api/broker` shows the summary and the newest rows. **It refuses nothing**: every action runs exactly as before,
the record is written before the action and never raises (a failure is counted in `errors`), and with the switch off
nothing is recorded. The API caller's identity reaches the record through a context variable set by `BrokerContext`
in api.py, which reads only headers. Not covered yet: the terminal WebSocket, node job claims and writer claims (not
built), token issuance and revocation, merges an agent does with Jay's `gh` login outside ccd, and single-use approval
records bound to a PR head (the approval term uses today's gates instead). The record is kept for good, like the audit
trail.

**Metering** (`ccd/meter.py`, `usage_records`). Every 5 minutes ccd reads what is new in the agents' own session logs
on this machine (`~/.claude/projects/**/*.jsonl`, `~/.codex/sessions/**/*.jsonl`), off the event loop, at most 8 MB
a pass. From each line it keeps only the model, token counts, time, session id, working directory and branch (to tie
the use to a project and ticket); **message text is never stored**. A work step may also report its own `usage`
object; it is shown separately and never added to the totals (it is usually the same replies again). Costs are estimates at Anthropic list prices (a subscription is not billed per token; Codex is counted in
tokens only). Profile budgets (`target.budget`) are displayed against month-to-date use; nothing is stopped when one
is passed. Set `"meter": {"enabled": false}` in config to turn reading the logs off.

## The user check gate (CC-116)

One function, `flow.user_check_owed`, decides whether a ticket's user check counts. The code review, the merge gate,
Jay's merge OK (`confirm merge`), Merge ready, Slack's merge reply, ccd's auto-merge and the lists all ask it. A pass
counts only for the criteria, requirements and size it checked. A real change of any of them drops the check, the
code approval and `merge:<head>`; a ticket moved back from Verifying with no recorded merge of its reviewed PR drops
only the code approval and Jay's merge OK (`merge:<head>`), and the user check stays (D2: it still counts for the same
head and scope). Both happen in the same transaction, for every writer of `ticket_flow` and `tickets.status`
(`Pipeline._settle`). A row an older build already returned from Verifying is left alone by polls and handoffs; an
explicit fresh APPROVE on it consumes the spent merge OK before the new approval is written, so the ticket gets a new
merge gate.

What it does **not** hold, said plainly:

- **Merging by hand.** ccd cannot stop a merge Jay or an agent does with a GitHub login outside ccd; the gate only
  governs what ccd records and offers.
- **Labels.** A label, flag or type that changes the route is not a scope edit and drops nothing (only Jay, with
  Developer Unlock, changes them on a ticket in the pipeline); it makes the check owed, so the merge paths refuse.
- **Scope edited while a check or review is running.** A pass or an APPROVE sent for the head the reviewer read counts
  for the scope stored at the moment it is recorded: an edit made after the reviewer read the criteria and before the
  pass/APPROVE lands is not seen by that reviewer. The pass marks the criteria of that moment, so the text nobody read
  can count. Follow-up on CC-104.
- **A merge recorded for one PR of a ticket with several.** `merge.pr` keeps only the last merge, so a ticket with two
  merged PRs can lose its check and approval on a scope edit in Verifying (harmless: verify, deploy and close do not
  read them).
- **Pinned tickets after a drop.** `pin_merged` records nothing while a ticket is in Verifying or In Review without an
  approval, so a pinned ticket whose PR then merges waits for Jay's one move to Verifying. Follow-up on CC-104.
- **Who can write a pass.** Every seat runs as the same operating-system user; any process running as that user can
  write a stored pass without a `scope` key straight into tasks.db, and it counts as a pass written before CC-116. The
  API never writes one without it.

### Bare approvals (CC-083)

A top-level Slack approval uses the existing Slack member and team checks for Jay. A Messages approval uses
the existing Developer Unlock session and a Jay-side message. ccd records that proof at send time. A bare approval
never closes a decision by itself: it only asks which ticket. "approve KEY" closes the named gate when it is still the decision Jay was shown (same gate, plan digest, since and text) and was shown before the reply. A newer question, deploy plan or unknown kind on another item does not block it. A newer lead, CTO or agent message in the same conversation, a pending relay or a failed read refuses it and lists the choices. 
A newer lead or agent message, a pending relay or a failed read refuses a keyed approve; a bare approve only lists the decisions. `approve KEY` names its decision. A plan approval is tied to the digest of the shown plan. Merge, deploy, client projects,
and SamVision or MFE plans are excluded from bare approvals. SamVision and MFE plan approvals use CommandCenter.

Developer Unlock and these databases share the daemon's Unix-user trust boundary. A process running as Jay can
mint a Developer Unlock session or write the chat database and notification state directly, as it can write the
tasks database. The stored proof records what ccd verified through its normal ingress.

### Backlog requests from Messages (CC-093)

A GYST or Command Center lead can file a backlog ticket from a same-project message attributed to Jay and received via
Slack or Messages. ccd checks the source row and project eligibility before writing the ticket and its provenance
together. The link and creation event carry the conversation and message ID. The lead supplies a summary and ccd
does not copy the source text. The ordinary links route cannot create or remove this provenance.

Filing requires a current agent token for the asserted lead scoped to that project. Slack verifies Jay's sender ID.
For direct Messages sends, ccd marks provenance only while Jay has a valid Developer Unlock session. Generated
relays and older or unverified rows cannot be used as request sources. Filing a request does not approve
implementation or any ticket gate.

When a message can become a ticket: ccd decides this once, when the message arrives, and stores the result in the
message's ref. The message must be top-level (not a Slack thread reply and not a Messages reply), have four or more
words, not read as a pick or an approve (the same parsers that read Jay's answers), not follow a lead message that
asked a question, not arrive while the project has an open question for Jay, and not name the key or PR of an open item
in that project. If ccd cannot read the board state it refuses. Rows stored before this rule have no such mark and
never qualify. Accepted leftover: "sounds good, go ahead" after a lead message with no question still files as a
request. The lead decides whether to file it, every gate still applies, and the result is only a backlog ticket. The check cannot recognise three kinds of answer: (a) an answer written as a sentence ("yes go ahead please"); (b) a lead's question without "?", or with a status line after it; (c) an answer spread over two messages. What protects against them: only the project's lead can file, the lead must name the message and write the summary itself, and the result is a backlog ticket with every gate in place.

Known limit: a plain-text quotation that Jay typed himself (text in ordinary quotation marks, with no quote block) is not
detected, and the lead still judges it. Section blocks come from apps and are already refused by `bot_id`. A ticket only
lands in the inbox and approves nothing.

## User-check proof files (CC-104)

A user check passes only with proof files ccd opened itself, tied to the reviewed head, and an observation per criterion
kept apart from them. The reader (`ccd/evidence.py`) works under a private evidence root (`evidence_root`, default
`<data dir>/evidence`, mode 0700, ccd's own user), which only ccd's real startup and the isolated dev startup create;
the CLI copies a reviewer's files in but never creates it. Per file: descriptor-relative, no-follow traversal, regular,
own-uid, single-link, at most 10 files, 8 MB each and 40 MB together, stat compared before and after the read, bytes
hashed as read, JPEG, blank and unsupported data refused. PNGs are checked for framing, CRCs, dimensions (1280 or 375
CSS pixels at device scale 1 to 3), at most 4096 chunks and a capped inflation (64 MiB a file, 128 MiB a check); only one
file's bytes are in memory at a time. The files are opened before the database transaction; stage, PR, full head, scope
and cross-ticket reuse are rechecked inside it. Eligibility afterwards reads the stored record only.

What it does **not** give, said plainly:

- **Authorship.** Every seat runs as the same operating-system user. The proof is bytes ccd read and bound to a head,
  not who wrote them and not a guarantee that a screenshot tells the truth.
- **SamVision's own merge gate** does not consult ccd. A different ticket with no user check for the same PR remains
  CC-112's scope.
- **Privacy.** Proof is private to ccd's user and holds made-up data only (SamVision: text views, never an image or a
  property record). Jay removes a ticket's proof folder after the ticket is Done; ccd never deletes it.
- **Upgrade.** Passes recorded before CC-104 have no proof and are held at the guards ("proof owed"); nothing is
  demoted or rewritten at the upgrade and no poll moves a row (answer 291).

## Fleet report (CC-079)

`GET /api/fleet` lets Jay or the CTO ask how many accounts each app has. Only counts cross the wire, and the report never
touches an app's database: `ccd/fleet.py` makes one loopback HTTP call per app to that app's own read-only counts
endpoint (`docs/fleet-contract.md`) with a bearer token from a file Jay creates (mode 0600; a looser file is refused).
It imports no subprocess, sqlite3 or database driver (a test asserts it), follows no redirect, reads at most 4 KB and
accepts only the exact reply schema; an app that breaks the contract is listed as did-not-respond with a fixed phrase,
never its reply. The route answers only `jay` and `agent:cto`; `X-CCD-Actor` is self-asserted, so that is an honesty
guard against another agent asking by accident, not authentication.

## Disk cleanup report (CC-101, D-058)

`scripts/cc-cleanup` (`ccd/cleanup.py`) is the CTO's disk report, run only in the CTO's shell. In this release it is
read only: it has no delete path at all (a test rejects `os.remove`, `unlink`, `rmtree`, `shell=` and a `shutil`
import), takes no argument but `--help`, no ccd module imports it, no route reaches it and nothing schedules it. Every
command it runs must match a fixed read-only argv shape (`is_read_only`); docker runs with `DOCKER_HOST` pinned to the
local socket and `DOCKER_CONTEXT` dropped. The report never lists MFE data as deletable (the MFE root, any container,
image or volume named or labelled for MFE, MFE backups), nothing under `/srv/server/private`, a backup folder or any
`*backup*` path (realpath checked). Inside SamVision's root it shows no name at all, only the root; for the other
projects it shows the root and each leftover worktree's path (the lead needs it to find the worktree), never a file
name. A failed docker or git read prints a `READING FAILED` list and exits 1, so a dead socket is never read as an
empty disk. The saved reading is kept under `~/.cache/command-center/cleanup/` (0700, files 0600).

## Auto-deploy policy (CC-128, Jay's Dec 6 and Dec 7 decisions; off by default)

What it is: one standing, revocable switch, **CommandCenter only**, that only Jay can set (Developer Unlock). With it on,
after a Go Live Jay pressed, ccd turns the release check's single verdict into a `deployed` pass or fail record on each
CommandCenter ticket the release carried, as `system:auto-deploy`, so the verifier seat verifies without a per-ticket
approval. **ccd deploys, rolls back, merges and restarts nothing**; the PUT route only flips a signed record
(`PUT /api/release/projects/{project}/policy`, one route in the exact route-table test). GYST and every other project
have no switch, no automatic write and no new behaviour. tasks.db has no new table or column.

**This is not `policy/projects/commandcenter.toml`'s `deploy = auto` with `auto_rollback`.** That profile line (evaluated
in shadow, `auto_rollback = false`, not enforced) describes a future policy that needs a working rollback. CC-128's policy
is narrower: bookkeeping and a handoff to the verifier for a deploy Jay started. `policy/**` is unchanged and
`auto_rollback` stays false. A policy pass also replaces, for CommandCenter tickets only, the per-ticket "Jay approved
this live deploy" requirement that `deployed()` still asks of a person (`Pipeline._after_verify`; it counts only while
the switch is on under the same enable that recorded it). The internal write skips the broker's `deploy.record` shadow
record.

Checks, and how strong each is (the trust model is the same Unix user: every agent, go-live and ccd run as one
user, so these are checks against mistakes, stale files, wrong branches and a casual forger, **not against a process of
that user that is set on forging**):

- **The press, its launch ID and a failed live release (CC-128 review).** Each accepted Go Live press for CommandCenter gets a random one-time launch ID (32 hex), stored with that press; a newer press replaces the older one's ID. The Go Live message gives it to the coordinator as `scripts/go-live.sh --launch-id <ID>`, go-live.sh checks its format and writes it into the launch context, and at startup ccd records a press only on an exact, unused match made within the hour (3600 s) before the launch and not after it, then marks the ID used. A press abandoned earlier, a wrong, missing, expired or reused ID, or a second launch carrying an earlier press's ID records nothing. The ID is not a secret and not a permission to deploy: the message still says Jay confirms the deploy in the pane. A preview or dev deploy request is refused (409) only over an automatic live failure in CommandCenter, so such a ticket cannot close on a preview pass; other projects and failures recorded by hand keep their old rules.
- **The switch (F2, F4).** Its authority is only the signed audit rows `method=SWITCH` (a method ccd's routes never use; the signature is what
  makes a row count), read back with the audit chain checked. The signature guards against a writer that lacks the token file (a plain insert into the audit table, a stray row); the token file is readable only by its owner (0600 in a 0700 folder). The state is read from the **newest** switch row only. It counts only if
  it is Jay's, its audit time matches its own `at=`, its number is exactly one more than the row immediately before it, its `prev=` equals
  the HMAC (developer.token) of that row's audit id and text, and its `sig` is the HMAC of its number, state, actor, time and `prev`,
  made by `DeveloperGate.sign` inside ccd (the secret is held in memory and is never printed, logged or returned by the code that signs). A copy of an old row
  carries its old number and link, and a copy of a whole run of rows gets new audit ids, so neither can read as On. The row is
  committed by `Audit.record` before the 200 is sent; if it cannot be written the answer is a 500 and the state is unchanged. The
  generic audit row written after the response never counts. A row that is well formed, numbered and timed right but whose signature does not verify with the current token reads as off with `reason: "signature-mismatch"`: that is what a row from before a token rotation looks like and also what a forged row looks like, and ccd never treats it as either. A copy of a row whose own signature verifies but sits in the wrong place stays "out of order". Anything else (a missing or wrong signature, a wrong number or link, a
  duplicate, a broken audit chain, rows from before this format, no gate to check against) reads as **off** and alerts Jay once per
  start. Jay's On or Off over such a record writes a new signed row linked to whatever row is newest, so an Off sticks even if the stray row is later removed or the old token comes back (a read error, or a broken audit chain, writes nothing: both say so); that needs Developer Unlock and the current
  developer.token. **Trust boundary:** the one Unix user that runs ccd, go-live and the agents; the switch is a check against mistakes and stray rows, not against a process of that user. A process of that user can change or forge the switch's records; the owner accepted that risk. Off is also the default and the state after any doubt.
- **Which release (F1, F3).** ccd records its running commit in its own `daemon.started` event and compares the verdict's
  `from` with the previous startup's commit. The verdict must be a complete JSON line appended to the release journal
  after ccd started (file identity and byte offset taken at start; truncation, replacement, a partial or foreign line,
  more than one release, or more than one healthy line give no pass and alert Jay). The release must also have a launch
  context file written by go-live.sh right before the restart (`launch_context.py`: branch `main`, the same `to` and
  `from`, from just before this start) **and** Jay's audited Go Live press for CommandCenter after the previous startup
  and before this one, matched by the press's one-time launch ID carried in that context. A `--branch X --i-know` release, a legacy go-live that left no context and a hand restart are
  ineligible: the miss alerts Jay and tickets are recorded by hand. A journal line alone proves nothing. Strength: the
  context is a file the same user can write; the press is an audit row the same user could insert; together they stop
  every ordinary mistake, not a deliberate forger.
- **Independent identity.** ccd checks `to` is the commit it runs, `from` is an ancestor, the range is non-empty and at
  most 5000 commits, the live UI link names the verdict's web release, and for a pass `origin/main` is `to` and main's CI
  is a green backend and web pair on that exact sha (the same rules as the go-live gate, read again by ccd). It reads
  refs, the link and the switch again after the slow checks and before writing.
- **Main moved during the wait (Jay's Q1 A).** A written failure is recorded as `fail` when the launch context, the
  startup target, the previous startup and the live web all still match, and Jay is told main moved; a pass is refused.
  If any of those is unproven, ccd only alerts.
- **Writes (F5).** For each ticket one transaction reads the switch, rechecks eligibility (CommandCenter ticket, merge
  commit in the range, no existing deploy result, VERIFYING or closed), writes the deploy record and evidence, and
  writes the `system:auto-deploy` audit row, so a failure writes none of them. A closed ticket keeps its status and gates.
  An existing result is never overwritten and a replay is a no-op. Off between two tickets stops the second; turning it
  off and on again is a new enable and never backfills an earlier verdict.
- **Turned on late.** The policy reads the switch when ccd starts. Switched on after that start, it does nothing for the
  release already running (no backfill); switched off during the wait, the step records nothing and says nothing (Jay
  did it). Either way the lead records tickets by hand.
- **Crash and restart (F1).** A run record (`autodeploy:run` in ccd.db's kv) says waiting, recording or finished. A ccd
  that starts and finds a run left waiting or recording alerts Jay in Messages and never replays it; a decision that
  crashes alerts instead of recording.
- **A failed release is never closed over (CC-128 review).** An automatic fail leaves `deploy.result = fail`; `verify pass`
  and the closing note keep the ticket open while it stands. It recovers through Jay clearing the failure gate and a
  fresh live deploy request, his approval and a manual `deployed pass`, which replaces the record and drops the automatic
  provenance; the automatic path never overwrites an existing result. The automatic live record is built clean: it never
  inherits an approval from an earlier preview or dev request, names no approver (only the policy id and the enable audit
  row), and keeps only a live request's own approval. The final recheck rereads the journal and must find exactly the lines the decision used, count included; for a pass any journal problem stops it, and for a failure a problem stops it only if the decision had not already seen one.
  Go Live's message tells the coordinator not to record by hand while the policy is on, and a write error part-way is
  reported with what was and was not recorded.
- **What the records hold.** Ticket keys, commit ids, web release names, CI run and attempt numbers, the policy id and
  Jay's enable audit row id. No journal text, no reason, no path.
- **Turning it off.** `PUT .../policy {"on": false}` (Settings, Live projects and release day) stops later
  writes at once (it is read inside each ticket's transaction). Nothing already
  recorded is rolled back; correct a wrong record by hand through the usual ticket steps. A record that is not valid
  stays off until Jay has looked at it (docs/runbooks/auto-deploy-policy.md).
