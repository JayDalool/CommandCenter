# ccd API (P2 surface, extended in P4B)

Base: `http://127.0.0.1:7777`. Every request needs `Host: 127.0.0.1:7777` (or
`localhost:7777`). Everything except `/api/health` needs `X-CCD-Token: <token>`
(the WebSocket may instead offer it as a subprotocol, `ccd-token.<token>` next to
`ccd.v1` — what the UI does — or, for older clients, `?token=`). Every write
(POST/PATCH) needs `Content-Type: application/json`. A browser `Origin`, if sent,
must be the same origin. Responses are JSON with `Cache-Control: no-store`.

## Reads

| | |
|---|---|
| `GET /api/health` | `{ok, build{id,commit}, herdr{ok,connected,protocol,lastEventAt,lastSnapshotAt,reconnects,resyncs,eventsReceived,warning}, gh{ok,projects{key:{asOf,error}}}, git, host, tasks, gates{open,last}, seq, uptimeS, version, pid, calls{gh,git,…}, dbBytes, lastPollAges}` — no token. `build` (CC-125) is the live UI build from the `current` link: `id` is its folder name (`<stamp>-<rev>`), `commit` the rev; both `null` when no release names one. `gates` is two integers: `open` = open owner gates (the gate rows of Needs Jay; questions are not counted), `last` = id of the newest `pipeline.gate_opened` / `pipeline.blocked` event in the append-only `ticket_events` (0 when none; it only grows). The launcher reads them to show a tray notice; no keys, titles or reasons |
| `GET /api/state` | full bootstrap: `seq` (the log position this state reflects), `latestSeq`, `agents[]`, `coordinators{samvision,gauzemate,gyst,mfe}`, `projects[]`, `needs[]`, `blocked[]`, `stale[]`, `alerts[]`, `host`, `sources`, `totals`, `herdr_error`, `brief`. Superset of the legacy board snapshot. `503` while warming up |
| `GET /api/activity?limit=100&before=<seq>&kind=&project=` | event history, newest first; `?since=<seq>` returns oldest first |
| `GET /api/agents/{id}/tail?lines=40` | on-demand pane output (1–200 lines). `id` is a pane id (`wE:p2`) or canonical name (`samvision`). Credential-shaped strings redacted; never stored |

Agent: `{id, agent_name, project, role (coordinator|lane|command-center|other), status (idle|working|blocked|done|unknown), live, cwd, workspace, session_id, blockedSinceMs, blockedForMin, context: null}`.
`context` is the deferred token meter: always `null`, rendered as `—`.

P4B additions to `/api/state`: `workspaces[]` (herdr workspaces → tabs → panes
with `rect`, agent name, role, status, project, cwd — never terminal titles),
`worktrees{project: [paths]}`, `host.procs[]` (pid, comm, RSS MB — never command
lines), `host.containers[]`, `host.claudeCount`, `sources.tasks`,
`totals.tickets{status: n}`, PR rows gain `review`, `mergeable`, `branch`,
`updatedAt`, and `needs[]` gains `kind: "ticket"` items (`ref` = key, `flags`,
`status`, `since`).

## Live events

`WS /api/events?since=<seq>`

- no `since` → `{"type":"hello","seq":N}`, then live events
- `since` inside the retained log → every event after it, in order, then `{"type":"replay_done","seq":N}`, then live
- `since` outside the log, or a client that falls behind → `{"type":"events_lost","seq":N}`: refetch `/api/state`, reconnect with its `seq`
- every 20 s idle: `{"type":"ping","seq":N}`
- events: `{"type":"event","event":{seq, at, source, kind, severity, project, agentId, ref, text, data}}`

Kinds: `agent.started|exited|state_changed|blocked`, `pr.opened|closed|ci_changed`,
`ci.main_changed`, `task.stage_changed`, `jay.action_required`,
`alert.raised|cleared`, `host.container_down|oom_kill`,
`daemon.started|stopped|herdr_connected|herdr_lost|github_failed|github_recovered`,
`action.answer|focus|ack|dispatch|failed`,
`task.created|updated|commented` (ref = ticket key; data.kind = field),
`task.pipeline` (ref = ticket key; data.kind = the pipeline step, e.g. `pipeline.started`,
`pipeline.worktree_removed` — the DONE ticket's worktree was removed after ccd's git poll found it
clean and fully pushed; `pipeline.worktree_kept` — it was kept, data.reason says why, recorded once
per reason, not every poll), `milestone.added|changed|done|removed` (data `{id, track, state}`, never the title),
`logo.changed|removed` (project only).

Client recipe: `GET /api/state` → keep `{state, seq}` → `WS ?since=seq` →
apply events; on `events_lost` or disconnect, repeat.

## Actions (the complete list)

| | body | rule |
|---|---|---|
| `POST /api/action/answer` | `{agentId, text}` | agent must be **blocked** right now (re-checked against herdr); text is 1–2000 printable chars, one line. Typed + Enter |
| `POST /api/action/focus` | `{agentId}` or `{workspaceId}` or `{tabId}` | herdr `agent.focus` / `workspace.focus` / `tab.focus`; changes no layout |
| `POST /api/action/ack` | `{alertId}` | acknowledge an active alert |
| `POST /api/action/dispatch` | `{project, taskId, verb, note?, overBudgetOk?}` | `taskId` may also be an existing ticket key of that project (then plan→RESEARCHING, implement→IN_PROGRESS when accepted); coordinators only (`samvision`, `gauzemate`); canonical name only; idle/done only; verb ∈ plan, implement, review, verify, continue, stop; the dispatch skill's message and non-authorisation preamble verbatim |

Every action is written to the event log before it runs (an answer's text is
not stored, only its length). Errors: `400` bad input, `401` token, `403`
host/origin, `404` unknown target, `409` wrong state, `415` not JSON, `429`
too fast, `502` herdr refused, `503` herdr unreachable.

**Not in the API, by design:** merge, deploy, production commands, `--apply`,
secrets, Docker, destructive git, worktree removal by request, config or rule changes,
issue creation, starting or stopping agents. (ccd itself removes a DONE ticket's clean,
fully pushed worktree after its git poll; there is no route for it. See the `pipeline.worktree_*`
events below.)


## Tickets (P4B)

| | |
|---|---|
| `GET /api/tasks?project=&archived=1` | `{tickets[], projects[{key,name,prefix,nextNumber,legacyPrefixes[]}], meta{statuses, offPipeline, priorities, types, roles, flags, relationKinds, schemaVersion}, seq}`. Tickets are compact (no description). `prefix` is the live one (GauzeMate: `GZ`); `legacyPrefixes` are retired ones whose keys still resolve (`GM`) |
| `GET /api/development?project=` | `{rows[], seq, gitAsOf, stages[], notes[]}`. One row per ticket with development work or in flight: `{key, project, title, status, branch{name,evidence,exists,commits,head,at,countOk}, prs[], pr, commits, ci, review, merge, verify, deploy, roles{planner|implementer|reviewer|verifier: {model,at}}, pipelineReview{verdict,head}|null}`; `roles` holds only recorded roles (`{}` when none). Associations use strong evidence only (see ARCHITECTURE.md); `deploy` is always `null` because ccd observes no deployments |
| `POST /api/tasks` | `{project, title, description?, status?, priority?, type?, assignee?, agentRole?, parent?, branch?, labels?, flags?, needs_jay?…, dueAt?, estimate?}` → 201 ticket. Anything else is 400 |
| `GET /api/tasks/import-preview` | read-only migration preview (see ARCHITECTURE.md) |
| `GET /api/tasks/{key}` | ticket + `relations{blocks, blocked_by, related, duplicates, duplicated_by}`, `subtaskList`, `links`, `comments`, `timeline` (audit rows: actor, kind, field, from, to, trigger) |
| `PATCH /api/tasks/{key}` | any of the create fields plus `archived`, `agentPaneId`, `agentSessionId`; `labels` replaces the set; flags as booleans or `flags{needs_x: bool}`. CC-116: a status change settles in the same transaction (`Pipeline._settle`): a ticket that went through VERIFYING with no recorded merge of its reviewed PR and is moved back to an earlier stage loses its code approval and Jay's merge OK (`pipeline.not_ready`, `spent`), and a Ready to Merge one returns to In Review as `system:automation`. The ticket the reply carries is the settled one. The user check stays (D2). |
| `GET /api/tasks/{key}/context` | `{ticket, parent, brief, coordinator, dispatchable}` — the agent brief |
| `POST /api/tasks/{key}/comments` | `{body}` (multi-line allowed, ≤ 20 000 chars) |
| `POST /api/tasks/{key}/relations` | `{kind: blocks|blocked_by|related|duplicates, target, remove?}` |
| `POST /api/tasks/{key}/links` | `{provider: github\|legacy\|url, kind: pr\|issue\|legacy_id\|commit\|url, ref, url?, title?, remove?}`. CC-073: `kind: pr` (the default when `kind` is missing or empty), added or removed, is the lead's (`agent:coordinator`) or Jay's: any other agent gets 403 (`a PR link is the lead's or Jay's: the lead pins it (pipeline_cli link KEY --pr owner/repo#N)`). A refusal leaves the ticket's links, its audit history and the `task.updated` event stream unchanged; the global request audit still records the refused request. The actor is self-asserted in `X-CCD-Actor`, so this stops an agent that names itself, not one that omits the header (recorded as jay). Other kinds are open to every actor |

Assignee strings: `jay`, `role:COORDINATOR|PLANNER|IMPLEMENTER|REVIEWER|VERIFIER`,
`agent:<name or pane id>`. Optional header `X-CCD-Actor: agent:<name>` records an
agent as the actor (default `jay`); it is self-asserted. Since PR 7 an agent may add
`X-CCD-Actor-Token: cca_…` (issued by Jay) so the audit trail records the write as verified; it is
not required yet. Since tasks.db v11 new tokens are typed (`cca_a_…` agent, `cca_s_…` service) and may be bound to
one project; `python -m ccd.pipeline_cli` sends `$CCD_ACTOR_TOKEN` (or the file named by `$CCD_ACTOR_TOKEN_FILE`) automatically. A pipeline step body may carry `usage {model, inputTokens, outputTokens,
cacheReadTokens?, cacheWriteTokens?, ref?}`, recorded as reported usage (shown by source, not added to totals); a bad one is ignored.

Still not in the API: deleting a ticket (archive instead), applying the import,
closing or editing GitHub issues.


## Workspace (go-live)

DEV = also needs `X-CCD-Developer: <session>` from `/api/developer/unlock`. File writes (`/api/files/save|upload|mkdir|rename|duplicate|remove`,
`/api/scm/*`), `/api/action/prompt` and the terminal additionally need the token typed within 8 h on a remembered device: past that they
answer 403 `{error, reenter: true}` (the terminal closes with 4412), and `POST /api/developer/unlock` with the same
session re-opens them.

