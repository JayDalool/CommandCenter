# How work flows

The one rule set for every ticket in every project Command Center runs. Each project's `AGENTS.md` and `CLAUDE.md`
link here and keep only their own project rules. Jay approved this flow on 2026-11-14 ("How work should flow",
seven decisions). The server side is specified in the flow contract; where a step below says **(flow PR)**, the
command arrives with that change and is refused until then.

Read your seat's page, not all of them: [seats/](seats/).

## The idea in four lines

1. One ticket, one owner at a time. You work only on the ticket and stage you were given.
2. A stage is finished when its result is **written into the ticket** through `pipeline_cli`, never when it is
   said in a chat. The next seat starts from the ticket, not from your memory or session.
3. Finish before you start. A ticket waiting for a review is more important than a new one.
4. Code comments say **why**, so the next investigator and reviewer understand the change without you.

## Nine stages

| # | Stage | Seat | Ends when the ticket has |
|---|---|---|---|
| 1 | Intake | [lead](seats/lead.md) | description, size, priority, due date, at least one acceptance criterion, requirements, parent if any |
| 2 | Investigate | [investigator](seats/investigator.md) | reproduced yes/no/n.a., findings, plan (approach, files affected, risk, tests), "before" screenshots |
| 3 | Technical review | [tech-reviewer](seats/tech-reviewer.md) | APPROVE or SEND_BACK, the blast radius, the tests that must exist |
| 4 | Build | [developer](seats/developer.md) | a PR with the change, its tests, and why-comments; handoff written |
| 5 | User check | [user-reviewer](seats/user-reviewer.md) (+ [design-reviewer](seats/design-reviewer.md) when a screen changes) | every criterion pass/fail on the PR's exact head, "after" screenshots |
| 6 | Code review | [code-reviewer](seats/code-reviewer.md) | APPROVE or REQUEST_CHANGES on the exact head, findings |
| 7 | Merge | Jay decides; the lead runs it only on his own "merge it" for that PR and head, with the full SHA as `--match-head-commit` (ccd itself only for small CommandCenter docs/tests tickets with ci/backend and ci/web green, CC-080; flag off) | merged to main |
| 8 | Release | [verifier](seats/verifier.md) | deployed (or release-ready) and checked, with evidence |
| 9 | Done | [lead](seats/lead.md) | closing note: what changed, why, how it was checked, docs updated |

The ways back: technical review sends a plan back to Investigate; a failed user check sends the build back to Build;
a code review asking for changes sends it back to Build. Two rounds at most at each of those three stages: the second send-back
blocks the ticket for the lead (and Jay) to decide. For the user check and code review send-backs, round 1 is run by the lead alone: record rework (code review only; a failed user check
already moves the ticket back), send the findings to the same developer, then a fresh user check (where the route has one) and code review on the new head; Jay hears only at ready to merge or blocked after round 2.

Two rules keep an old approval from outliving what it approved (CC-116, one place: `Pipeline._settle`), and a third lets one
unchanged-diff case through (CC-192):

- **A scope edit drops the check, the approval and Jay's merge OK.** A real change of the criteria (ids or texts), the
  requirements or the size, by anyone and at any status, clears the user check, the code approval and `merge:<head>`
  and closes an open merge gate; a Ready to Merge ticket returns to In Review. A priority or due change, the same list
  again or a reorder drops nothing. A pass counts only for the scope it was given for, and only when every criterion was
  marked in that one call. Not applied once the reviewed PR's merge is recorded.
