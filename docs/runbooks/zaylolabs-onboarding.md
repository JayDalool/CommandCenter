# Zaylo Labs website: onboarding, unpause and rollback

CC-105 registers the Zaylo Labs website as `zaylolabs` (ticket prefix `ZL`), **paused**: registry row and profile
carry one identical reason, `Onboarding: Jay confirms the steps in MY_ACTIONS.md`. Merging that PR changes nothing
until ccd restarts. Seven steps in `docs/jay/MY_ACTIONS.md` are Jay's, in order.

## a. Config entry (step 3/7), only after the row is deployed

Before the restart that loads the row (step 1/7), check that no `zaylolabs` entry exists in
`~/command-center/board/config.json`, and read the website checkout's `.git/config` in full: hooks, `core.fsmonitor`,
filter and diff drivers, `include` and `includeIf` lines (each can pull in another file), and the `origin` remote.
From that restart, ccd runs `git` there and git obeys that file. ccd's own diff turns off external diff tools, but
its other git calls there do not.

After the deploy, add exactly this to `projects`, with no `prefix` and no `repo` (the registry fills both):

    {"key": "zaylolabs", "path": "/srv/server/repos/Zaylolabs-Web", "branch": "main"}

then restart ccd. Without the entry nothing polls and there is no board row, channel post, dispatch, merge or Go Live (the DM and push in limit 7 below do not need it).

## b. What the pause refuses, and what it does not

Refused with the reason (HTTP 409): night shift, task check, UI test, dispatch, merge, Go Live, Slack merge, agent
ticket creation and every agent pipeline step. Jay can still create and read ZL tickets.

Limits Jay should know:

1. An agent can still PATCH, comment, relate and add plain links on a ZL ticket (pinning a PR with `link` is refused), and the project lead agent can add technical milestones.
2. A request without `X-CCD-Actor` counts as Jay, so the pause on pipeline steps binds only agents that say who they
   are.
3. Gate approvals (a live deploy too) from the card or Slack, and answers and prompts Jay types, are not paused.
4. Nothing stops an agent started in herdr in that folder.
5. From the first restart, Workspace reads (files, search, git status and diff) of the checkout open without
   Developer Unlock, and so does git there. Writes, source-control changes and the `repo:ZL`, `codex:ZL` and
   `claude:ZL` terminals still need it. Pausing does not close this; step 1/7 is the check.
6. Work Mode's switch can be turned on for ZL (`work_set` does not check the pause); only its tick is skipped, with
   the note "project paused", so no reminder is typed into the lead's pane.
7. Notify and reports: channel posts for a project need `channels` to map it, and `zaylolabs` is not in the defaults,
   so no channel post exists before step 5/7; once mapped, alerts are not checked against the pause. But the Needs
   You notices do not use a channel and do not check the pause: when a ZL ticket needs Jay (a gate, a question or a
   needs flag), ccd sends the Slack DM and the ntfy push if those switches are on, from the restart that loads the row (step 1/7) on, with no config entry needed. Release email
   and the HQ reports loop over every configured project without a pause check. A message to a paused lead is saved
   and not delivered ("lead-paused") until it is unpaused.
8. If hosting deploys on a push to main, any merge in that repository is the deploy (step 2/7).
9. Still running while paused: PR automation checks ZL's GitHub pull requests on each poll and moves a ZL ticket
   when a PR's title or branch leads with its key (to review, to ready to merge, and to verifying on a merge). It
   runs only once the config entry exists (step 3/7) and has no pause check. Worktree cleanup, on by default, removes
   the worktree of a finished (DONE) ZL ticket when it is clean and fully pushed, with no pause check.
10. Cancelling is not final: an agent can PATCH a ZL ticket's status, and only a ticket with a plan, a recorded
    review or an open gate refuses that. A cancelled ticket with no plan can be reopened this way (see d.1).

## c. Unpause

A separate CC ticket and PR, after steps 1 to 6. It removes the registry `paused` line **and** sets the profile's
`mode`, `paused = ""` and any `[target]` Jay chooses, with the pause tests and the FLOW line updated. One half alone
fails the drift test. Codex reviews it; Jay merges and restarts.
Messages queued for the lead then become eligible for delivery.

## d. Rollback, in this order

1. Jay cancels every open ZL ticket first, archived ones too (no agent step does). Cancelling is not final: an
   agent PATCH can reopen a cancelled ticket that has no plan, so look again after the config entry is removed.
   Archiving alone is not enough:
   it leaves the ticket's status open and pipeline steps do not refuse archived tickets, so an archived open ticket
   can still be stepped once the row is gone. Removing the row clears the
   pause on existing ZL tickets: with no registry row, ccd has no pause to read for `zaylolabs` and does not check the
   config entry, so an agent that declares itself could still step a kept ticket (`ZL-001`) even with the entry
   removed. A `go-live.sh` rollback does the same without a PR. A test pins only the pause helper (no row, no pause),
   not a stepped ticket or a rollback; this is a known limit, not a fix.
   Stop work in ZL sessions; close open `repo:ZL`, `codex:ZL`, `claude:ZL` and ZL ticket terminals.
2. Remove the `zaylolabs` entry from `projects` and `task_projects`, and its `dispatch_projects` and Slack channel
   keys. Restart ccd.
3. If the unpause PR was merged, revert it first; then revert this PR. If a deploy went out through `go-live.sh`,
   roll back or detach it to the build before this row. Restart ccd.

A source rollback reverts the complete PR, its tests included. Removing just the registry row while keeping the
tests makes every import of the tests package fail with `KeyError` at `server/tests/__init__.py:30`.

Never revert the row first: an entry without a prefix stops ccd at start (every project down), and an entry that
names prefix `ZL` loads the project **unpaused**. The `tasks.db` rows (`task_projects` and the ZL tickets) stay, and
`ZL` is never reused.