| | |
|---|---|
| `GET /api/workspace/projects` | `{projects[{key,name,prefix,root,exists,branch,github{owner,repo,slug,url},coordinator,coordinatorState{state,how,candidates[{paneId,sessionId,status}]}}]}`. Roots come from `ccd/registry.py` only. `state` is `ready`, `found` (one unnamed Claude at the root: adopt it), `multiple` (pick one) or `none`, from the one resolver `ccd/coordid.py` |
| `GET /api/tasks/{key}/work` | The ticket's durable pipeline state in one object: `stage`, `stages[]`, `plan`, `planState`, `policy`, `gate`, `roles`, `branch`, `worktree`, `prs`, `review{verdict,head,cycles}`, `verification`, `merge`, `handoff`, `blocked`, `findings[]` (plans/TICKET-PIPELINE-V1.md), and the delivery flow's `size`, `requirements`, `criteria`, `planReview`, `planReviews`, `userCheck`, `closing`, `flow`, `handoffs` (see **Delivery flow** below) |
| `POST /api/tasks/{key}/work/{op}` | One pipeline step, recorded as `X-CCD-Actor` (`agent:<role>`): `plan {plan}`, `link {pr}` (pin the ticket to its one PR, CC-071), `start {branch, worktree}`, `review {verdict, head, findings}`, `verify {result, evidence}`, `handoff`, `block {reason}`, `role`, `finding`. `confirm {gate}` closes an owner gate and needs Jay AND Developer Unlock. `confirm {gate: "merge"}` is also refused (409, nothing written) while the ticket's user check does not count (CC-116), and the refusal names the way out for a Ready to Merge ticket: the lead's rework and a new commit, Jay moving it to In Review in HQ for a check, or dropping the label that put a check on its route; with no criteria, the lead's replan. CC-075: once a ticket's reviewed PR has merged, `review {…}` and `user_check` on any other PR of that ticket are refused with 409 before anything is written; the message names the merged PR and `intake --parent <KEY>` (a child names its parent). A fix after a failed verification of that merge is the one exception and stays on the ticket. The merge record in the work payload gains `merge.reviewed` (bool) and `merge.reviewedPr` (the anchor: the latest reviewed delivery PR; an unreviewed merge does not change it). CC-117: the merge record also gains `merge.head` (the PR head GitHub reported, or null) and `merge.allowedBy`: `jay:ui` or `jay:slack` (Jay's live merge OK, a recorded approval and Jay's stamped confirm all name this PR and head), `ccd:low-risk` (ccd merged it itself), `nobody`, or `unknown` (no head). The `pipeline.merged` event carries the same `head` and `allowedBy`, and the `pipeline.gate_confirmed` event of a merge confirm now also carries `pr` and `head`; a confirm written before that has neither and records `nobody`. A merge with `nobody` or `unknown`, or without a recorded approval, writes one `pipeline.unreviewed_merge` (`{pr, head, allowedBy, reviewed}`) per PR and head, in any case, on every merge path. Nothing here changes any gate or status. Agents use `python -m ccd.pipeline_cli` |
| `POST /api/coordinators/adopt` | DEVELOPER. `{project, sessionId}` binds that EXISTING Claude (a live one at the project root) as the coordinator; recorded by session id in `state/coordinator-bindings.json`, so a title change or a new pane id never breaks it. Never starts, resumes, renames or types into Claude |
| `GET /api/files/list?project=&path=&git=1` | one folder: `{entries[{name,kind,size,mtime,protected,link,git?}], crumbs, truncated}`; `.git` never listed |
| `GET /api/files/read?project=&path=` | `{kind: text|binary|large, text, sha, size, mtime, mode}`; text ≤ 2 MB UTF-8 |
| `GET /api/files/download?project=&path=` | the file, `application/octet-stream`, attachment |
| `POST /api/files/save` DEV | `{project, path, text, baseSha|null}` → atomic save; 409 if changed since `baseSha`, or if `null` and the name exists |
| `POST /api/files/upload?project=&dir=&name=&conflict=fail|replace|rename` DEV | raw `application/octet-stream`; 409 `{exists:true}` on a clash; 413 over the cap |
| `GET /api/attachments?owner=ticket|project&key=` | `{attachments[{id,name,size,sha256,uploadedAt,uploadedBy}]}` |
| `POST /api/attachments?owner=&key=&name=` DEV | raw `application/octet-stream` |
| `GET /api/attachments/{id}/download` | always `application/octet-stream`, attachment, sandboxed |
| `DELETE /api/attachments/{id}` DEV | remove (audited) |
| `GET /api/developer` | `{active, expiresIn, remembered, reenterIn, configured, tokenFile}` for this tab's `X-CCD-Developer` session. `reenterIn`: seconds the terminal and file writes stay open without typing the token again (0 = ask for it) |
| `POST /api/developer/unlock {token, remember?, label?}` | → `{session, expiresIn, remembered, idleLimit, reenterIn}`. `remember: true` = this device for 30 days, no idle limit (`idleLimit: null`); otherwise 8 h with a 2 h idle limit. `label` names the device in Settings (else a guess from the User-Agent). Sent with a live `X-CCD-Developer` session that is or becomes remembered, it re-proves that same session (same id back) instead of adding a device. `reprove: true` ONLY re-proves the live remembered session named by `X-CCD-Developer` (never creates one or changes its kind; 409 `{ended: true}` if it is gone or not remembered). 400 if `remember`/`reprove` is not a boolean; 403 wrong token; 429 after five wrong tokens in five minutes |
| `POST /api/developer/lock` | end this tab's session |
| `POST /api/developer/lock-all {}` DEV | **Lock all devices**: every session everywhere ends, this one included, and unredeemed sign-in codes → `{ended}` |
| `GET /api/developer/devices` DEV | `{devices[{id, label, kind: plain\|ssh\|remember, remembered, createdAt, lastUsedAt, expiresAt, current}]}` (epoch seconds; never a session id) |
| `POST /api/developer/handoff {token}` | SSH sign-in, used by `scripts/cc-session` (as jay): ccd token + developer token → `{code, expiresIn: 120}`; the code is single-use and the session lasts 12 h |
| `POST /api/developer/redeem {code}` | **No ccd token** (Host/Origin checked, JSON only): the code, once → `{token, session, expiresIn}`. Wrong/reused codes are refused (403), never counted |
| `GET /api/development/{key}/commits` | `{branch, base, branchUrl, commits[{sha,short,message,author,at,url}]}` |
| `GET /api/desktop/launcher` · `GET /api/desktop/launcher/download` | Windows launcher metadata (`version, sha256, commit, built_at, size`) and the exe |

Every GitHub URL ccd returns (repo, PR, issue, commit, branch) is rebuilt from
the project's registry identity on `https://github.com`; a stored URL string is
never trusted.

## Control room (plans/COMMAND-CENTER-CONTROL-ROOM.md, tasks.db schema 5)