- **A ticket that went through Verifying with no recorded merge of its reviewed PR loses its approval and merge OK
  when it moves back to an earlier stage** (Jay's drag to Verifying and back, or a block there). The user check stays,
  so the way on is a fresh code review at the same head, then Jay's new merge OK. Rows old code already returned are
  left as they are by the poll, a restart or a handoff; they are settled the next time something moves their status,
  or, for an In Review row, when a fresh APPROVE is recorded: that review consumes Jay's spent merge OK first, so the
  ticket reaches Ready to Merge with a new gate and needs his new OK.
  If GitHub then shows the PR merged, a ticket that was returned to Ready to Merge moves to Verifying and records the
  merge with one `unreviewed_merge` alarm; one Jay returned to In Review by hand waits for his one move to Verifying
  (ccd never undoes a status he set), and a pinned ticket (`pin_merged` never records in Verifying) is freed by the
  same move; verify and close do not read the merge record.
- **A base merge that changes no reviewed line keeps the check and the approval (CC-192).** Every other new PR head drops
  the user check and the approval, as before. A head H1 keeps them only when ccd, from its own GitHub reads, proves all
  three: (1) H1 has exactly two parents and the first is H0, the head the records are bound to; (2) the second parent
  is in the base branch; (3) what the merge adds to H0 is exactly what the base changed (GitHub's compare of H0 against H1 equals H0 against the base, so a line moved elsewhere, or any change the base did not make, drops, and so does any change in a merge made when the base had not moved), and the PR's diff against its merge base is unchanged (GitHub's compare of the second parent
  against H1 equals the one against H0, leaving out only `index` lines and hunk line numbers). Anything else, a gh error
  or timeout, a diff of 300 or more files, over 5 MB, or with a binary file or a carriage return in it, drops them as before; the diffs are read as bytes and compared byte for byte, apart from file-header `index` lines and hunk line numbers. They move to H1 only **after real CI is
  green on H1** (no checks reported is not green; a draft waits too); until then nothing is dropped and nothing
  promotes (a Ready to Merge ticket returns to In Review, keeping both records at H0). Jay's merge OK never carries: a
  new merge gate opens for H1. An approval that went through Verifying, one older than a scope edit, or a user check
  owed for any reason but the head never carries. Each carry writes `pipeline.review_carried` (both heads, `via`, base, reason) to the
  ticket and HQ Activity. A security pass at H0 counts at H1 only through that carry event (never rewritten, the latest security record wins, a fail never carries as a pass), and the check is made in the same poll. **A short chain carries too (CC-211).** When CI is pending on a first base merge and a second lands before it is green (a hold never moves the bound head), or two land between polls, up to 3 base merges H0 to H1 to Hn carry in one step. ccd walks first parents only from Hn to H0 (a path through a second parent never carries), proves every hop alone with the same three checks on its own pair, and also needs the PR's diff at Hn to equal the one at H0; a longer chain, a bad hop, a gh error or a timeout drops as before. The one event names the heads crossed in `via`. A security pass at H0 or at a `via` head counts at Hn only if recorded before the event, and a security fail at any of them holds Hn whenever it was recorded. A risky ticket keeps this carry (CC-118): it needs a pass at its head whatever files it changes, and only a proven base-only merge moves the pass to a new head.

A Ready to Merge ticket that gets a `ui` label has a user check on its route and none done: Jay's merge OK, Merge ready
and ccd's auto-merge refuse it, and the refusal names the way out: the lead's rework and a new commit, the user reviewer
running the user check right there (CC-161: a pass keeps Ready to Merge, a fail sends it back to build), Jay moving it
to In Review, or dropping the label; with no criteria, the lead's replan.

## Three sizes

The lead sets the size at intake. The technical reviewer may raise it, and so may the lead until Ready to Merge (never a lowering). A raise to `risky` after the technical review opens Jay's plan gate and holds start, handoff and Ready to Merge until he answers; the plan review stays. A small ticket past intake is replanned, not raised. Only Jay lowers a `risky`. A ticket whose plan once needed Jay keeps needing him: its `owner:plan` mark is sticky, so a later technical-review approval opens the plan gate again even after the label is gone and the size is lowered (CC-207).

| Size | For | Route |
|---|---|---|
| small | wording, a setting, a one-file fix with a test, or a bundle of small related items (see the bundle rule below) | Intake, Build, Code review, Merge, Release, Done. User check too when the ticket is a UI ticket (`ui` label, needs-ui-review flag or DESIGN type) or when its PR's files at the exact head are anything but docs, tests and server code outside the user-visible list (CC-112) |
| standard | a feature or a bug across several files | all nine |
| risky | security, sign-in, money, data migration, licensed or personal data, a redesign clients notice | all nine, plus Jay approves the plan after Technical review and approves the release |

A ticket with a plan-gate label (`security`, `migration`, `destructive`, `architecture`, `product-decision`,
`ambiguous`, `financial`, `legal`, `gate:plan`), a SECURITY or LEGAL type, or a needs-Jay or needs-legal flag is risky whatever
was typed. The route decides which stages run; a skipped stage is refused by ccd, never chosen by an agent.

**Start needs a size and an approved review (CC-138).** `start` refuses a ticket with no size, and a standard or risky
ticket whose current plan has no approved technical review; a small ticket starts without either. A ticket nobody sized
shows Technical review as owed, never skipped. The way out is the lead's: `replan`, then `criteria --size standard|risky`,
then a new plan that goes through technical review.

A plan recorded on an unsized ticket (CC-191) is never accepted: it stays proposed and the lead is asked for a size
(`waitingOn: lead`). Sizing makes the ticket standard or risky, the investigator records the plan again, and only the
technical review (and Jay's plan gate on a risky ticket) accepts it.

**Bundle exception (Jay to confirm).** Related small requests in one area may be one ticket with several criteria and
stay small only when every item would be small alone, all are in one area, none touches a protected or sensitive path,
and the whole change is at most 3 files plus their tests. Otherwise the bundle is standard.

## Approval tiers (GYST and Command Center)

On GYST and Command Center the technical reviewer records a tier with its reason on every APPROVE (`--tier 1|2|unsure
--tier-reason "…"`; D-010), but only while `plan_tiers` is on. CC-156: it is off now (Jay, "tiers off for now"); with it off,
only a risky plan opens Jay's plan gate and ccd rejects `--tier` with a 400. The tier decides only whether Jay approves the plan first.

- **Tier 2** opens Jay's plan gate and nothing else: a new screen or feature, a database migration, anything customers
  see, the D-007 rails (`autonomy.py`, `broker.py`, `security.py`, `profiles.py`, `merge_policy.py`, `policy/**`, agent
  permissions: `.claude/**`, every dot-path and agent files such as `AGENTS.md` and `CLAUDE.md`), `.github/**` (CI) and, on
  GYST, the D-005 data, auth and crypto paths (`**/models/**`, `**/schema*`, `**/auth/**`, `**/crypto/**`). The path list is
  `tier2_paths` in `ccd/registry.py` and the profile's `[enforced]`.
- **Tier 1 is an explicit list** (answers 307 and 416). ccd refuses it unless every entry of the plan's `affected` list, read exactly
  as the investigator sent it, is `<folder>/<name>.<ext>`: `ext` is on `tier1_exts` (py, ts, tsx, js, jsx, go, sh, md,
  css), the folder is one of `tier1_folders`, or below one, less `tier1_not` (whole path parts: `docs-x/` is not `docs/`), exists at origin's default branch (read with git; unreadable is Tier 2), and it is not a migrations
  folder or a `tier2_paths` match. Command Center's folders: `server/tests`, `web/app/src`, `web/app/tests`,
  `web/app/e2e`, `docs`, less `docs/flow`; no `server/ccd` folder is named. GYST's: `internal/handlers`, `internal/xp`,
  `internal/clock`, `internal/tzdb`, `web/static/js`, `web/static/css`, `docs`, less `docs/agents`. A file at the root or in
  any other folder (`server/ccd`, `scripts`, `launcher`, `internal/db`, `internal/authlimit`, `cmd/passwordhash`,
  `scripts/ops`) is Tier 2. Anything else is Tier 2: a blank, non-string, padded, comma-separated, glob, `..`,
  backslash, leading `/` or `~`, trailing `/` or noted entry (a `(comment)` too), a folder name with a dot used as a file
  (`internal/v1.2`), an empty list, or a plan recorded before ccd kept the raw entries. ccd also refuses Tier 1 when the
  ticket's type or labels (feature, new-screen, customer-facing, migration, auth, privacy; `_` and `-` are the same) already
  make it Tier 2 (the same floor that bars `small`: a reviewer can raise a tier, never lower it below), and when the plan
  needed Jay before (a re-plan stays Tier 2).
- **Tier 1** is a fix, polish, tests or a small change in such files. It goes straight to Build. Jay still merges those PRs.
- **Small tickets are Tier 1** while `plan_tiers` is on (off since CC-156: no tier, no Tier row). They skip technical review, so no tier is recorded; the Work panel shows "Tier: 1 · small ticket".
  A small ticket must exclude every Tier 2 trigger (the bundle rule already keeps protected paths out).
- **Unclear is Tier 2.** An APPROVE without a tier, or with `unsure`, is recorded as Tier 2.
- A tier never lowers a size and never closes a gate that size, labels, flags or type open; Tier 2 changes no size and adds
  no release approval or deploy gate. No review stage is removed: every route keeps code review, and standard and risky
  keep the user check. Every merge and deploy stays with Jay (auto-merge stays off until CC-080 ships).

## Models and usage

Use the cheapest model that can do the seat's work. The agent's own default is the model; a lead never passes a
stronger one for routine work. A stronger model is for a risky plan, architecture, or a bug that survived two review
rounds.

| Model | Used for |
|---|---|
| Haiku | searches (Explore), status checks, relays |
| Sonnet | developers, user-reviewer, design-reviewer, verifier, code review of small tickets, portfolio, finance and accounting agents |
| Opus | the lead by default, investigator, tech-reviewer, security-engineer, software-architect, code review of standard and risky tickets |
| Fable | leads only, for hard work as listed above (a risky plan, architecture, a bug that survived two review rounds); never for a seat agent's routine work |
| Codex | the second code review on risky tickets and protected paths only (a fresh Claude session when Codex is out) |

- Small tickets get one Sonnet code reviewer per round and no second reviewer, unless they touch the repo's protected
  or sensitive paths (its `AGENTS.md` list, which wins over this page): those get Opus plus Codex as for risky tickets.
- On a small ticket, a fix after REQUEST_CHANGES is reviewed by a new fresh Sonnet session on the new head. Standard and risky tickets keep round 2 on the same tier as round 1 (Opus, plus Codex where it applied). The two-round limit stays.
- Codex reviews only risky tickets and protected paths (D-024 clause 15).
- Nothing in ccd enforces models or this split; the lead follows it by instruction.

## What a ticket carries

| Part | Written by |
|---|---|
| Description: the problem or request in plain words | lead or Jay |
| Acceptance criteria: up to 20 lines that must be true when it is done | lead or Jay (only Jay edits them after Investigate, except CC-190: the lead edits the criteria alone of a small ticket still at Ready to Implement with no plan, plan review, gate, branch or worktree, no pin or PR link, no recorded user check and no review head or verdict) |
| Requirements: what must not change, what it depends on | lead |
| Size, parent | lead |
| Priority (urgent, high, medium, low) and due date | lead at intake, and at any stage while the ticket is open; Jay any time. No due date given: the ticket's own, even a past one (it shows overdue; priority and due date no longer order the lead's work, see Work mode), else 2, 5 or 10 days from intake for small, standard or risky |
| Findings and plan | investigator |
| Blast radius and required tests | tech-reviewer |
| Screenshots: before (investigator), after (user-reviewer) | `pipeline_cli evidence` |
| Criteria results | user-reviewer only |
| User-check proof files (opened by ccd, per head) and one observation per criterion, kept apart (CC-104) | user-reviewer, `pipeline_cli user-check --proof` |
| Closing note | lead |
| History: who had it, when, what they handed over | ccd, from the event trail |

Never put secrets, tokens, customer data, licensed data or pasted terminal output in a ticket.

## Requests from Slack and Messages

For GYST and Command Center, the project lead can file a clear request from Jay in the project's conversation as an
Inbox ticket using `pipeline_cli add --from-message`. Use a short summary of the request. The ticket is linked to the
source message, and a repeated filing names the existing ticket. For an unclear request, ask one multiple-choice
question through the existing AskUserQuestion path. File the request once Jay has clarified it.

## Parents and children

- Two levels only: a parent and its children. A child cannot have children.
- **Children finish first, then the parent.** ccd refuses to close a parent while any child is open.
- When the last child closes and the parent is otherwise finished, the parent waits for its lead's closing note.
  Nothing closes it automatically.
- `blocks` stays for order between tickets that are not parent and child.
- **One reviewed PR per ticket (CC-075).** Work split into several PRs is split at plan time into child tickets; the
  parent keeps the last slice. Once a ticket's reviewed PR has merged, a review or user check on any other PR of that
  ticket is refused with 409 that names the merged PR and the `intake --parent` route. A fix after that merge is a new
  ticket, never a rework of the parent. The one exception: a fix after a failed verification of the anchor stays on the same ticket. The exception ends when a later verification passes, or when a later reviewed fix merges and becomes the anchor. A stray unreviewed merge does not change which PR was reviewed.
- **Criteria split between children and parent (CC-168).** A ticket delivered in several PRs is a parent with one child
  per earlier PR. Each child carries, word for word, the criteria its PR delivers, and has its own plan, user check,
  code review and merge at its own PR head. The parent keeps the last PR and the criteria only the finished whole can
  show; its user check at the final head marks every parent criterion. A user check never passes part of a ticket's
  criteria (CC-116), so an early PR is checked through its child, never by a partial pass on the parent. The parent
  reaches DONE only after every child has closed. ccd does not tie a child's criteria to the parent's, so the whole
  check is only as good as the parent's own criteria. Each child pays its own investigation and reviews.
- **Late split (a PR is already open on the parent).** In order: Jay edits the parent's criteria (past investigation
  only he can); the lead files the child with `add`, then `intake CHILD --parent KEY` with the criteria that PR
  delivers; the child is planned and its plan reviewed (`link` is refused before that); the lead pins the open PR to
  the child with `link CHILD --pr owner/repo#N`, then `start` on the PR's own branch. Checks and approvals recorded on
  the parent for that PR do not carry over: the child gets its own. After the move the lead runs `rework` on the
  parent so it goes back to Build for its last PR; until then the parent has no open PR and can show as stale.
  If the parent already holds the pin on that PR, `link CHILD` is refused ("pinned to <parent>"): one PR belongs to one
  open ticket and there is no unpin. The parent's pin is replaced only by pinning the parent to another PR, and a
  ticket that is closed or archived no longer owns its pin.

## Limits that stop half-finished work

- No cap on how many tickets are in Investigate or Build at once (Jay, 2026-11-26): every task can run.
- A review with nobody in the seat holds only its own ticket (CC-160): it shows on its row and on the board, and the
  lead seats a reviewer the moment a ticket reaches review. Other tickets can still start and plan.
- Stale: 48 hours with no recorded step in stages 2 to 6 marks the ticket stale. The lead moves it, sends it back
  or proposes cancelling it (`pipeline_cli stale`; only Jay cancels).
- Two rounds at most per review stage: the second send-back blocks the ticket.
- A blocked ticket names its next step and who owns it (`block … --action "…" --next-owner SEAT`, or a later
  `handoff --next "…" --next-owner SEAT`; the seats are lead, investigator, tech-reviewer, developer, user-reviewer,
  code-reviewer, verifier, jay). One that names neither is marked TRIAGE TODAY in `pipeline_cli tasks`, in every
  project, and is put to the lead the same day. The lead records a next step with its owner, sends it back with
  `rework`, re-plans with `replan` if the assumptions or scope changed, or asks Jay with `ask` (options and a
  recommendation). Keep the blocker visible until there is a recorded decision or a way forward.

## Work mode: work keeps moving

A lead acts when someone messages it. With **work mode** on for a project (Jay's switch in Settings › Operating
profiles; every project starts off), ccd checks once a minute and reminds the idle lead, at most every 10 minutes,
of the tickets that can move without Jay, finishing first: code review, user check and release (verify only), then a
build fixing review findings, other builds, technical review, investigation. Inside a step the lowest ticket number
goes first (first come, first served); priority and due date are shown but do not order the work. New ideas wait in line: an intake ticket is named only when nothing already
started can move, oldest first, and is never dropped or moved aside. Take the tickets in that order, within the
limits above. A ticket that needs Jay: ask or block it (with its next step and owner), then take the next one. A
ticket in intake flagged needs-Jay is not named. A blocked ticket with no next step or owner gets its own line,
"triage today", beyond the three named: once a day each, up to 10 per reminder, the rest in the next one. Jay's own
to-dos and lawyer questions are on it too: the lead still names the next step and owner (`jay` if it is his). The
same mark shows in `pipeline_cli tasks`, work mode or not.
The reminder grants nothing; every gate still waits for Jay. It stays quiet while the project is paused,
the night shift runs or a budget is on hold, rests 2 hours after 3 reminders with no ticket change, and stops for
the day after 36 (per Winnipeg day, even if the switch goes off and on).

## Who answers a question

A developer's question goes to the technical reviewer first, then the lead, then Jay. A question for Jay is a
multiple-choice question with 2 or 3 options, one recommended with a one-line why
(`pipeline_cli ask … --option … --recommend N --why "…"`). Jay always also gets "Something else" and "Talk it
through". Asking does not end your session; the answer comes back to it, or to the lead when it has ended.

A lead acts on the recorded gate decision in the ticket. If Jay writes “approve” in Slack or Messages,
the lead checks the gate record before proceeding. CommandCenter never records a bare approval. "approve KEY" records only an eligible
decision shown to Jay and lists the open gates when it needs him to choose. SamVision and MFE plan approvals
are recorded on the original ticket through CommandCenter.

## Releases

Each project is **Live** or **Not live**; only Jay changes it. Not live: no release window, no banner. Live: one release
a week, Wednesday 10 p.m. America/Winnipeg; merged after noon on release day waits a week; a risky urgent fix needs
Jay's approval to go outside the window. Who runs a deploy does not change: nothing deploys automatically, and a live deploy always waits for Jay. No app is
live today.

**Auto-deploy policy (CC-128, CommandCenter only, off until Jay turns it on in HQ).** It does not deploy: it changes who
writes the record. After a Go Live Jay pressed and `scripts/go-live.sh` ran, ccd records `deployed` pass (release check
healthy) or fail on each CommandCenter ticket that release carried, as `system:auto-deploy`, naming the policy and the
release. No per-ticket approval is asked. The lead gets one Messages note per release (the verifier is not messaged); the verifier then verifies
as usual, and the verification evidence carries the policy and release. If ccd could not prove the release (no launch
context, a branch release, a restart in the check window, main moved on a pass, CI not green) it records nothing and
alerts Jay: record each ticket by hand with `deployed`. Other projects, GYST included, are unchanged. Details and limits:
[docs/SECURITY.md](../SECURITY.md).

## Never, in any seat

- Merge without Jay's own "merge it" for that PR and head (typed to the lead, Merge ready, his Slack reply or his HQ accept (`merge:<sha>`)), or deploy to
  production without his approval (Go Live), run a
  migration on production, or touch secrets.
- Approve, review or user-check work you planned, built or assigned.
- Change your own or another agent's permissions, or create an agent. A lead may propose staffing; Jay decides.
- Mark a stage done that you did not do, or skip one.
- Write as Jay (no `X-CCD-Actor`, or `jay`) or under another seat's session, record a check you did not run, or retry a
  refused step another way (CC-234).
- Edit the protected rails without Jay: see the repository's `AGENTS.md`.
- Work on a paused project (GauzeMate and the Zaylo Labs website today).

## Seats and the pipeline roles

| Seat | `--role` | Page |
|---|---|---|
| lead | `coordinator` | [lead](seats/lead.md) |
| investigator | `planner` | [investigator](seats/investigator.md) |
| tech-reviewer | `tech-reviewer` (flow PR) | [tech-reviewer](seats/tech-reviewer.md) |
| developer | `implementer` | [developer](seats/developer.md) |
| user-reviewer | `user-reviewer` (flow PR) | [user-reviewer](seats/user-reviewer.md) |
| design-reviewer | `design-reviewer` (flow PR) | [design-reviewer](seats/design-reviewer.md) |
| code-reviewer | `reviewer` | [code-reviewer](seats/code-reviewer.md) |
| verifier | `verifier` | [verifier](seats/verifier.md) |
| security-engineer | `security-engineer` (security record only, no stage; approves nothing, Jay approves merges; CC-193: its `--head`-bound `--result pass` is what a protected-path PR, or any risky ticket's PR, waits for before Ready to Merge (CC-118); a pass under the planner's, the developer's or the ticket's own session never counts) | [security-engineer](seats/security-engineer.md) |

First record yourself in your seat: `python -m ccd.pipeline_cli role KEY --role <role> --model <model>
--session <your session>`. All commands run from `server/` on jay-server. Every write is
recorded as `agent:<role>`. A refused step prints one line saying why and exits 1: read it and do what it says,
never retry the same command unchanged.

**Your seat's session (CC-234).** `handoff`, `role` and `verify` need `--session`, and it must be the session your own
seat's `role` step recorded last (`role KEY --role <your seat> --session S`, then `--session S` on every handoff and
verify). The ticket key is not a session. A seat's `role` step is written as that seat's own `agent:<role>`: the lead
cannot record the developer's seat, and a session that ever held the coordinator seat on the ticket never takes
another seat. A code review and a security pass read every other seat's session on the ticket, past seats included, as
barred. On `handoff`, `role`, `verify`, `plan`, `evidence`, `finding`, `review`, `plan-review` and `user-check`, a
request that names no actor is refused 403 (it is not Jay); Jay writes them only with Developer Unlock.

