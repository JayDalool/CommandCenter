# Slack and ntfy

ccd sends what needs Jay to his phone and reads his Slack replies (`server/ccd/notify.py`). Both are **off** until
Jay switches them on.

## One-time setup

1. Create the Slack workspace, the five private channels (`cto`, `commandcenter`, `samvision`, `gyst`, `mfe`) and the
   app from the manifest in the HQ launch plan. Invite `@CommandCenter` to each channel.
   For each seat to post under its own name and icon (Investigator, Technical reviewer, Developer, the leads),
   add the bot scope `chat:write.customize` (OAuth & Permissions) and reinstall the app. Without it, the app posts
   them under its own name with the seat in bold at the start. ccd reads the scopes from Slack's answers, so no
   restart is needed.
   For leads' files to upload (Settings → Slack and phone → Files in Slack, below), add the bot scope
   `files:write` the same way and reinstall the app. Without it, a switched-on project's files are listed by name and
   size with a note that Slack has not granted `files:write`.
2. On jay-server, write the two tokens to `~/.config/command-center/slack.env` (mode 0600, the plan has the command).
   ccd refuses the file if anyone but its owner can read it.
3. Add Jay's Slack member ID to `~/command-center/board/config.json`:

   ```json
   "notify": {"slack": {"jay_member_id": "U0XXXXXXX", "team_id": "T0XXXXXXX"}}
   ```

   Optional keys under `notify.slack`: `team_id` (ignore every other workspace), `link_base` (where CommandCenter opens
   on Jay's devices; default `http://localhost:7777`, the SSH tunnel), `channels` (project key to channel name),
   `cto_channel`, `client_projects` (default `["gauzemate"]`).
4. ntfy uses the `ntfy_url` already in that config file. Subscribe to its topic in the ntfy app.
5. Restart ccd (`systemctl --user restart ccd`) so it reads the config.

## Switch it on

```sh
cd /srv/server/repos/CommandCenter/server
.venv/bin/python -m ccd.notify_cli on both      # or: on slack / on ntfy
.venv/bin/python -m ccd.notify_cli test         # one DM and one push
.venv/bin/python -m ccd.notify_cli status
```

Send a new test DM with this version and reply in its thread. When ccd has recorded the test DM, it acknowledges the
reply there and passes it to no one. In a test thread every reply is only acknowledged: `305 1` and `questions` do
nothing there, because they are not answers. Use a fresh test because older test DMs may no longer have a record.

If the test post times out, Slack may still show the message, but ccd did not get a reply to record, so it keeps no
test record for it. A reply in that thread is then ordinary chat, handled like any other forgotten DM thread (see below), with no test acknowledgment. Run
the test again. If ccd is rolled back to a version before this one, the code does nothing special for test threads
that were already recorded: do not rely on the acknowledgment until you have sent a fresh test.

A missing acknowledgment only means you did not see a reply from ccd. ccd acknowledges nothing for a reply that is
only a file, for an edited message, or for a reply sent while Slack is off in ccd; ccd skips them without a word.
Otherwise check the inbound socket and the last outbound error, since posting the acknowledgment can fail after ccd
received the reply. Check, in order: Settings → Slack and phone shows "Your replies: connected" (the other two states
are "reconnecting", with "see Last error below" when the last error came from the socket, and "off"; also
`notify_cli status`, `socket`); the Slack app subscribes to the bot events `message.im` (and `message.groups` for
the private channels) and App Home → Messages Tab lets you send messages to the app; `jay_member_id` is your own
member ID (ccd drops everyone else's messages without a word), and `team_id`, if set, is this workspace.

Other settings: `quiet 22:00 07:00`, `scope answers|answers_low_risk|all`, `summary` (post the summaries now), `off …`.
The same settings are `GET/PUT /api/notify` for the Settings screen.

## What goes where

| Where | What |
|---|---|
| DM to Jay | each new Needs You item: gates, questions, merges, tasks, red main checks, a blocked agent |
| ntfy | the same items, as a title and a link only |
| `#<project>` | one thread per ticket: each seat's step (intake, plan, technical review, build, user check, code review, gates, release) under that seat's name; merged, deployed and done also show in the channel. PR opened/closed and failing checks; the technical summary each morning |
| `#cto` | host and ccd alerts; the owner's summary each morning |

The first tick after start takes the current queue as its baseline instead of sending it; it is in the morning summary.
Quiet hours (22:00 to 07:00 America/Winnipeg by default) hold the DM and the push. Held items that still wait are sent
when quiet hours end. GauzeMate (a client project) carries only IDs and a risk line, and has no channel.

Evening merge list (CC-084): one DM at 18:00 America/Winnipeg listing every PR ready to merge (key, title, link);
nothing ready sends nothing, and it is sent at most once per evening. Quiet hours win over it: if quiet hours cover
18:00, that evening's list is skipped, not held until they end (Jay's decision, Messages #340). Merge ready in
Command Center always shows the same list.

## Replies

ccd reads only messages whose author is `jay_member_id`, never edits or bot messages. In an item's thread:

- **Questions:** the reply is the answer (several questions: numbered lines `1. …`, `2. …`). An option's number or
  letter picks it, and several (`1, 3`, `a and c`) pick several. It goes to the task's session, exactly like the
  Answer button. A reply that ends with `?` is Jay's question back, not an answer: it is typed into the task session
  (`Daemon.slack_ask_back`), which answers with `pipeline_cli reply KEY --text …` into the same thread; the questions
  stay open. With no task session running it goes to the project's lead.
- **Claude's own question prompt** (AskUserQuestion) never waits in a pane for Jay (Jay, 2026-11-16).
  `scripts/cc-ask-hook`, a PreToolUse hook that go-live sets in `~/.claude/settings.json`, hands the questions to ccd
  (`POST /api/hooks/ask`). A ticket's task session's questions become the ticket's questions (this DM, and choice
  buttons on the ticket); a project lead's or the CTO's go to its Messages conversation, so they reach Slack as its
  replies do. The agent is told to end its turn and wait, and the answers are typed back into it. Any other Claude
  session, or ccd not answering, keeps Claude's own prompt. Sessions started before go-live pick the hook up when
  they restart.
- **Plans:** a plan waiting for Jay (a risky ticket's, after the technical review) comes as a DM with its summary,
  approach, what it touches, its risk and the technical review. `approve` (or yes, ok, go, lgtm) in that DM's thread
  approves that plan and implementation starts, whatever the scope is (Jay, 2026-11-16). It approves only the plan the
  DM showed: if the plan or the gate changed since, nothing is approved. A plan that would show as [redacted]
  anywhere, or has characters Slack would not show in any of its fields (shown in the DM or not), is approved in
  CommandCenter only. The DM counts the plan's questions and findings, which it does not show. The PR still needs its
  review and Jay's merge.
- **Blockers and UI reviews:** `approve` clears a blocker (`failure`) or accepts a UI review (`ui`) with the scope
  `answers_low_risk` or `all`.
- **CommandCenter and GYST blockers, whatever the scope** (Jay, 2026-11-26, `notify.UNBLOCK_PROJECTS`): the Blocked
  DM takes the blocked card's three steps. `approve` clears the blocker and the task resumes; `fix` (or
  `fix and continue`, or `fix:` with what needs fixing) sends it back to implementation exactly as Fix and continue
  does (with no words, the blocker's recommended action is what Claude is told); `replan:` with why sends it back to
  planning (`Daemon.slack_unblock`). Only on the blocker the DM showed; anything else goes to the lead. The same
  `fix` and `replan` words work on any project whose blockers the scope lets Slack clear. Client projects never.
- **Merges** (scope `all`): the "Ready to merge" DM shows the PR, its head and the review. Only `merge` (or "merge
  it", "merge now") merges that one PR at that head, exactly as the Merge button does (`Daemon.slack_merge` →
  `act_merge`): the lead merges it with that head's full SHA as `--match-head-commit`. ccd checks the head, review, CI and gates at the reply; after that the lead's own checks and GitHub's head match stand, and a head that moved needs a new reply. `ok`,
  `yes` or 👍 merges nothing (ccd says so); other text goes to the lead.
- **Deploys** (scope `all`), two replies (Jay, 2026-11-16: "only deploy if asked to"): `approve` (or `deploy`) on the
  "Deploy approval" DM asks the agent to PREPARE (`daemon.SLACK_DEPLOY_TEMPLATE`). It records its plan with
  `pipeline_cli deploy-plan` (at most 40 lines, nothing the secret filter would show as [redacted], no invisible
  characters, no triple backticks), which comes to the DM as a new message with the whole plan in a code block (no Slack
  formatting applies there) and its line count. Only `deploy` (or "deploy it", "go live", "ship it") there tells it to
  deploy by that plan (`Daemon.slack_deploy`, bound to the plan's digest); `ok`, `yes` or 👍 deploys nothing, and other
  text goes to the lead. A plan that cannot be shown whole in one Slack post gets no go from Slack: reply in its
  thread to ask the agent for a shorter one. A deploy approved from Slack is confirmed only from Slack; if the scope
  was lowered since, set it back to `all` and reply `deploy` again. On a live project the go waits for the release
  window like any live deploy: the plan DM says until when, and a `deploy` reply before then is refused (reply again
  once it opens). Until the go `deployed --result pass` is refused for that ticket. A deploy approved in CommandCenter
  is unchanged: Jay confirms it in the agent's pane.
- The scope is `answers` by default; Jay changes it in Settings → Slack and phone, or `notify_cli scope …`, both
  with Developer Unlock. The gate lists are fixed in code (`notify.PLAN_GATES`, `LOW_RISK_GATES`, `SHIP_GATES`) and
  checked again in the daemon, which also checks the scope for merges and deploys. Client projects never approve.
- **Answering from anywhere** (Jay, 2026-11-30). Every question has a number (HQ and the lead show it). A reply
  that names it and picks, anywhere in Slack, records the answer: `305 1`, `Q305: recommended`, or one per line for
  several (all are checked before any is recorded). `CC-104 1` names the ticket instead, when it has one open
  question; with several, ccd lists them and records nothing. `recommended` (`Answer: recommended`, any spelling
  Jay uses) takes the question's recommended option, and is refused on a question without one. `questions` (or
  "show me the questions") lists the open ones with their numbers: in the DM or `#cto` all of them, in a project
  channel that project's, in a ticket's thread that ticket's. Client projects' questions are never listed or
  answered. These replies do nothing in a test DM's thread, which only acknowledges.
- **A ticket's thread:** the questions step shows the questions and their options there. A bare pick (`1`,
  `recommended`) answers exactly what ccd last showed in that thread when those questions are still open; with
  several open, only `recommended` (each one's own) or a named pick. Otherwise ccd shows the open questions and
  records nothing. Everything else goes to the project's lead, tagged with the ticket; it never approves a gate.
- **The DM itself, outside a thread:** a bare pick answers the questions DM only while that DM is ccd's latest
  top-level post there (not after a lead's reply or another item). In a DM thread ccd no longer remembers, a bare pick
  is never answered: it goes on as chat, once. When a question is open, ccd also says it was not recorded as an
  answer; with none open it says nothing. Say `questions` and use the question number to answer.
- **Anything else** goes to the project's lead through Messages (`Daemon.deliver_to_lead`), and the lead's reply comes
  back in the same thread. Ordinary chat in a forgotten DM thread still goes to the CTO. Outside a thread, a project
  channel goes to its lead; `#cto` and the DM go to the CTO. When
  that text looks like a pick (`1`, `305 1` for a question that is not open) and a question is open, ccd adds that it
  was not recorded as an answer and how to record one.

## Files

A lead's message in Messages can carry files (`cc-reply --file`: images, PDF, Markdown or text). Its words reach
Slack as above; its files (Jay, 2026-11-17, "Upload, chosen projects only"):

- **Projects switched on** in Settings → Slack and phone → Files in Slack (off for every project by default; Developer
  Unlock, like the other settings): each file is uploaded into the same thread as the lead's words, as the app.
  A file that fails to upload (no `files:write`, Slack down) is listed by name and size instead, with the reason. So
  is a text or Markdown file that the secret filter (`security.redact`, the one every Slack post goes through) would
  change.
- **Every other project:** each file's name and size, and that it is in CommandCenter → Messages.
- **Never uploaded, whatever the setting says:** SamVision (its licensed WRREB data never leaves the server) and the CTO
  (it works across projects, SamVision's among them) get a count of files only, since a file name can carry an
  address or an MLS number. Client projects (GauzeMate) get "replied" only.
  This is fixed in code (`notify.NO_SLACK_FILES`, `client_projects`); the Settings screen does not offer them and
  ccd refuses them, and checks again on every send.

Slack keeps uploaded files under its own plan's rules (on the free plan, messages and files older than 90 days are
hidden). A file is at most 20 MB in Messages; ccd uploads at most 50 MB.

Set `team_id` (Slack: workspace settings, or the `T…` id in any Slack URL) and turn on two-factor sign-in for
Jay's Slack account: that account can answer agents' questions, approve plans and instruct leads, and with the
scope `all` merge reviewed PRs and deploy. A reply answers only the questions
its message showed or that it names by number or ticket, and approves only the gate it showed; if either changed
since, nothing is recorded. Leads treat a
`via: "slack"` message as unable to approve gated actions.

Every reply is an event (`notify.slack_reply`) with what it did and its length, never its text. A gate closed from
Slack is recorded with `via: "slack"`.

## What Last error means (CC-106)

Settings shows `Last error` as `<what>: <line>`, and the same line is in each `notify.failed` event and the ccd log. ccd
writes only a name from a fixed list of failure classes and a fixed number, or a line it worded itself, never the
error's own text, so the line says which kind of failure it was and nothing more. `<what>` is where it happened
(`slack socket`, `slack dm`, `slack <channel>`, `slack reply`, `slack file`, `notify tick`, `notify event`, `ntfy`,
`release mail`). `<method>` below is the Slack method, such as `chat.postMessage`. Read it like this:

| Line | Meaning | What to do |
|---|---|---|
| `slack socket: InvalidStatus 403` (or another status) | Slack refused the socket upgrade | check the app-level token (`xapp-`) and that Socket Mode is on |
| `slack socket: ConnectionRefusedError 111`, `ConnectionResetError`, `ConnectionAbortedError`, `BrokenPipeError`, `ConnectionError`, `TimeoutError`, `OSError <errno>`, `PermissionError`, `FileNotFoundError` | the network dropped the connection | usually passes; ccd reconnects with backoff |
| `gaierror`, `herror` | the name did not resolve | check the server's DNS |
| `SSLError`, `SSLCertVerificationError` | the secure connection failed or the certificate was refused | check the server's clock and CA certificates; usually a network device in between |
| `slack socket: ConnectionClosedError 1011`, `ConnectionClosedOK`, `ConnectionClosed`, `EOFError` | Slack closed the socket (the number is its close code) | usually passes; ccd reconnects |
| `slack socket: InvalidURI`, `InvalidProxy`, `SecurityError`, `InvalidHandshake`, `ProtocolError`, `PayloadTooBig`, `WebSocketException` | Slack gave a socket address or answer ccd will not use. A redirect to an address that is not a WebSocket one also shows as `InvalidURI` | try again; if it repeats, tell the technical reviewer |
| `<method>: URLError`, `HTTPError`, `HTTPException`, `BadStatusLine`, `IncompleteRead`, `InvalidURL`, `RemoteDisconnected`, `LineTooLong`, `ResponseNotReady`, `CannotSendRequest`, `ContentTooShortError` | the request to Slack failed in transit | usually passes |
| `<method>: JSONDecodeError`, `ValueError`, `UnicodeEncodeError`, `UnicodeDecodeError` | Slack's answer could not be read, or a value could not be sent | try again; if it repeats, tell the technical reviewer |
| `<method>: HTTP 500` (or another status) | Slack answered with an error status | usually passes |
| `<method>: HTTP 429` or `<method>: rate limited` | Slack answered HTTP 429 and the retries ran out; only an HTTP 429 makes ccd wait and retry | passes; ccd waited at most 30 s before each of two retries |
| `<method>: failed` | Slack said no and gave no code | usually passes; if it repeats, tell the technical reviewer |
| `<method>: unreadable answer` | Slack's answer was not a JSON object | usually passes |
| `<method>: unexpected answer` | an answer ccd could not use: a field of the wrong type or form (a timestamp, a DM, file or upload id, a socket address, or a channel list whose `channels` is not a list or whose cursor or `response_metadata` has the wrong type). A channel list that repeats a page has its own row below. | try again; if it repeats, tell the technical reviewer |
| `slack dm: chat.postMessage: invalid_auth` (or `not_authed`, `token_revoked`, `token_expired`, `account_inactive`), or the same code from any method except `apps.connections.open` | Slack refused the **bot** token (`xoxb-`), which every call uses except opening the socket | put a new bot token (`xoxb-`) in slack.env |
| `slack socket: apps.connections.open: invalid_auth` (or `not_authed`, `token_revoked`, `not_allowed_token_type`, `missing_scope`) | Slack refused the **app-level** token (`xapp-`), which only opening the socket uses (it needs the scope `connections:write`) | put a new app-level token (`xapp-`) in slack.env |
| `slack <where>: <method>: missing_scope` | the token lacks a scope (files need `files:write`) | add the scope and reinstall the app |
| `slack <where>: <method>: not_allowed_token_type` | the call was made with a token of a type Slack does not allow for it; a scope does not change a token's type. (For a file upload ccd's thread note still says `files:write` is missing, whichever of the two codes came back) | check which token that call uses: the bot token (`xoxb-`) for every call except opening the socket, the app-level token (`xapp-`) for that; put the right type in slack.env |
| `slack <where>: <method>: not_in_channel` or `channel_not_found` | the bot is not in that channel | `/invite @CommandCenter` there |
| `slack <where>: <method>: ratelimited` (or `rate_limited`) | Slack's answer said `ok: false` with that error. ccd does not wait or retry for it (only an HTTP 429 does), so the call failed at once | usually passes on the next call |
| `slack <where>: <method>: unknown error` | Slack sent a code ccd does not list, so ccd shows no more of it | open Slack's status page and check the app's logs in Slack (Your Apps); ccd cannot show more |
| `slack file: file upload: HTTP 4xx` or a class name, `files.getUploadURLExternal: no Slack upload URL` | the file did not upload; its name and size were listed instead | see the scope rows above |
| `slack <where>: the bot is not in #<channel> (type /invite @CommandCenter there)` | the channel list was read to its end and the bot is not in that channel | `/invite @CommandCenter` there |
| `slack <where>: conversations.list: the channel list repeated a page, so reading stopped early` | Slack's channel list sent the same page under the same cursor ccd had already read, so ccd stopped instead of looping (a repeated cursor with a new page, or a repeated page under a new cursor, is read on); the channel was not found, which does not mean the bot is missing from it | try again; if it repeats, tell the technical reviewer |
| `slack <where>: no Slack tokens yet (slack.env)` | `slack.env` has no bot token | put the tokens in slack.env (setup step 2) |
| `slack <where>: Jay's Slack member ID is not in config.json yet` | `jay_member_id` is empty, so ccd cannot open Jay's DM | add it to config.json (setup step 3) |
| `slack file: not a file this lead sent` or `file too large to upload` | the file is not one this lead sent in Messages, or is over 50 MB; it was listed instead | none, or send a smaller file |
| `slack ...: <file> must be a plain file, not a link`, `<file> must be a regular file`, `<file> must belong to the user ccd runs as`, `<file> must be readable by its owner only (chmod 600)` | the token file (`<file>` is `slack.env`) failed ccd's safety check | fix the file: a plain file, owned by the ccd user, `chmod 600` |
| `<file> could not be read as text` | the token file (`slack.env`) is not valid text | write it again as plain text |
| `slack file: this file looks like it holds a password, token or key` | ccd found a secret in a text file and kept it on the server; its name was listed instead | none |
| `<what>: unexpected error` | a failure of a kind ccd does not list (a bug in ccd, or something new), so ccd writes no more | tell the technical reviewer when it repeats |
| `ntfy: <class>` (such as `TimeoutError`, `HTTPError`, `URLError`) | the phone push failed; this line is worded as before CC-106 | check the topic address and the network |
| `release mail: <app>: <reason>` | the release digest failed; worded as before CC-106 | see Release email below |

`<what>` says where it happened:

| `<what>` | Where |
|---|---|
| `slack socket` | the Socket Mode connection (opening it, reading from it, or its close) |
| `slack <where>`: `slack dm`, `slack cto`, or `slack <channel>` for each project channel | posting a message to Jay's DM or to a channel |
| `slack reply` | posting a reply in a thread, or handling a message that came from Slack |
| `slack agent reply` | posting an agent's answer to Jay's question |
| `slack channels` | re-reading the channel list after the bot was invited somewhere |
| `slack file` | uploading a lead's file |
| `notify tick`, `notify event` | ccd's own notifier loops (needs, summaries, events) |
| `ntfy` | the phone push |
| `release mail`, `release mail test` | the release digest, and the test mail from Settings |

The log has the same failure as one JSON line (`{"msg": "notify failed", "what": …, "error": …}`). If the event could not
be stored (the disk is full, say) a second line says `notify failed: event not stored` with the class of that failure.
A failed reply to an agent's question logs `notify: agent reply failed: <class>`.

Slack's own codes are shown only when they are one of these: `missing_scope`, `not_allowed_token_type`, `invalid_auth`,
`not_authed`, `account_inactive`, `token_revoked`, `token_expired`, `no_permission`, `access_denied`,
`restricted_action`, `team_access_not_granted`, `org_login_required`, `channel_not_found`, `not_in_channel`,
`is_archived`, `cannot_post_to_channel_type`, `thread_locked`, `message_not_found`, `user_not_found`,
`users_not_found`, `cannot_dm_bot`, `user_disabled`, `invalid_arguments`, `invalid_arg_name`, `invalid_array_arg`,
`invalid_charset`, `invalid_cursor`, `invalid_form_data`, `invalid_limit`, `invalid_post_type`, `invalid_types`,
`missing_post_type`, `no_text`, `msg_too_long`, `too_many_attachments`, `file_not_found`, `file_deleted`,
`invalid_file_id`, `invalid_name_specials`, `ratelimited`, `rate_limited`, `fatal_error`, `internal_error`,
`service_unavailable`, `request_timeout`, `method_deprecated`, `deprecated_endpoint`, `team_added_to_org`. Any other
code is `unknown error`.

ccd's log has no traceback for these failures, by design: a traceback would carry the text.

## Release email (CC-078)

One digest email per live app, to you only, 24 hours before its release window (default Tuesday 22:00 Winnipeg for the
Wednesday 22:00 window), whatever quiet hours say. Three headings: Scheduled this release, Verified in production since
last digest, Held. Every line starts with its ticket key. It is off until you switch it on, and it never deploys anything.

1. Create `~/.config/command-center/mail.env`, mode 0600, owned by the user ccd runs as:

   ```
   MAIL_HOST=smtp.your-provider.example
   # 465 (implicit TLS) or 587 (STARTTLS); nothing else is accepted
   MAIL_PORT=465
   MAIL_USER=...
   # an app password, not your main one
   MAIL_PASSWORD=...
   MAIL_FROM=ccd@your-domain.example
   # exactly one address
   MAIL_TO=you@example.com
   ```

2. Settings > Notifications > Slack and phone: Release email On (Developer Unlock), then Send a test. The row says what is
   missing until the file is usable. A due digest is held, not lost, while the file is wrong: fix it before the window starts.
3. A project gets a digest only while it is marked live (Release window).

Read the ledger: `sqlite3 ccd.db "select value from kv where key='release_mail:<project>'"`. Each row has `state`:

| state | meaning |
|---|---|
| `sending` | written before the SMTP call; a row still `sending` when ccd starts is closed as `failed` + `uncertain` |
| `delivered` | the server accepted the message (250 after DATA); never sent again |
| `failed` | the first failure before DATA is retried once, 300 s or more later and only before the window starts |
| `failed` + `uncertain` | the connection broke during or after DATA, so the message may have gone: never retried, and Jay sees an alert ("may not have been sent"). Check the inbox before sending it by hand |

A failed digest raises the alert `mail:<project>:<window>` until a later digest is delivered or Release email is switched
off, and each failure is a `notify.failed` event. Changing the window within the mailed release sends nothing more; a
window moved to a later day after the mailed one ended gets its own digest.

### Pull an item by Slack (CC-088)

With Slack and Release email on, each delivered digest is followed by one DM per app listing its Scheduled items,
held until quiet hours end (07:00 Wednesday for the Tuesday 22:00 digest). Reply in that message's thread with ticket
IDs only (`GYST-12`, or `pull GYST-12, GYST-13`): all of them must be in that list, or nothing is pulled. ccd answers
in the thread. A pulled item is held for the next release: Go Live leaves it out of what it approves and shows it
under "look at these first" with "pulled from this release: its code still ships until reverted". Its code is on main,
so revert it before Go Live if it must not ship. A pull lasts until the app's next digest. It is refused after the
window ends or once Go Live was sent. Anything else typed there (ok, approve, deploy, add) does nothing.

Each pull, and each urgent live deploy you approve after the digest, sends one correction email ("Correction: <App>
release <time>", threaded under the digest) while Release email is on and the window has not ended; at most 10 per
digest. Ledger fields on the digest's row:

| field | meaning |
|---|---|
| `slack` | the list's post: `state` `posting` (written before the post), `posted` (with `channel` and `ts`), or `failed` (retried once after 300 s; `uncertain`, never re-posted, when ccd stopped during the post or Slack's answer cannot be trusted: a 200 whose `ok` is neither exactly `true` nor exactly `false`, a missing or malformed `ts` on `ok`, or an empty or non-object body. Definite, so retried once: an explicit `ok:false` (with or without an error code), an HTTP 4xx, and a 429 that is still there after its two retries (the call waits the `Retry-After`, held to 0..30 s, and retries a 429 twice before it gives up). Uncertain, so never re-posted: a timeout or connection error, an HTTP 5xx, and the answers above). A final failure raises `mail:<project>:<window>:slack` ("pulls by Slack unavailable") |
| `slack.shown` | informational only: the keys the Slack list showed (empty when it said "too many" or the post did not finish). No code reads it; what can be pulled is the digest's `listed.scheduled` |
| `pulls` | `{KEY: {at, by: "jay:slack"}}` |
| `corrections` | `[{n, keys, urgent, state, uncertain, attempts, at, sentAt, messageId, error}]`, with the digest's states and retry rules; a failure raises `mail:<project>:<window>:c<n>` |

A message from anyone else in a release list's thread is dropped: nothing changes and nobody is told. Nothing is posted
in quiet hours: a list is posted when they end, and your own reply sent during them still pulls but gets no answer in
the thread. A list that does not fit one Slack message says "too many" and lists none (use Command Center); you can still
pull any item the emailed digest listed by replying with its ticket ID, and a key that was not in the digest is refused. A pull is refused while any Go Live is being sent. A list post whose outcome is unknown is never
re-posted: its alert says "may not have been posted".