| | |
|---|---|
| `GET /api/tasks` · `GET /api/tasks/{key}` | every ticket row also carries `needsTriage` (true for a BLOCKED ticket with no open question that names no next step and owner: `Pipeline.triage_needed`, the one check behind work mode's triage line and `pipeline_cli tasks`' TRIAGE TODAY mark), `gate`, `gateReason`, `openQuestions`, `deploy{env,requestedAt,approvedAt,result}` and `visibleStage` — one of `Planning · Implementing · Reviewing · UI Testing · Verifying · Ready to Merge · Deploying · Needs Jay · Blocked · Closed` (`pipeline.visible_stage`). `meta.visibleStages` lists them |
| `GET /api/tasks/{key}/work` | adds `questions[]` (`{id,batch,position,text,kind: text\|choice\|yesno,options,answer,answeredAt}`), `openQuestions`, `evidence[]`, `writer`, `checkpoint`, `deploy`, `released`, `visibleStage`, `session{state: ready\|multiple\|none, paneId, status}` (the task Claude session, `coordid.task_session`), `project`; a step Jay takes returns `nudge{delivered, reason}` when it told the task session |
| `POST /api/tasks/{key}/answers` | Jay **and** Developer Unlock. `{answers: [{id, answer}], scopeChange?}` → `{work, complete, delivered, deliveredTo, reason, replanned}`. Answers are stored once each; when the last open one is answered, the answers go to the SAME task Claude session (herdr `agent.prompt`, idle pane only) with the scope guard. `scopeChange: true` first sends the ticket back to Planning. `answers: []` re-sends the latest answers. Never starts a session. **No task session** (`work.session.state` none, e.g. a question asked from the lead's own pane with `--role coordinator`): the answers go to the project's lead as a Messages message (`deliver_to_lead`, `ref` = the ticket, the usual fixed nudge). The result's `deliveredTo` is `"task"`, `"lead"` or null; `delivered` is false with a `reason` when the lead is offline or paused (the message waits in Messages) or Messages is off. Event `task.pipeline` kind `pipeline.answers_delivered` carries `deliveredTo` |
| `POST /api/task-room/ask` | Fresh Developer Unlock. `{project, ticket}` → `{ok: true}`. ccd resolves the current lead and sends a fixed request to start the ticket in a new Claude pane. Unknown projects or tickets return 404. A ticket in another project or an unavailable, ambiguous or busy lead returns 409. |
| `POST /api/tasks/check` | Jay **and** Developer Unlock. `{project, copy?, overBudgetOk?}` → `{ok, project, coordinator, openTasks, text?}`. **The task check**: one fixed message (`daemon.TASK_CHECK_TEMPLATE`, with the project's open tickets) to the project's idle coordinator Claude, asking it to compare them with the repo and every .md file that held tasks, propose stale ones (`stale`), add missing ones (`pipeline_cli add`, Inbox, label `task-check`) and ask about unclear ones. It changes no code and never cancels. 409 when the coordinator is not identified or busy. `copy: true` sends nothing and returns the message to paste into any Claude in that repo |
| `POST /api/tasks/night-shift` | Jay **and** Developer Unlock. `{project, copy?, overBudgetOk?}` → `{ok, project, coordinator, text?}`. **Night shift / away mode**: `server/ccd/skills/night-shift/SKILL.md` (the same file Claude's `/night-shift` skill links to, `scripts/install-claude-commands.sh`) to the project's idle coordinator: finish work in progress, fresh reviews, merge only where no gate is open, verify, plan/research, start new work only when `start` allows; never deploy; a morning report in `~/command-center/night-shift/<project>/<date>.md`. `copy: true` returns the text instead. **Supervisor** (`ccd/nightshift.py`, `Daemon.night_loop`, every 60 s): an idle coordinator (3 min) gets one fixed reminder at most every 10 min (`nightshift.NUDGE_WITH_REPORT` when this shift's report exists, `NUDGE_NO_REPORT` when not). A reminder counts only once it was delivered to an idle pane whose input line is empty (best effort: ccd reads the pane's text and skips, uncounted, when the prompt line holds text or cannot be parsed). Hard stops, whatever the coordinator does: **6 reminders per shift** and the **morning cutoff** (first 07:00 local after the start; `CCD_NIGHT_CUTOFF=HH:MM`; it also ends the shift with herdr down and types nothing). `Status: complete` ends the shift, and so do 3 reminders in a row with no progress. Progress is only a ticket of the project changing or the report being rewritten: seeing the coordinator "working" is not progress. State: `~/command-center/night-shift/.state.json` |
| `POST /api/tasks/ui-test` | Jay **and** Developer Unlock. `{project, copy?, overBudgetOk?}`. **A UI test run, on request only**: `skills/ui-test/SKILL.md` (Claude's `/ui-test`) to the project's idle coordinator, with its fix mode (registry `ui_fix`: `ask` — the default, Jay decides every finding — or `auto`). Claude tests the user-visible features merged since the last run with Playwright against a local/preview app (never production; SamVision text snapshots only), keeps the tests (one PR, repo merge rules), and writes `~/command-center/ui-tests/<project>/<YYYY-MM-DD-HHMM>/report.md` + `findings.json`. Paused projects refused |
| `GET /api/ui-tests` | per project `{paused, fixMode, runs[], latest{run, status, report, summary, findings[{id, severity, title, feature, steps, expected, actual, evidence, decision}]}}`. `findings.json` is validated field by field (`uitests.clean_findings`) |
| `POST /api/ui-tests/decide` | Jay **and** Developer Unlock. `{project, run, finding, decision: fix\|skip}`, once per finding. fix: a BUG ticket `UI: <title>` labelled `ui-finding` (priority by severity) enters the pipeline; skip: recorded in the run's `decisions.json` |
| `GET /api/qc/cards` | HQ QC (CC-122). `{live: {stamp, sha}, cards[]}`. **Who is a card**: a Command Center ticket that has a line in `docs/jay/UI_TESTS.md` (what Jay must check) and a merged PR whose merge commit is in the commit web/current serves (`git rev-list`, one call per release, cached). Release time: the earliest kept release that has it; a ticket only in the oldest kept release reads `on or before <stamp>` (releases older than the kept six are not known). Each card: the plan summary (`changed`), `evidence.userCheck` (the recorded user check, or `no user check recorded`), screenshots and links, the feature link (the UI_TESTS line's), `ticketLink`, `result` open/pass/fail, `note`, `sent` (the lead got the fail), `closed`. Runs off the event loop. Read only |
| `POST /api/qc/decide` | Jay **and** Developer Unlock. `{key, result: pass\|fail, note}`. Only a card can be decided (409 otherwise). A pass closes the card. A fail needs a note (at most 500 characters, refused if longer), is kept as a `qc.fail` ticket event, and goes to the project's lead once through Messages with the ticket link. Delivered means the lead got it (`nudged` or `queued`): then a `qc.sent` event is recorded, and a second fail is refused (409). If the lead is offline or paused (`lead-offline`, `lead-paused`), or Messages is off, nothing is marked sent, and the fail can be sent again. The reply says the `lead` result and `sent` |
| `GET /api/profiles` | **Project Operating Profiles** (`enforced.plan_tiers`, `enforced.tier2_paths` and `enforced.tier1_exts`, `enforced.tier1_folders` and `enforced.tier1_not` are present only for GYST and Command Center, CC-082, and must equal the registry; the other projects omit all of them) (`policy/`, `ccd/profiles.py`), read-only: `{fingerprint, problems[], projects: {key: {file, sha256, valid, errors[], drift[{field, profile, registry}], mode, decisions[], learning, enforced{merge, night, paused, ui_fix, plan_tiers?: "on"\|"off", tier2_paths?: [glob], tier1_exts?: [ext], tier1_folders?: [folder], tier1_not?: [folder]}, target{…}, capabilities{health_checks, auto_rollback}}}, decisions: {D-NNN: {id, date, decided_by, projects, question, decision, rationale, rules, reconsider, supersedes, valid}}}`. `enforced` mirrors what the registry makes ccd do today (any difference is `drift` and an alert); `target` is Jay's agreed policy and is **not enforced** (decision D-008). There is no write route: policy changes in the repository, by Jay |
| `GET /api/autonomy` | **Autonomy Engine, shadow mode** (`ccd/autonomy.py`, D-008, ADR 0008), read-only: `{mode: "shadow", engine, available, policy, total, agree, disagree, counts: {project: {action: {total, agree, pairs{"observed->engine": n}}}}, missing: {fact: n}, disagreements[{id, at, key, project, action, observed, engine, rule, reasons[], missing[]}], older}`. Counts and disagreements are for the current engine version (`engine`) only; `older` is how many rows an earlier engine version recorded (left out: v2 fixed verdicts v1 got wrong). `action` is plan, merge or deploy; outcomes are auto, jay or refuse. The engine's answer is recorded and never acted on |
| `GET /api/decisions` | **Decision and Approval records** (`ccd/ledger.py`, tasks.db v7), read-only. `?project=` filters both, `?state=pending|approved|rejected|consumed|void` filters approvals, `?limit=` (≤ 500). `{available, decisions[{id, ref, project, key, question, options, decision, rationale, decidedBy, via, reconsider, decidedAt, supersedes, source: policy|question, sourceRef, sha256, current}], approvals[{id, project, key, subject: plan|merge|ui|deploy|failure, subjectHash, action, state, reason, requestedAt, requestedBy, expiresAt, overdue, decidedAt, decidedBy, via, consumedAt, voidedAt, voidReason}], counts{state: n}}`. A mirror of the gates (which still decide); nothing writes these over HTTP |
| `GET /api/inbox` | **Needs You v2** details (`ccd/inbox.py`), read-only: `{available, error?, items{"<kind>:<project>:<ref>": {approval?{id, project, gate, subjectHash, requestedAt, expiresAt, overdue}, engine?{engine, observed, rule, agree, at}, precedents?[{questionId, question, precedents[{id, project, key, question, decision, decidedAt, decidedBy, reconsider}]}]}}, orphans[], counts{approvals, overdue, precedentHits, orphans}}`. The queue itself is `state.needs`; precedents are shown, never applied |
| `GET /api/audit` | **Audit trail** (`ccd/audit.py`, tasks.db v9), read-only. `?actor=` `?verified=0\|1` `?limit=` (≤500) `?full=1` (walk the whole hash chain; otherwise only rows added since the last good check) → `{available, events[{id, at, actor, verified, via: developer\|token\|none\|system, tokenActor, method, path, status, project, ref, bodyKeys[], summary, profileHash}], summary{since, total, byVia{}, unverifiedJay, agentUnverified, mismatch, wouldRefuse, service (service-token writes with no actor header, left out of the other counts)}, chain{ok, checked, brokenAt}, identity{since, total, wouldRefuse, missingHeader, byReason{}, byResolved{}, enforced: false}, identityChain{ok, checked, brokenAt}, identityErrors, identityShadow}`. Each event recorded while `config.json` `"phase2_identity_shadow"` was true (tasks.db v11) also carries `identity{assertedActor, resolvedActor, via, tokenKind, tokenFingerprint, tokenProject, wouldRefuse, reasons[missing_header\|unverified\|asserted_mismatch\|jay_without_unlock\|project_mismatch], enforced: false}` (else `null`). Bodies are never stored. 400 bad `verified`/`limit` |
| `GET /api/usage` | **Token metering** (`ccd/meter.py`), read-only. `?days=` (1–90, default 14) → `{available, days, since, pricesAsOf, note, total{replies, input, output, cacheRead, cacheWrite, costUsd, unpriced}, byProject[], byModel[], byDay[], byTicket[], bySource[], budgets[{project, monthlyUsd, monthlyTokens, spentUsd, spentTokens}], budgetWeek}`. Cost is an estimate at list prices. Weekly budget holds are off by default. **`budgetWeek`** (CC-064 a; present even when `available` is false, and with the onboarding groundwork off): the weekly budget, `{enabled, currency: "USD", estimate: true, note: "Estimate, not your bill", weekStart, weekEnd, weekKey, stale, meter{lastReadAt, stale, staleAfterSeconds}, holds{on}, settings{weekUsd, weekTokens, shares{app: whole %}, week{weekday, hour, tz}}, lines[{scope: account\|app, key, name, share, limitUsd, limitTokens, spentUsd, spentTokens, pct, level, reached, holdLevel, release, currency: "USD", estimate: true, weekKey}], apps[{key, name, paused}], defaultWeek, changedAt, changedBy}`. `enabled` is false and `lines` empty until Jay saves a budget: no budget by default. `weekKey` and `settings` are present only once a budget is saved. While the task system is off the reply carries only `enabled` (false), `holds`, `lines` (empty), `apps` (empty), `currency`, `estimate` and `note`. The week runs from Jay's reset (weekday, hour, tz; default Monday 00:00 America/Winnipeg), cut in that local time, so DST weeks are 167 or 169 hours. The account line counts all measured usage against `weekUsd`; an app line counts that app's measured usage against `share`% of it (cents, half up). `level` is 0, 50, 80, 95 or 100, and 0 while `stale` (the meter has not read the logs for 15 minutes: spend is unknown); `reached` is the level the spend alone has reached. A level alerts once per line per week (50, 80, 95, 100; a jump posts only the highest): changing the amount, tokens or a share never re-arms it, but changing the reset day starts a new week, so a level may post again then, and changing the reset hour on the reset day (between the old and the new hour) may post a level once more for that week (Jay's answers 414 and 431). Once a budget is saved, the weekly sum runs synchronously on ccd's event loop whenever the week's report is built (usage reads, a saved change, the alert check): each priced usage row is read and added one by one in Python (unpriced rows' tokens are summed in SQL), once for the account line and once for each app line. Its cost, about 0.3 s at 100,000 usage rows in the week and about 3 s at 1,000,000 (Codex's measurements), during which ccd answers nothing else, is an accepted limit (CC-064, answers 446 and 450; docs/SECURITY.md). Limits of the alerts (CC-064, Codex round 2; see docs/SECURITY.md): a post that fails at the last reading before the weekly reset is lost, not retried after it; a Messages row saved but not read back can be posted a second time on the next tick; ccd keeps retrying the alert record (the `budget.alert` event) even while the meter is stale, and Slack gets it only where ccd's Slack routing sends that alert. With holds on, `holdLevel` is 0, 80, 95 or 100 and uses measured spend against the cap plus any current-week `release` on that line. It applies even while the meter is stale. Alerts use the original cap |
| `GET /api/actors` | **Identity tokens** (`ccd/identity.py`): `{available, header, tokens[{id, actor, kind: agent\|service, project, fingerprint, issuedAt, expiresAt, revokedAt, note, legacy, status: active\|expired\|revoked}]}`. Tokens issued before tasks.db v11 are listed with a negative `id` and `legacy: true`. Never a token |
| `POST /api/actors/issue` | **Jay + Developer Unlock.** `{actor: "agent:<name>" \| "svc:<name>", ttlDays? (1–365, default 30), note?, project?}` → `{id, actor, kind, project, token, fingerprint, expiresAt}`; the token (`cca_a_…` or `cca_s_…`) is returned **once**. 400 bad input, 403 not Jay or no Unlock |
| `POST /api/actors/revoke` | **Jay + Developer Unlock.** `{id}` → the token's row. 400, 403, 404, 409 already revoked |
| `GET /api/broker` | **Capability Broker, Phase 2 shadow** (`ccd/broker.py`, tasks.db v13), read-only. `?full=1` (walk the whole chain) `?limit=` (1–500, default 50) → `{available, brokerShadow, summary{since, total, wouldRefuse, byVerb{<verb>{total, wouldRefuse}}, byReason{"<term>:<reason>": n}, byTerm{<term>{ok, n/a, deny, unknown}}, enforced: false}, chain{ok, checked, brokenAt, full}, recent[{id, at, verb, project, target, actor, asserted, via, terms{<term>{result, reason}}, wouldRefuse, reasons[], enforced: false}], errors, terms[], enforced: false}`; `{available: false, brokerShadow}` without tasks.db; on a read failure `{available, brokerShadow, error, errors, enforced: false}`. Rows are written only with `phase2_broker_shadow`. Verbs: `pr.merge`, `go_live.approve`, `deploy.request`, `deploy.record`, `pane.input`, `repo.write`, `worktree.remove`. 400 bad `limit` |
| `GET /api/workers` | **Worker nodes** (`ccd/workers.py`, tasks.db v8), read-only: `{available, onlineFor, nodes[{id, kind: server|laptop|gpu|cloud, owner, status: pending|online|offline|revoked, state: pending|active|revoked, capabilities{os, arch, tools[], repos[], labels[]}, version, enrolledAt, enrolledBy, approvedAt, approvedBy, lastHeartbeat, revokedAt, fingerprint, key?{fingerprint, approved}\|null}], events[{id, node, at, kind, actor, data}], nodeShadow?, shadow?{since, total, wouldRefuse, nodes{<id>{total, wouldRefuse, byReason{}}}, chain{ok, checked, brokenAt, full}, errors, enforced: false}}` (`key`, `nodeShadow` and `shadow` only with `phase2_node_shadow`, tasks.db v12; with it off the answer is exactly as before). Nothing is scheduled on a node yet (Phase 2) |
| `POST /api/workers/enrol` | A new node asks to join: `{id, kind: laptop|gpu|cloud, capabilities?, version?, publicKey?}` → `{id, status: "pending", token, fingerprint, keyFingerprint?}`. `publicKey` (Ed25519, 43-character base64url; Phase 2 shadow) is recorded only with `phase2_node_shadow`; a bad one never fails the enrolment. The node token is returned **once**; ccd stores only its SHA-256; the node prints the fingerprint so Jay can match it in Settings → Workers. The node is unusable until Jay approves it. 400 bad input, 403 an `agent:*` actor, 409 the name exists (revoked names are never reused), 429 ten nodes already wait for Jay |
| `POST /api/workers/heartbeat` | ccd's token (like every route) **and** header `X-CCD-Node: <id> <token>`, body `{capabilities?, version?}` → `{id, status}`. 400 bad capabilities, 401 unknown node or wrong token, 403 revoked. Optional `X-CCD-Node-Signature: v1 ts=<s> nonce=<16-64> sig=<base64url>` (`ccd/nodekeys.py`): checked and recorded with `phase2_node_shadow`, never required; the answer never depends on it |
| `POST /api/workers/approve` | **Jay AND Developer Unlock.** `{id}`: pending → active. 403 otherwise, 404 unknown node, 409 not pending |
| `POST /api/workers/revoke` | **Jay AND Developer Unlock.** `{id, reason?}`: final for that node and its token. 403 without Jay + Unlock, 404 unknown node, 409 already revoked or the server node (it cannot be revoked) |
| `GET /api/onboarding` | **Onboarding groundwork** (`ccd/onboarding.py`, tasks.db v10; D-024 proposed). **Every `/api/onboarding` route answers 404 unless `config.json` sets `"onboarding_groundwork": true`** (read at start). Records only: nothing here grants a permission, issues a credential, starts an agent or enforces a policy. → `{enabled, mode: "groundwork", agents{registered, retired}, drafts{open, registered, discarded}, permissions[{id, ceiling}], note}` |
| `GET /api/onboarding/agents` · `GET /api/onboarding/agents/{id}` | `{agents[{id: "agent:<slug>", name, status: registered\|retired, createdAt, retiredAt, fromDraft, version, active: false, credentials: null}]}`; one agent (`nova` or `agent:nova`) adds `versions[{version, config, configSha, createdAt, createdBy, note}]` and `events[]`. There is no active status: activation is a later, separate approval |
| `POST /api/onboarding/agents/{id}/amend` | **Jay AND Developer Unlock.** `{changes: {field: value or null}, version, acknowledge?: [warning codes]}` → the agent with a new configuration version (note `amended: <fields>`). Any agent field but `id` and `name` (400); `null` removes a field. The whole new configuration is validated like registering (409 with the first error or the warnings to acknowledge); 409 when `version` is not the newest or the agent is retired. Grants nothing; the version row and the audit trail are the record. 409 when registered agents report to it and the change alters its role or takes it off one of its projects; retiring such an agent is refused the same way |
| `GET /api/onboarding/roles` | `{roles[{id, title, scope: project\|company, seat: lead\|investigator\|techReviewer\|developer\|userReviewer\|designReviewer\|codeReviewer\|null, model{provider, model, reasoning}, requested{permission: allow\|approval}, reportsTo: jay\|lead}]}`: the agent roster's roles and the defaults the Add agent form starts from. Role ids: `lead`, `investigator`, `tech-reviewer`, `backend`, `frontend`, `fullstack`, `user-reviewer`, `code-reviewer`, `security`, `architect`, `designer`, `manager`, `finance`, `accounting`. A draft names its role in `template` |
| `GET /api/onboarding/projects/{project}/agents` | `{project, name, class: own\|client\|employer, paused, lead, members[], company[]}`, each `{id, name, role, title, seat, reportsTo, persona, model, active: false}`: one project's team from the registration records (newest configuration), plus the company-wide agents. 404 for an unregistered project. Records only: nothing here is running because of it |
| `POST /api/onboarding/agents/{id}/retire` | **Jay AND Developer Unlock.** `{reason?}`: final; the ID is never reused. Revokes nothing because registering issued nothing. 404 unknown, 409 already retired |
| `GET /api/onboarding/drafts` · `GET /api/onboarding/drafts/{id}` | `?state=open\|registered\|discarded` → `{drafts[{id: "d-<12 hex>", kind: agent\|project, state, body, bodySha, revision, createdAt, updatedAt, closedAt, result}]}`; one open draft adds `validation{ok, errors[{field, code, message}], warnings[]}` |
| `POST /api/onboarding/drafts` | **Jay AND Developer Unlock.** `{kind: agent\|project, body}` → the draft. A draft may be incomplete; it reserves nothing. 400 when anything in the body looks like a token, key, password or credential URL (**nothing is stored**), 413 over 32 KB, 429 with 25 drafts open |
| `PUT /api/onboarding/drafts/{id}` · `POST …/{id}/discard` | **Jay AND Developer Unlock.** `{body, revision}` (409 when the revision moved: someone else's edit is never overwritten) · `{reason?}`. A closed draft is final |
| `POST /api/onboarding/drafts/{id}/register` | **Jay AND Developer Unlock.** `{revision, acknowledge: [warning codes]}`: an agent draft with no validation errors becomes a `registered` record and configuration version 1 (role, model, budget, the permissions it *requests*). 409 with the first error, or naming the warnings still to acknowledge (`confusable_name`, `retired_name`, `token_actor`, …); a project draft cannot be registered (projects stay in `ccd/registry.py` and a profile PR) |
| `POST /api/onboarding/validate` | `{kind, body}` → `{ok, errors, warnings}`. Stores nothing; any token holder. Agent codes: `bad_id`, `reserved_id`, `duplicate_id`, `retired_id`, `bad_name`, `reserved_name`, `duplicate_name`, `ceiling_exceeded`, `unknown_permission`, `bad_grant`, `unknown_project`, `bad_model`, `bad_budget`, `bad_reports_to`, `self_report`, `unknown_field`, `secret`, `bad_persona`, `reporting_cycle`, `too_deep` (more than 3 levels of agents below Jay), `client_repo_write` (push or PR requested on a client or employer project, D-024 clause 16), and for a role from `/roles`: `one_project`, `lead_exists`, `lead_reports_to_jay`, `reports_to_lead`, `company_role_reports_to_jay`; agent warnings: `confusable_name`, `retired_name`, `token_actor`, `draft_id`, `paused_project`, `persona_taken`, `no_project_lead`; project codes: `bad_key`, `reserved_key`, `duplicate_key`, `duplicate_name`, `bad_prefix`, `prefix_taken` (live, retired or board prefixes), `bad_repo`, `repo_already_bound`, `bad_type` |
| `GET /api/onboarding/events` | `?limit=` (≤ 500) → `{events[{id, subject: agent:<slug>\|draft:<id>, at, kind: draft_created\|draft_updated\|draft_discarded\|registered\|retired, actor: "jay", data}]}`, newest first. Append-only; each HTTP write is also in the audit trail. An amendment has no event row here: it is the agent's new `versions[]` entry (`note: "amended: <fields>"`) and its audit-trail write |
| `GET /api/onboarding/budgets` | **D-033 in shadow** (`ccd/budgets.py`): `{mode: "shadow", enforced: false, lines[{scope: company\|project\|agent, key, period: day\|month, limitUsd, limitTokens, spentUsd, spentTokens, unpricedReplies, unpricedUsdAtFallback, assessedUsd, unattributedUsd (company line), alerts[], source: measured\|reported, state: none\|ok\|alert\|unknown\|hold, holdReason: limit\|stale-meter\|null, pct, threshold, onCourseToHold}], wouldHold[{scope, key}], safetyKinds[], fallbackUsdPerMTok{input, output, cacheRead, cacheWrite}, meter{lastReadAt, stale, staleAfterSeconds}, prices{asOf, ageDays, maxAgeDays}, dataAlerts[{kind: meter-stale\|price-list-old\|unpriced-usage\|unattributed-usage\|unbudgeted-usage, …, detail}]}`. Each line is judged on `assessedUsd`: priced spend plus unpriced replies charged at the most expensive listed price; usage tied to no project counts toward the company. With no successful meter pass for 15 minutes (or none since start) every line is `unknown`, and one at 80 % or more of its limit would hold (`stale-meter`). Default alerts 50/80/95 %. Company limits from `config.json` `"budgets": {"company": {monthly_usd, monthly_tokens, daily_usd, alerts}}`, project limits from profiles' `[target.budget]`, agent limits from a registered agent's configuration. Holds nothing |
| `GET /api/night-shift` | every project's night shift: `{projects: {key: {active, startedAt, endedAt, endReason, nudges, cutoffAt, goLiveAt, coordinator{name,state,status}, report{name,mtime,status,text}, goLive{approves[], warnings[]}}}}`. The report is agent-written text: the newest `<YYYY-MM-DD>.md` in `~/command-center/night-shift/<project>/` (other `.md` files there are ignored; 64 KB max); `status` is its first line, `Status: working\|complete`. `goLive.approves` are the open tickets whose live-deploy gate Go Live would approve `{key, title}`; `goLive.warnings` are merged (VERIFYING) tickets that are `merged, not verified` or have the `UI review still open`, which ride along in main |
| `POST /api/night-shift/end` | Jay **and** Developer Unlock. `{project}`: no more reminders; the coordinator is sent the stop-safely message (no Esc, no interrupt, never to a pane that waits on a prompt) and asked to finish the report |
| `GET /api/jay/merge` | per project `{ready: [{key, title, pr, head, gate}], skipped: [{key, reason}], paused}`: Ready-to-Merge tickets whose recorded APPROVE covers the PR head the last GitHub poll sees open, green and not a draft, in merge order (a ticket another ready one is blocked by first, then oldest PR). Order only: a ready ticket whose blocker is not ready yet is still listed. A ticket with any open gate other than the merge gate is skipped |
| `POST /api/jay/merge` | Jay **and** Developer Unlock. `{project, items: [{key, head}]}` (required: the pairs the confirm box listed) → `{ok, coordinator, merging[], skipped[], errors[{key, error}]}`. A pair whose head or readiness changed since the box was shown is skipped, never approved. Only if something is mergeable and the coordinator is identified and idle: sends `daemon.MERGE_TEMPLATE` (merge exactly these PRs at these heads, one at a time, in order; skip any whose head changed, CI is not green or GitHub wants the branch updated — never rebase or push; wait for CI on main; stop if main goes red; then verify) and then records Jay's merge approval for each exact head (`merge:<sha>`) whose review still covers it; one that moved during the send comes back in `errors` and does not undo the others. CC-116: a ticket whose user check does not count (a `ui` label with no check, an edited scope) is skipped with the reason and the way out (the lead's rework and a new commit, Jay moving it to In Review, or dropping the label; with no criteria, the lead's replan); after the send every ticket, gate or not, is read again and one that is no longer Ready to Merge, or whose check no longer counts, is in `errors` and gets no `merge:<sha>`. Refused for a paused project. ccd merges nothing |
| `POST /api/jay/go-live` | Jay **and** Developer Unlock. `{project, keys[]}` → `{ok, coordinator, approved[], skipped[{key, reason}], errors[{key, error}]}`. `keys` are the tickets the confirm box listed (required; 400 otherwise): only those whose live-deploy gate is still open are approved, the rest come back in `skipped`, gates opened since stay open. **Go Live prepares only.** Refused (409) while the project's night shift runs, within 30 min of the last Go Live, or while the last one is unfinished (a ticket it approved is not recorded deployed yet; at most 12 h), and when the coordinator is not identified or not idle. Then it sends `daemon.GO_LIVE_TEMPLATE` (the coordinator PREPARES: runbook steps, migrations, checks, rollback plan, saved to `~/command-center/deploys/<project>/<date>-plan.md`, then waits), and approves each open live-deploy gate (`confirm deploy`). A ticket that cannot be approved (its gate moved) is returned in `errors`; the others still go through, so there is never a 409 after the message was sent. Approvals are marked `approvedBy: "jay:go-live"`. Jay confirms the deploy himself in the coordinator's pane; the message orders no deploy, but the approval it records is a full live-deploy approval (any agent may then record `deployed --env live`), so that wait rests on the message text. ccd runs no deploy itself. Also 409 `Go Live is already being sent` when another press for the project is still being delivered (a second press is refused at once, never queued), and 503 `Go Live could not be recorded, nothing was sent` when the press's launch ID cannot be made, or cannot be stored while the auto-deploy policy is on (with the policy off a store failure sends the press without an ID). For CommandCenter the message carries a one-time launch ID, stored with the merged tickets (key and merge sha) the board knew at the press, read from tasks.db; a release started with that ID records only those that the release contains, and names the others in one notice (CC-128). A press that cannot read or store that set is refused with 503 while the policy is on |
| `GET /api/tasks/{key}/record` | `{key, taskMd, workflowMd, dir}` — the readable record, also written to `~/command-center/task-records/<project>/<KEY>/{task.md, workflow.md, files/}` (never a product repo) |

**Waiting for Jay is per task** (`registry` pipeline `jay_first`, default on): `start` is refused (409) while the
ticket — or an open ticket it is blocked by — has an open question for Jay, a plan waiting on his approval or a
blocker only he can clear (`Pipeline.held`). Every other ticket goes ahead. A blocking ticket flagged needs:legal (or
type LEGAL) never holds; sign-offs on finished work (merge acceptance, UI review, live deploy) do not either.
`Pipeline.held` follows only direct `blocks` relations, one level: for A blocks B blocks C, C is held by an open item
on B but not by one on A. That matches the documented intent; it is not transitive.
Implementation lanes: no limit per project (Jay, 2026-11-26). Every ticket can be in build at once.

**Paused projects** (registry `paused`, e.g. GauzeMate while Jay adds designs): no night shift, task check, dispatch
or Go Live (409), no pipeline step recorded by an agent and no ticket created by an agent; Jay still can. `GET
/api/tasks` carries `paused: {key: reason}` and `pipeline_cli tasks <project>` prints `PAUSED: …` instead of
the list. **Careful projects** (registry `night: careful`, SamVision): the night-shift text also carries
`skills/night-shift/careful.md` — research before any change, only LOW-risk implementation at night, one at a
time, risky areas stop at a plan. `GET /api/night-shift` reports `paused` and `mode` per project.

New pipeline steps on `POST /api/tasks/{key}/work/{op}` (agents: `python -m ccd.pipeline_cli <op>`):

| op | body | effect |
|---|---|---|
| `link` | `{pr: "owner/repo#N"}` | CC-071. `agent:coordinator` or `jay` (403 otherwise; the actor is self-asserted in `X-CCD-Actor`, the same strength as `intake`). **Pins the ticket to exactly one PR.** The pin is the ticket's latest `pipeline.linked` event; only this step writes it, the plain `POST /api/tasks/{key}/links` never does. For a pinned ticket that PR is the only one that can move it to review, be reviewed or user-checked, be offered to rework, auto-merge or Merge ready, or count as its merge; every other PR (a key-led one, a plain link) is ignored, and a pinned PR is never key-linked or plain-linked into another ticket. An unpinned ticket keeps key-led linking exactly as before (plain links count only inside the ticket's own project). Refused (one line): not a lead (403); a paused project, even for Jay (409); status other than READY_TO_IMPLEMENT or IN_PROGRESS, or a ticket not in the pipeline (409); a ref that is not `owner/repo#N` without a leading zero (400); a repo not in the project's list (`registry.link_repos`: its own repo, plus `JayDalool/jay-dev` for Command Center; matched in any case, stored in the registry's spelling) (400); a PR another open ticket owns (409). The same PR again is a no-op; a re-pin replaces the pin (only before review, and an approval or user check recorded on the old PR does not count for the new one). There is no unpin. `start` with a branch that is not `KEY-<slug>` needs the pin and a safe name (not HEAD, main, master, the project's base branch, `refs/`, `origin/`, `..`, `.lock`, a leading `-`). Review and user-check on a pinned ticket are refused (409) unless ccd has seen the pin open in this process (a stored or failed poll never counts) and the submitted head is the head seen; a code review `APPROVE` also needs the user check on the same ref. A merge moves the ticket to VERIFYING (`pipeline.merged`, `merge.pr` = the full ref) only when the merged PR is the pin, was approved at the head that merged and is not already recorded; any other merge of a pinned PR writes one `pipeline.unreviewed_merge` note per PR and head and leaves the status for the lead to move by hand. A pinned merge that does move the ticket without Jay's OK for that PR at that head (`allowedBy: nobody`) is flagged the same way (CC-117). Another repository (jay-dev) is polled as a whole, once per poll, only while an open ticket pins it. ccd's auto-merge never merges a pinned PR (it opens the merge gate: "its PR was linked by hand; Jay merges it"); Merge ready skips a PR in another repository (merge it by hand) |
| `ask` | `{questions: [text \| {text, kind?, options?, recommended?, why?}]}` (1–10) | one batch of questions for Jay; the ticket reads **Needs Jay**; the task session keeps waiting. A `choice` question may recommend one option: `recommended` is its index (0 = first) and `why` (≤300, one line) is required with it. The rule for agents: a decision has 2 or 3 options, one recommended, with why. HQ adds **Something else** (free text) and **Talk it through** (Messages with the lead). Stored in the `pipeline.questions` event's data (no schema change); each question in `work.questions` carries `recommended` (index or null) and `why` |
| `stale` | `{reason}` | the task check: one question for Jay, `purpose: "stale"`, options **Cancel it / Keep it** (one open per ticket). Jay's "Cancel it" on `/answers` cancels the ticket (with a note, ending its sessions); "Keep it" keeps it. Nothing is typed into any Claude |
| `replan` | `{reason}` | back to Planning (RESEARCHING, plan `proposed`); approval and merge authorisation dropped; Jay accepts before the merge (`owner:accept`) |
| `rework` | `{reason}` | back to Implementation (IN_PROGRESS) from review, ready-to-merge, verifying or blocked (no lane limit); ccd records the ticket's open PRs (ref, head) in the rework event; the ticket returns to IN_REVIEW only when its GitHub poll sees a PR or head that is neither the reviewed head nor one of those recorded PRs (a replacement PR, or a new head on a known one) |
| `evidence` | `{kind: screenshot\|image\|link\|file\|test\|pr\|ci\|deploy\|note, ref, note?, stage?}` | append-only evidence |
| `writer` | `{owner: claude\|codex\|jay\|none, checkpoint?}` | one writer per worktree; taking it from another writer needs a checkpoint `{reason, branch, worktree, commit, dirty, changed[], tests, decisions, blocker, remaining}`; a handover to Claude sends the task session one fixed sentence: read the checkpoint with `pipeline_cli work <KEY>` |
| `deploy-request` | `{env: live\|preview\|dev, what, verification}` | after the merge (VERIFYING), before `verify pass` (which closes a ticket that owes no deploy). `live` opens the deploy gate — **Ready for live deployment** — and waits for Jay; preview/dev follow automation; a pending live request cannot be replaced by a preview one |
| `deploy-plan` | `{summary}` (≤2000 characters, ≤40 lines, nothing Slack's secret filter would hide, no character Slack would not show (zero-width, bidirectional, tag, variation selector and similar), only plain spaces and never 20 in a row, no ```` ``` ````: Jay sees all of it, in a code block) | a live deploy Jay approved from Slack (`approvedBy: "jay:slack"`; any other approval is refused): the agent's prepared plan (steps, migrations, checks, rollback). ccd sends all of it to Jay's Slack DM; his **deploy** reply there records `deploy.goAt` (`pipeline.deploy_confirmed`, bound to this plan's digest, refused before the release window unless the deploy is urgent) and tells the task session to deploy (`daemon.SLACK_DEPLOY_GO_TEMPLATE`). Refused once confirmed |
| `reply` | `{text}` (≤2000) | the task session's answer to a question Jay asked back from Slack about its open questions (`notify.ask_back`). Recorded on the ticket (`pipeline.replied`); ccd posts it, quoted, in the thread of the ticket's latest questions DM. Changes nothing else; `posted` says whether Slack took it |
| `deployed` | `{env, result: pass\|fail, evidence}` | records the deployment; `live` is refused (409) until Jay approved it, and a `pass` on a Slack approval until Jay confirmed its plan from Slack (`deploy-plan`); pass + verified → DONE; fail → BLOCKED, and the next try needs a fresh request (and approval). Jay's **Approve live deploy** on a `needs:deploy` gate is an approval, never a close: the ticket waits for `deployed`. It is a real live-deploy approval, marked `approvedBy: "jay:gate"` (`confirm deploy` from the ticket gate), and the message typed into the task session (`daemon.GATE_DEPLOY_TEMPLATE`) asks Claude to prepare the deploy and wait for Jay to confirm in the pane; that wait rests on the message text only |
| `block` | `{reason, what?, why?, action?, impact?, technical?, owner?}` | as before, plus the manager explanation the UI shows first. `owner` is the seat that takes `action`: `lead`, `investigator`, `tech-reviewer`, `developer`, `user-reviewer`, `code-reviewer`, `verifier` or `jay`; anything else is 400 |
| `handoff` | `{done?, decisions?, next?, blockers?, owner?}` | at least one of the four texts; `owner` (same seat list) takes `next`. A blocked ticket stays marked for triage until its block has an `action` and an `owner`, or a later handoff has `next` and `owner` (or it has an open question or leaves BLOCKED) |

Review: any verdict (`APPROVE` or `REQUEST_CHANGES`, CC-072) from `agent:implementer`, or with the implementer's session or the task session's name (`sv-071`), is refused (409) and writes nothing; every verdict, `APPROVE` and `REQUEST_CHANGES` alike, must name a nonempty (fresh) reviewer session, else 400 and nothing is written (a refused review also records no `usage`; an accepted one records it after the verdict), and `start` records the implementer's session (default: the task session, `sv-071`). `rework` and `replan` drop any verification, live-deploy approval and UI/deploy acceptance, and close open UI/deploy gates.
Merge policy: `registry.PIPELINE_DEFAULTS.merge = "owner"` (the only other value is `"low-risk"`; the old `"auto"` is read as `owner`). Under `owner` a merge gate opens when a ticket is approved at its PR's head and Jay merges. Only `commandcenter` is `low-risk`: when `config.json` `auto_merge` is true, no `~/command-center/state/auto-merge.stop` exists and `ccd/merge_policy.py` accepts the PR (docs and tests only, at most 10 files and 300 lines, reviewed at the exact head, a small ticket, based on `main`, `ci/backend` and `ci/web` SUCCESS at that head: CC-080), ccd itself runs `gh pr merge N --repo R --merge --match-head-commit <head>` and no gate opens. Otherwise (or if the merge fails) a merge gate opens with the reason and ccd does not retry that head. Agents never merge. No API route starts an auto-merge; there is no UI toggle.

Base alert (CC-110, event `pipeline.base_changed`, severity `action`): a delivery PR (approved at its head, or pinned) whose base is not the project's `branch` raises one alert per PR, base and stage (`before_merge` when it is open, `after_merge` when merged). Only the GitHub poll writes it; reads never do, and the merge decision is unchanged. Delivery branch: a merged PR moves its ticket to VERIFYING only when it was merged into the project's `branch` (default `main`); the poll now reads `baseRefName` for open and merged PRs. A PR merged into another branch (a stacked PR) is linked as related work once and moves nothing; an unknown base waits for a poll that knows it; an open PR into another branch is linked but does not move the ticket or count as its review PR. A PR pinned with `link` (CC-071) is ruled by its pin alone: the base check does not apply to it, and a ticket that holds a pin gets no related-work link from another merged PR.

Auto-merge events (ticket timeline, actor `system:auto-merge`; each also an `/api/activity` `task.pipeline` event, severity `action`): `pipeline.auto_merged` (`data.head`, `data.pr`, `data.ci` = `green`; `none` only on merges before CC-080, which holds a PR with no CI checks), `pipeline.auto_merge_held` and `pipeline.auto_merge_failed` (`data.head`, `data.reason`, followed by `pipeline.gate_opened`). `pipeline.ready_to_merge` says "with no CI checks" instead of "with green checks" when the PR has no checks (`data.ci`). Security events in the activity log: `merge.policy` (once at startup, `data.status` enabled/disabled) and `merge.auto`.

Terminal names (`WS /api/pty/{name}`, DEVELOPER): `repo|claude|codex:<PREFIX>` (Project Console), `repo|claude|codex:<KEY>` (Task Room: the shells and Codex in the ticket's known worktree, Claude = the task session `sv-071`), `server`. Every Command Center window attaches to the same session by name; closing a window only detaches. When a ticket closes, its `*:<KEY>` terminals close and an idle task session gets `/exit`.

## Messages (Jay's answers C1-C8, 2026-11-12)

Jay's conversations with the CTO and each project lead. `ccd/chat.py` (store), `ccd/leadchat.py` (delivery and
starting a lead), `ccd/chat_cli.py` (`scripts/cc-inbox`, `scripts/cc-reply`). Normal sign-in; no Developer Unlock
(C3). A conversation id is `cto` or a project key; anything else is 404.

| route | who | what |
|---|---|---|
| `GET /api/chat` | Jay | conversations: `lead` {name, state, running, idle, paused}, `unread` (lead messages Jay has not read), `waiting` (Jay's messages the lead has not read), `last`, `canStart`, `limits` |
| `GET /api/chat/{conv}` | Jay | history, oldest first; `?before=<id>&limit=` (at most 200) |
| `POST /api/chat/{conv}/messages` | Jay, or that conversation's lead | `{text, files?: [ids], replyTo?}`. Jay: at most 30 a minute per conversation (429). Jay: `delivery` is `nudged` (the idle lead got the fixed nudge), `queued` (busy, or a draft in its input line: ccd nudges when it is free, then reminds at most 3 times, 15 minutes apart, until it reads), `lead-offline` or `lead-paused`. An agent: stored as the lead's reply, event `chat.reply` |
| `POST /api/chat/{conv}/seen` | Jay | marks the lead's messages read (`{upTo?}`) |
| `GET /api/chat/{conv}/inbox` | that conversation's lead | Jay's unread messages, then marked read (`?peek=1` keeps them unread) |
| `POST /api/chat/{conv}/start` | Jay | starts the stopped lead when `config.json` sets `chat_start_leads: true` (409 otherwise). The weekly budget confirmation applies before starting a lead. The CTO conversation checks the account line. Never for a paused project, or when a Claude already sits in the lead's folder unidentified (adopt it instead) |
| `POST /api/chat/files?conversation=&name=` | Jay, or that conversation's lead | `application/octet-stream`. PNG, JPEG, GIF, WebP, PDF, or UTF-8 `.md`/`.markdown`/`.txt`, read from the bytes; 415 otherwise; 413 over `chat_file_max_mb` (default 20). A file joins the next message of the same side in the same conversation; the stored name always ends in its type's extension (`run.bat` → `run.bat.png`); text files are refused for control characters or anything that looks like a secret; at most 20 unsent files per side; unsent files go after a day |
| `GET /api/chat/files/{fid}` | Jay, or the lead of the file's conversation | always `application/octet-stream` + `attachment` + `CSP: sandbox` |

The nudge (`leadchat.NUDGE_TEXT`) names only the conversation and the two commands. Events carry the conversation,
message id and delivery, never message text. "That conversation's lead" is the actor `agent:lead-<conv>`, or
`agent:cto` for `cto` (what cc-inbox and cc-reply send); every other agent actor is refused (403). `GET /api/state` carries `chat: {unread}`. Slack delivery calls
`Daemon.deliver_to_lead(conversation, text, via="slack", ref=…)`, which stores and nudges the same way and never starts a lead.

## HQ next: milestones, briefing, project logos (contracts.md 1-3, 2026-11-13)

`ccd/hq.py` (store and builders), `ccd/milestone_cli.py` (`scripts/cc-milestone`). Storage: its own SQLite file
`DATA_DIR/hq.db` (0600) and `SHARE_DIR/project-logos/` (0700); no existing table changes. `{project}` is any task
project key (the polled projects plus `task_projects`, e.g. `commandcenter`); anything else is 404. Every write needs
`Content-Type: application/json` (a DELETE too, with or without a body), except the logo PUT. 503 when ccd runs
without the HQ store.

### Milestones

Per project, two tracks: `technical` (set up the backend, ship the mobile layout) and `business` (real-life: contact
the lawyer, send the email to the client).

    Milestone = { id: "m_<12 hex>", title: string (1-140), state: "todo" | "doing" | "done",
                  due: "YYYY-MM-DD" | null, note: string | null (<=500), doneAt: number | null, by: string }

| route | who | what |
|---|---|---|
| `GET /api/milestones` | Jay; a lead sees only its own project's `technical` track (no `business` key) | `{projects: {[key]: {technical: Milestone[], business: Milestone[], revision}}}`. Every task project appears, with empty lists when it has none. List order is display order (new ones go last) |
| `POST /api/milestones/{project}` | Jay; the project's lead for `technical` | `{track, title, due?, note?}` → `{milestone, revision}`. New milestones start `todo`. `by` is the actor that added it |
| `PATCH /api/milestones/{project}/{id}` | Jay; the project's lead on a `technical` one | `{title?, state?, due?, note?}` (at least one; `due`/`note` null or "" clears) → `{milestone, revision}`. Moving to `done` sets `doneAt`; moving out of it clears it. The track never changes |
| `DELETE /api/milestones/{project}/{id}` | Jay | → `{ok, revision}` |
| `PUT /api/milestones/{project}/order` | Jay | `{track, ids, revision}`: `ids` lists every milestone of that track once, in the new order → `{revision}`. 409 when `revision` is not the project's current one (someone changed it since you loaded); 400 when `ids` is not exactly the track's ids |

Who: Jay with normal sign-in, no Developer Unlock (notes, like Messages). "The project's lead" is the actor
`agent:lead-<project>` (as in Messages, what `cc-milestone` sends); it never writes `business`, never removes and never
reorders. Every other agent actor is refused (403). `revision` is one number per project that every change moves.
A title or note that looks like a password, token or key, or holds control characters, is refused (400). At most 200
milestones per track per project.

Events: `milestone.added|changed|done|removed` (source `milestones`), `project` set, `data: {id, track, state}`, text
`"<project>: <track> milestone <verb>"`: never the title or note. A PATCH that moves a milestone into `done` is
`milestone.done`; every other PATCH is `milestone.changed`. A reorder is `milestone.changed` with `id: null`.

Leads: `scripts/cc-milestone list|add|start|done <project> …` (`add PROJECT "title" [--due] [--note]`, `start|done
PROJECT ID`), as `agent:lead-<project>` (or `$CCD_ACTOR`).

### Briefing

`GET /api/briefing?since=<unix seconds>` (anyone with the token; read-only). Default since: 12 hours ago. It is clamped
to the event log's retention (`retention_days`, default 30) and never later than now.

    { since, until,
      totals: { merged, done, failedChecks, opened, questionsAsked, questionsAnswered, deploys, needsYou },
      projects: [ { key, name, merged, done, failedChecks, opened, questionsAsked, questionsAnswered, deploys, needsYou,
                    mainChecks: "passing" | "failing" | "unknown", spendUsd: number | null,
                    highlights: [ { at, kind, text, ref } ] } ],
      quiet: boolean }

Every task project appears, in the registry's order. In the window:

- `merged`, `deploys`: tickets with `pipeline.merged`/`pipeline.auto_merged` and `pipeline.deployed` (tasks.db, the same
  ticket events as the Slack owner's and technical summaries); `done`: tickets with `pipeline.done` or a status change
  to DONE. Each counts distinct tickets.
- `opened`: PRs opened (`pr.opened`); `failedChecks`: a PR's checks or main's checks turning failing (`pr.ci_changed`
  / `ci.main_changed` to ✗).
- `questionsAsked`, `questionsAnswered`: questions Claude asked Jay, and Jay's answers (tasks.db `ticket_questions`).

Now, not in the window: `needsYou` (the Needs You queue plus agents waiting on Jay), `mainChecks` (main's last run).
`spendUsd`: measured spend in the window from the usage meter; `null` until the meter has read a log, and `null` for a
project with any unpriced reply in the window (a partial sum would read as exact) (no data is never shown as $0). `highlights`: the newest 8 events of the
window for that project, newest first: merges, deploys, done, gates and questions opened, answers, blocks, failed
auto-merges, re-plans, PRs opened and closed, checks turning failing, main checks changing, lead replies in Messages,
milestones done. `kind` is the pipeline step (`pipeline.merged`) or the event kind (`pr.opened`); `text` is ccd's own
event wording; `ref` the ticket key or `#<PR>`. Client projects (notify `client_projects`, default gauzemate): `text`
is `"<ref> · <short label>"` only (`GM-9 · merged`, `GM-9 · waiting on you`). `quiet` is true when nothing at all
happened in the window (every count but `needsYou` is 0 and there are no highlights).

### Project logos

| route | who | what |
|---|---|---|
| `PUT /api/projects/{project}/logo` | Jay + Developer Unlock | raw body, `Content-Type: application/octet-stream`. PNG, JPEG or WebP read from the bytes (never SVG, never GIF); 415 otherwise; 413 over 512 KB. Replaces any earlier one → `{ok, mime, sha256, updatedAt}`. Event `logo.changed` |
| `GET /api/projects/{project}/logo` | anyone with the token | the bytes, always `application/octet-stream` + `attachment` + `CSP: sandbox` + `nosniff`; `X-CCD-Logo-Type` names the stored type, so HQ builds a `blob:` of that type (as for chat images). 404 when none |
| `DELETE /api/projects/{project}/logo` | Jay + Developer Unlock | → `{ok}`; 404 when none. Event `logo.removed` |
| `GET /api/projects/logos` | anyone with the token | `{[key]: {mime, sha256, updatedAt}}` for the projects that have one, so the UI can cache by sha (the logo GET itself is `no-store`) |

Logos work for project keys of the form `^[a-z][a-z0-9_-]{0,31}$` (every registered key today).

## Delivery flow (the shared flow contract §1-4, tasks.db schema 14)

Nine stages over the canonical statuses (no second status set), three sizes, one seat per stage. `ccd/flow.py` reads
them from what the pipeline records; the steps below move a ticket. Only signals move a ticket: an agent's step, Jay's
click, ccd's GitHub poll. Nothing here lets an agent approve, merge or deploy.

| # | `stage` | seat | status while in it |
|---|---|---|---|
| 1 | `intake` | `lead` | INBOX, PROPOSED |
| 2 | `investigate` | `investigator` | RESEARCHING, no plan waiting for review |
| 3 | `techReview` | `techReviewer` | RESEARCHING, plan recorded, not yet approved (or waiting for Jay's plan gate) |
| 4 | `build` | `developer` | READY_TO_IMPLEMENT, IN_PROGRESS |
| 5 | `userCheck` | `userReviewer` (+ `designReviewer`) | IN_REVIEW, user check not passed on the current head |
| 6 | `codeReview` | `codeReviewer` | IN_REVIEW, user check passed (or not on the route) |
| 7 | `merge` | `jay` | READY_TO_MERGE |
| 8 | `release` | `verifier` | VERIFYING |
| 9 | `done` | `lead` | DONE |

Seats are pipeline roles: lead = `coordinator`, investigator = `planner`, techReviewer = `tech-reviewer`, developer =
`implementer`, userReviewer = `user-reviewer`, designReviewer = `design-reviewer`, codeReviewer = `reviewer`,
verifier = `verifier`. An agent takes a seat with `role KEY --role <role> --session <id>`; it holds the ticket from then
until the ticket leaves the stage.

Routes: `small` = intake, build, (userCheck when `policy.ui`), codeReview, merge, release, done; `standard` = all
nine; `risky` = all nine, Jay approves the plan after the technical review (the plan gate) and the release (the deploy
gate). A ticket whose labels/flags/type open the plan gate (`PLAN_GATE_LABELS`, needs:jay, SECURITY, LEGAL) is risky
whatever was typed. **A ticket nobody has sized** (`size: null`, "Not sized") keeps the steps it had before the flow:
no technical review, no user check, no closing note; sizing it puts it on its route.

Steps on `POST /api/tasks/{key}/work/{op}` (agents: `python -m ccd.pipeline_cli <op>`; refusals are one line, 409 for
order and state, 403 for the wrong seat, 400 for a bad body):

| op | who (`X-CCD-Actor`) | body | effect |
|---|---|---|---|
| `intake` | `agent:coordinator`, `jay` | `{size, priority?, due?, criteria: [text], requirements?: [text], parent?}` | from INBOX/PROPOSED; refused without a description, a size, one criterion and a priority (`URGENT`, `HIGH`, `MEDIUM`, `LOW`; may be left out when the ticket already has one). `due` is a real `YYYY-MM-DD` calendar date (stored as 23:59 in America/Winnipeg). Nonexistent dates return 400 before any ticket write, and past dates are refused; without it the ticket keeps its due date, else gets 2, 5 or 10 days from today for small, standard or risky. small → READY_TO_IMPLEMENT, else → RESEARCHING. `parent` sets the parent (two levels at most) |
| `criteria` | `agent:coordinator` (intake / investigate only; `priority` and `due` at any stage while open), `jay` (any time) | `{criteria?: [text \| {id, text}], requirements?: [text], size?, priority?, due?, base?}` | replaces the list: an item with its `id` keeps its state unless its text changed (then `open`); one without an id is new; one left out is removed. IDs run through `c999` and retired IDs are never reused. An addition beyond the limit or a save retaining a legacy out-of-range ID returns 400 before any ticket write. A draft base can still contain a stored legacy ID so the editor can remove it. A size goes up freely; only Jay lowers `risky` (or any size after investigation). `priority` and `due` as for `intake`; they change no scope, so the lead sets them on older tickets too. `base` (optional, CC-100) is what an editor's draft started from: `{criteria?: [{id, text}], requirements?: [text], size?: ""\|size, due?: ""\|YYYY-MM-DD}`. Inside the same write transaction as the save, each field the save changes **and that `base` names** is compared with the stored value; if one differs ccd refuses with 409 and one line naming it (`SV-056: the criteria changed since your draft; nothing was saved`) before any ticket write, including work-row initialization. Only fields the save changes are compared, so saving criteria while someone moves the due date goes through; a field the save changes but `base` leaves out is written without being compared (the editor always names every field it changes), and a `base` field the save does not change is ignored. Without `base` nothing is compared (the CLI, the lead, older clients); a malformed `base` is a 400 with nothing written. It adds no authority: the stage, seat and Developer Unlock rules apply first and unchanged. CC-116: a real change of criteria (ids or texts), requirements (as a set) or the stored size drops the user check, the code approval and Jay's merge OK, closes an open merge gate and returns a Ready to Merge ticket to In Review (`pipeline.not_ready`, `scope`); a priority or due change, the same list again, a reorder or a size that did not change drop nothing. Not dropped when the reviewed PR's merge is recorded (the ticket is already past review) |
| `plan` | `agent:planner` | as before, + `plan.reproduced: yes\|no\|na`, `plan.findings: [text]` | on a sized standard/risky ticket the plan waits in `techReview` (RESEARCHING); it is not accepted by being recorded. Refused on a small ticket |
| `plan-review` | `agent:tech-reviewer` | `{verdict: APPROVE\|SEND_BACK, note, blast?, tests?: [text], size?, tier?: 1\|2\|"unsure", tierReason?, session, model?}` | `session` must not be the planner's. SEND_BACK → investigate, round +1; the 2nd → BLOCKED (gate `failure`). APPROVE → READY_TO_IMPLEMENT, or on a risky ticket the plan gate for Jay. CC-082, GYST and Command Center only (`policy.tiers`), and **off since CC-156** (`plan_tiers` is `off` in both profiles and the registry: `tier` is then 400 on every project, only a risky plan opens the plan gate, and the intake floor below does not run, so a FEATURE or DESIGN ticket, or one labelled `feature`, `new-screen`, `customer-facing`, `customer`, `auth` or `privacy`, can be sized small (the migration label still gates the plan)): when on, APPROVE records `tier` and `tierReason` (kept in `planReview`, `planReviews` and the event); Tier 2, `unsure` or no tier opens the plan gate ("Tier 2: …") without changing the size; Tier 1 needs `tierReason` (400) and is refused 409 unless every `plan.affected` entry, read exactly as the investigator sent it (kept as `plan.affectedRaw`; a plan recorded before that key is Tier 2), is a plain `<folder>/<name>.<ext>` with `ext` in `tier1_exts`, in a folder that is, or is below, one of `tier1_folders` (whole path parts: `docs-x/` is not `docs/`) and not at or below `tier1_not`, which exists at origin's default branch (read with git; unreadable is Tier 2) and is neither a migrations folder nor a `tier2_paths` match. A blank, non-string, padded, comma-separated, glob, `..`, backslash, leading `/` or `~`, trailing `/` or noted entry (including `(comment)`) is Tier 2. It is also refused 409 when the ticket's type is FEATURE or DESIGN, it carries a `feature`, `new-screen`, `customer-facing`, `customer`, `migration`, `auth` or `privacy` label (`_` and `-` are the same), or its plan was gated before. `POST .../intake` refuses `small` 409 for the same type and label floor on these projects. `tier` on any other project is 400 `size` only raises |
| `user-check` | `agent:user-reviewer`, `agent:design-reviewer` | `{result: pass\|fail, head, note, criteria?: {id: pass\|fail} \| ["c1=pass:what you did and saw"], proof?: [{view?: desktop\|phone, ref}], session, model?}` | IN_REVIEW on a route with a user check; `head` must be the linked PR's current head; never the developer's session. `pass` needs every criterion marked `pass` **in that one call** (CC-116: marks from an earlier call or pass never count; a missing mark is 409 naming the ids, an unknown id 400 first, the same id twice in one call 400, a ticket with no criteria 409 naming the lead's `replan`) and stores `scope`, a digest of the criteria ids and texts and the requirements it checked. **CC-104:** a pass also needs (a) one observation per criterion, `ID=pass:what you did and saw` (at least 15 characters, no two the same once case, spacing and punctuation are folded), stored as `userCheck.observations`, apart from proof, and never proof; and (b) `proof`: plain file names the CLI copied into ccd's private evidence folder `<evidence_root>/<project>/<KEY>/<40-char head>/` (`pipeline_cli user-check ... --proof [desktop=\|phone=]PATH`). ccd opens each file itself (descriptor-relative, no-follow, regular, own-uid, one link, at most 10 files, 8 MB each, 40 MB together, stat compared around the read), hashes the bytes it read and stores `userCheck.proof` (`ref, kind, view, bytes, sha256, width, height`, `sameAs` = an earlier head of the same ticket with the same bytes) plus one `ticket_evidence` row per file. Another ticket's bytes (even renamed), JPEG, blank, malformed, oversized or duplicate files are refused (409) before anything is written, so a refused submission spends no round. UI work (the `ui` label or flag, the design reviewer, or the PR's changed files at that head: any web, script, style or SVG file outside tests, and any renamed or copied file) needs a `desktop` 1280 wide and a `phone` 375 wide PNG (at device scale 1, 2 or 3) that are two different files; SamVision (no images in its output, answer 258) needs two text views the reviewer writes, first line the full head, made-up data or counts only. A PR whose changed-file list ccd has not read completely at that head cannot be passed unlabelled: the 409 says to wait for the next poll. Eligibility (`flow.user_check_owed`) reads only the stored record; the files are not reopened. `fail` → IN_PROGRESS (a rework); the 2nd fail → BLOCKED. A new head after a pass clears it (`pipeline.user_check_stale`) |
| `review` | `agent:reviewer` | as before | `APPROVE` is refused until the user check counts on the same head, when the route has one (CC-116: a check whose scope digest is not the ticket's now, or whose criteria are not all passed at its head, does not count; a pass stored before CC-116 has no `scope` and keeps its scope compatibility, but CC-104 adds two refusal codes, `proof` and `observations`: a pass with no stored proof files (every pass recorded before CC-104) is held at every guard (review, confirm, sync, Merge ready, auto-merge, the lists) with "proof owed" and the way out, and is never rewritten or demoted at the upgrade: the row keeps its status and history until a fresh check with proof) |
| `close` | `agent:coordinator`, `jay` | `{note}` (≤4000) | the closing note. On standard/risky, `verify pass` waits in VERIFYING (`flow.waitingOn: "lead"`) until it; then DONE. Also allowed on a DONE ticket |

Limits (409, one line): there is no cap on how many tickets are in investigate or build at once (Jay, 2026-11-26);
`start` and a first `plan` are refused while another
sized ticket of the project has waited more than 4 hours in techReview, userCheck or codeReview with nobody in that seat
(the refusal names it); two rounds at most at each review stage. Children before parents: a ticket with a parent cannot
be a parent; a parent cannot become DONE (any path, `PATCH` included) while a child is open (archived children do not
count); a verified parent waits in VERIFYING with `waitingOn: "lead"` and the lead's `close` finishes it. Stale: a
ticket in stages 2-6 with no pipeline step or status move for 48 hours (and not waiting on Jay) reads `stale: true`;
ccd records one `pipeline.flow_stale` event per quiet spell (the briefing shows it as "gone quiet for 48 hours"); the
next step clears it. Until ccd has made its first stale mark, marks are made without events, so switching the flow on does not flood the briefing with old tickets.

**Weekly "Still needed?" list (CC-085).** At most once a week, and not in the first 15 minutes after a start, ccd writes
one Messages row (author `ccd`, ref `quiet-list`, `cto` conversation, event `chat.quiet_list`, never `chat.reply`) and
sends nothing to Slack (Jay's answer 457). Open means not archived and not DONE, DENIED or CANCELLED. A ticket is quiet when ccd
has recorded no pipeline step (handoffs and Jay's answers are steps) and no status change on it for 5 days, the same records
as the 48-hour mark above. PR pushes are not watched: a push counts only through a step or status move ccd records for it.
Skipped: a ticket with an open question, one at a gate, one of a paused project. Line 1 says the list is automatic; line 2
gives the link base once (left out when it is over 1,000 characters or not plain printable text without a space or `@`);
each ticket is one line, `KEY STATUS Nd #/tasks/KEY`, oldest first, at least 150 lines and then `+N more`. It holds no
ticket title. The row is its own stamp (`Chat.last_at`): a failed write is retried at the next git poll, a row is never
resent after a restart, and an empty list writes nothing. The `chat.quiet_list` event only refreshes Messages and carries no
ref, project, key or address. It writes nothing to tasks.db (no question, hold, gate or ticket event) and adds no route;
nothing is cancelled.

A sized ticket is in the pipeline from the moment it is sized (even in INBOX): like a ticket with a plan, its status, labels, type, flags and archive change only through pipeline steps or by Jay with Developer Unlock, and GitHub's review decision never promotes it. Jay's `criteria` edits past investigation, and lowering a risky size, also need Developer Unlock (`X-CCD-Developer`).

`GET /api/tasks/{key}/work` adds:

    size: "small"|"standard"|"risky"|null, requirements: string[], criteria: [{id, text, state: open|pass|fail, by, at, head}],
    planReview: {verdict, by, session, at, note, blast, tests, tier?, tierReason?} | null,   // the latest review; null once a new plan is recorded
    planReviews: [{verdict, by, session, at, note, blast, tests, tier, tierReason}],         // every review, oldest first (CC-066); reviews
                                                                          // from before CC-066 have note/blast/tests null
    // CC-082: `tier` (1 or 2) and `tierReason` are set only on an APPROVE on a project with approval tiers (GYST, Command
    // Center); in planReview the keys are absent otherwise, in planReviews they are null (every SEND_BACK, every review on
    // another project, every review from before CC-082). `policy.tiers` is true on those two projects while `plan_tiers` is on, false elsewhere (and on both since CC-156).
    userCheck: {result, head, pr, by, session, at, note, scope?} | null,    // scope: digest the pass was given for (CC-116); absent on older passes
    closing: {note, by, at} | null,
    flow: {size, stage, route: string[], openChildren: number,
           stages: [{stage, state: done|active|todo|skipped|blocked, seat, by, session, at}]   // always nine, in order
           holder: {seat, session, since} | null, next: {stage, seat} | null,
           waitingOn: "jay"|"lead"|"reviewer"|null, rounds, idleSince, stale},
    handoffs: [{at, stage, kind: advanced|sentBack|blocked|resumed, from, to, by, note}]   // oldest first

`handoffs` is derived from the ticket's events; `note` is ccd's own wording (`flow.NOTES`), never agent text. A
blocked hand-off has `to: null`. `GET /api/tasks` rows add `size`, `stage` (the stage key), `route` (the stage keys this ticket goes through, as `flow.route`) and `stale`.

`GET /api/flow` (normal sign-in) for Teams and My Office:

    {projects: [{key, name,
                 seats: [{seat, session, ticket, stage, since}],    // lead, investigator, techReviewer, developer,
                                                                    // userReviewer, designReviewer, codeReviewer, verifier
                 inFlight: [{key, title, size, stage, route, holder, waitingOn, stale, parent, children: {total, done}}],
                 limits: {investigate: {used, max}, build: {used, max}}}]}    // max is null: no limit

Every seat appears at least once per project; a seat with several holders (two developers, two investigators) has one
row each, oldest first; an empty seat has `session: null`. The lead's session is the coordinator's pane from the
coordinator resolver; the others come from the `roles` of tickets in flight (open, past intake).

Events (ticket timeline and `/api/activity` `task.pipeline` with `data.kind`; mostly ids, but `pipeline.plan_reviewed` data in the timeline also carries the review's `session`, `note`, `blast` and `tests`, kept for good because events are append-only, so plan-review refuses text the secret filter would hide): `pipeline.intake`,
`pipeline.criteria` (its text names each changed criterion by id, e.g. `criteria updated: c1 edited, c4 added, c2 removed`; its data keeps `criteria` as the count and adds `added`, `edited`, `removed` id lists, ids only, never texts, and `changed`, the scope parts (`criteria`, `requirements`, `size`) that really differ after the edit (CC-104: an approval older than a non-empty `changed`, or than an older event without the key that lists `added`, `edited` or `removed` ids or names `requirements` or `size`, is dropped only by a transaction that moves the ticket's status or records a fresh user check; a poll that does neither never demotes such a row, it is held at the merge guards as proof owed and not promoted); new criterion ids start above the highest id ever used on the ticket, including ids an intake dropped, whose event data also carries `removed`; a criteria item `{"new": true, "text": …}` is always a new criterion, while a bare text still matches an existing one), `pipeline.plan_reviewed`, `pipeline.user_checked`, `pipeline.user_check_stale`,
`pipeline.closed_note`, `pipeline.flow_stale`.


## Live or not live, release day (the shared flow contract §5)

Per project, Jay marks it live or not (default not live), and one weekly release window covers every live project
(default Wednesday 22:00 America/Winnipeg). Stored in `<CCD_STATE_DIR>/release.json` (0600). Nothing here deploys
anything and who runs a deploy does not change.

| route | who | what |
|---|---|---|
| `GET /api/release` | anyone with the token | `{window: {weekday, time, tz, next, hours}, cutoff, projects: {[key]: {live}}}`; `projects.commandcenter` also has `autoDeploy: {on, auditId, invalid, available}` (CC-128: `auditId` is the signed audit row that turned it on, `invalid` says why a bad record reads as off, `available` is false when no developer gate is wired). `weekday` 0 = Sunday … 6 = Saturday; `time` "HH:MM" local; `next` the unix start of the next window that has not ended; `hours` how long a window stays open (2); `cutoff` the next merge cutoff still ahead (noon local on a release day, or the window's start when it opens before noon) |
| `PUT /api/release/window` | Jay + Developer Unlock | `{weekday, time}` → the same body as GET. Event `release.window` |
| `PUT /api/release/projects/{project}` | Jay + Developer Unlock | `{live: true\|false}` → the same body as GET; 404 for an unknown project. Event `release.live` |
| `PUT /api/release/projects/{project}/policy` | Jay + Developer Unlock | CC-128. `{on: true\|false}` and nothing else (400), `commandcenter` only (409 for any other project, 404 unknown) → the same body as GET. **Jay's standing auto-deploy policy, off by default.** The switch is its own signed `audit_events` row (method `SWITCH`, HMAC under developer.token, committed before the 200; an audit failure is a 500 and leaves it as it was). A repeat of the current state writes nothing. Each row is numbered and linked to the row before it, and only the newest counts; On over a record that is not valid (a rotated token, a stray row) writes the next row, numbered and linked after the newest row (it does not start a record from zero), and 409 when the audit chain itself is broken. **Off** over a record ccd cannot read (a read error) is a 500, never a success; Off over a record that is invalid but readable writes a normal signed Off row (so it sticks); over a broken audit chain it is refused (409: counts as off now, not saved, see the runbook). Every change is read back and a 500 is returned if the record does not show the requested state. Event `release.auto_deploy`. With it on, after a Go Live Jay pressed, ccd records `deployed` pass or fail (as `system:auto-deploy`) on each CommandCenter ticket the release carried; it deploys, merges and rolls back nothing (docs/SECURITY.md, CC-128) |
| `GET /api/work-mode` | anyone with the token | `{projects: {[key]: {on, since, why, lastReminderAt, remindersToday, restUntil, next[], triage[], paused}}, limits: {idleS, gapS, restAfter, restS, dayMax}}`. **Work mode** (`ccd/workmode.py`, `Daemon.work_loop`, every 60 s): for a project that is on, ccd reminds its idle lead of the tickets it can move without Jay. `next` lists up to 3 ticket keys in the order the reminder names them: open, not blocked, not waiting on Jay (an open question or a gate), not at merge, nobody in the seat (or stale); finishing first: code review, user check and release (verify only), then a build fixing review findings, other builds, technical review, investigation, and inside a step the lowest ticket number (priority and due date no longer order it; intake tickets are named only when nothing started can move). `triage` lists the keys of blocked tickets with no next step and owner (exactly the rows `GET /api/tasks` marks `needsTriage`, Jay's own to-dos and lawyer questions included), named on their own line of the reminder beyond the three: once a day each (Winnipeg day), at most 10 per reminder, so `triage` holds only those not yet named today and is empty once each was named. `why` is the supervisor's last reason for sending nothing (`lead working`, `nothing can move without Jay`, `night shift running`, `budget hold`, `project paused`, `input line not empty or not recognised`, …) or `reminded` |
| `PUT /api/work-mode/projects/{project}` | Jay + Developer Unlock | `{on: true\|false}` → the same body as GET; 404 for an unknown project; every project starts off. Event `action.work_mode` (`kind: work_mode_set`). A reminder (event `action.work_mode`, `kind: work_mode_nudge`, the keys only) goes to an idle lead (3 min) whose input line is plainly empty, at most every 10 min and 36 a day per project; 3 in a row with no ticket change rest it for 2 h (`work_mode_rest`), and a ticket change ends the rest. Nothing while the project is paused or its night shift runs. Weekly holds filter reminders as described below. The text grants nothing: never merge or deploy, ask Jay or block. State: `<CCD_STATE_DIR>/work-mode.json` (0600) |
| `POST /api/budgets/week` | Jay + Developer Unlock | CC-064 (a). `{weekUsd, weekTokens?, shares, week?}` saves the weekly estimated-dollar budget: `weekUsd` in US dollars (a number or numeric string, more than 0 and at most 1,000,000, stored in exact cents, half up), `weekTokens` an optional whole-number token limit (**leaving it out saves "no token limit"**, so a client that edits only the amount must send the saved `weekTokens` back, as HQ does), `shares` a whole percent for every app (each 0-100, summing to 100; an app at 0 has no budget), `week` the reset `{weekday 0=Sunday..6, hour 0..23, tz}` (default Monday 00:00 America/Winnipeg). Answers the same `budgetWeek` body as `GET /api/usage`. 400 says what is wrong (the amount, a share that is not whole, shares not adding to 100, an app missing or unknown, a bad week; an amount that is not a finite number in range is a 400 too); 403 for an agent or without Developer Unlock; 503 while the task system is off. Appends one row to the append-only `budget_changes` table (tasks.db v15: actor, via, time, body); the newest row wins and none is ever updated or deleted. Event `action.budget_settings` |
| `POST /api/budgets/release` | Jay + Developer Unlock | `{scope: account\|app, key, week, usd, tokens?}` adds capacity to one held line for the current `weekKey`. Use `*` as the account key and the project key for an app. The latest release for that line and week replaces earlier releases. Returns `{ok, budgetWeek}`. 400 for invalid amounts or a different week, 403 for an agent or missing Unlock, 409 if the line has no active hold, 503 if the task system is off. Event `budget.release` |

With `budget_holds: true` in the startup config, the stronger of the weekly account and project holds applies.
At 80%, agents cannot create tickets or start LOW, MEDIUM or unprioritized work. Agent role records for Fable and
for Opus on tickets outside the risky and needs-Jay exceptions are refused. At 95%, ordinary intake and start are
refused, and remaining gated work requires an already-started URGENT or HIGH ticket. At 100%, gated agent work is
limited to SECURITY tickets and tickets labeled `live` or `incident`. Those tickets are exempt at every level.
An agent cannot raise a priority or add a hold exemption during a hold. At 95% or higher, an agent also cannot
PATCH an ordinary ticket into an already-started status from an earlier status. Refusals return 409 before
recording usage or the step. Merge ready, Go Live, stop dispatches, and safety and result-recording steps continue.
Work-mode reminders name eligible tickets, with exempt tickets first during a hold. Night-shift reminders are skipped from 80%.

Task check, night shift, UI test, dispatch by Jay, and Messages lead start return 409 with
`{ok: false, needsApproval: true, overBudget, error, releasePath}` when a weekly hold applies. Repeat the press
with `overBudgetOk: true` to approve that press and record `budget.over_budget_press`. Stop dispatches skip
confirmation. The hold continues to govern subsequent agent work and reminders. Copy requests for task check,
night shift and UI test skip confirmation.


**Release email (CC-078)** adds no route. It rides on the notify routes, which stay Jay + Developer Unlock to change:

| route | what |
|---|---|
| `GET /api/notify` | `settings.releaseMail` (bool, default false) and `mail: {configured, error, last}`. `error` names the missing key or the file rule that refused it (never a value); `last` is the newest digest over all apps, `{project, window, state, at}`, `state` one of `sending`, `delivered`, `failed`. Never the address, the SMTP host or the password. `status.lastError` (also in `POST /api/notify/test` and `/summary`, and the `notify.failed` event, whose `data.kind` is `<what>` and `data.error` is the line alone) is `<what>: <line>` where the line is only a name from a fixed list of failure classes with a fixed number (`InvalidStatus 403`, `ConnectionRefusedError 111`; any other class is `unexpected error`), or one of ccd's own lines such as `chat.postMessage: invalid_auth`, never the error's own text (CC-106) |
| `PUT /api/notify` | `{releaseMail: true\|false}` (anything else is 400) |
| `POST /api/notify/test` | answers `{ok, slack, ntfy, mail, status}`; `mail` is true only when Release email is on and one test email was accepted. 409 only when Slack, ntfy and Release email are all off |

Effect on a **live** project: a change merged before noon on release day goes out in that night's window; one merged
later waits a week. `deploy-request --env live` records `deploy.heldUntil` (the window's start) and still opens the
deploy gate for Jay (`/work` works `heldUntil` out on every read); `deployed --env live --result pass` is refused (409,
naming the window) until the window opens, and a window that passed without a deploy moves the hold to the next week.
A failed deploy is always recorded. A change with no recorded merge is placed by when its deploy was requested. On a **risky** ticket Jay can approve the deploy gate as
urgent (`confirm {gate: "deploy", urgent: true}`, Developer Unlock; event `pipeline.deploy_urgent`): no window then.
Urgent on any other ticket is refused; risky means sized risky or made risky by the policy. On a `needs:deploy`
gate, urgent carries into the deploy Jay's approval creates. A project that is not live has no window and no banner. The client banner is
one ticket per app in that app's own repository; ccd only serves the window above.