## Small tickets and the user check by files (CC-112)

A `docs`, `tests` or `chore` label never exempts a PR. A small ticket skips the user check only when ccd has read the
PR's complete changed-file list at the head being decided and every file is a document (`*.md` or `*.rst` anywhere outside the folders below, or a prose file (`*.md`, `*.rst`, `*.txt`, `*.adoc`) under `docs/`; none of them under
`web/`, `public/`, `static/`, `templates/`, `frontend/` or `ui/`, which are served to people) or a test. Anything else owes the check: app code, styles, assets, repo scripts outside `server/`, and the ten modules listed as USER_VISIBLE in server/ccd/flow.py (notify, leadchat, releasemail, chat, hq, daemon, autodeploy, budgets, release_check, pipeline). Other `.py` files directly in `server/`, `server/ccd/` or `server/scripts/` owe no screen check but need their tests and an independent review. A server file outside that list (a server
change can alter what a person sees; the lead may size the ticket down, never relabel it), a rename or copy (the old
path is not known), a list that is missing, cut short (over 100 files) or read for another head. A new head is read
again at the next poll and drops the old check and approval. A late poll response (not strictly newer than the last one applied for the PR) or one for another PR than the ticket names changes nothing: it does not replace the read and does not clear a check or an approval. An unread list is not an exemption: the ticket shows
`flow.userCheckWhy` and the next poll retries; the lead waits for it, or puts the `ui` label on the ticket to start the
check now. ccd stores the read in `ticket_flow.rounds.surface` (no schema change).
