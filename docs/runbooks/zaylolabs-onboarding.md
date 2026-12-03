# Zaylo Labs website: onboarding, unpause and rollback

CC-105 registers the Zaylo Labs website as `zaylolabs` (ticket prefix `ZL`), **paused**: registry row and profile
carry one identical reason, `Onboarding: Jay confirms the steps in MY_ACTIONS.md`. Merging that PR changes nothing
until ccd restarts. Seven steps in `docs/jay/MY_ACTIONS.md` are Jay's, in order.

## a. Config entry (step 3/7), only after the row is deployed

Before the restart that loads the row (step 1/7), check that no `zaylolabs` entry exists in
`~/command-center/board/config.json`, and read the website checkout's `.git/config` in full. From that restart, ccd
runs `git` in that checkout and git obeys its config, so read all of it, including any file it includes and the
`origin` remote.

After the deploy, add exactly this to `projects`, with no `prefix` and no `repo` (the registry fills both):

    {"key": "zaylolabs", "path": "/srv/server/repos/Zaylolabs-Web", "branch": "main"}

then restart ccd.

## b. What the pause refuses, and what it does not

Refused with the reason (HTTP 409), for example: night shift, task check, UI test, dispatch, merge, Go Live, agent ticket
creation and agent pipeline steps. This is not a complete list, and some of these apply only once the `zaylolabs`
config entry exists (step 3/7). Jay can still create and read ZL tickets.

The pause does not stop Needs You notices (Slack DM, ntfy), PR automation, worktree cleanup, or agent edits of ZL
tickets (comments, plain links, field changes). From the restart that loads the row, treat ZL tickets as live for those.

Also true, and about your own actions:

- A request without `X-CCD-Actor` counts as Jay.
- Nothing stops an agent started in herdr in that folder.
- If hosting deploys on a push to main, a push to main may deploy the site (step 2/7).

## c. Unpause

A separate CC ticket and PR, after steps 1 to 6. It removes the registry `paused` line **and** sets the profile's
`mode`, `paused = ""` and any `[target]` Jay chooses, with the pause tests and the FLOW line updated. One half alone
fails the drift test. Codex reviews it; Jay merges and restarts.
Messages queued for the lead then become eligible for delivery.

## d. Rollback, in this order

1. Jay cancels every open ZL ticket first, archived ones too (no agent step does), and looks again after the
   config entry is removed. Archiving alone is not enough. Removing the row removes the pause on existing ZL tickets
   (a `go-live.sh` rollback does the same without a PR). A test pins only the pause helper (no row, no pause), not a
   stepped ticket or a rollback; this is a known limit, not a fix.
   Stop work in ZL sessions; close open `repo:ZL`, `codex:ZL`, `claude:ZL` and ZL ticket terminals.
2. Remove the `zaylolabs` entry from `projects` and `task_projects`, and its `dispatch_projects` and Slack channel
   keys. Restart ccd.
3. If the unpause PR was merged, revert it first; then revert this PR. If a deploy went out through `go-live.sh`,
   run the printed rollback's first line as printed (it switches the code, reinstalls server requirements and redeploys
   the web build), then restart ccd (`systemctl --user restart ccd`). Do NOT run its last line, which copies the
   pre-deploy `tasks.db` backup over the database: it would drop ZL tickets made since and undo the step 1
   cancellations.

A source rollback reverts the complete PR, its tests included. Removing just the registry row while keeping the
tests makes every import of the tests package fail with `KeyError` at `server/tests/__init__.py:30`.

Never revert the row first: an entry without a prefix stops ccd at start (every project down), and an entry that
names prefix `ZL` loads the project **unpaused**. On this code-only path the `tasks.db` rows (`task_projects` and the
ZL tickets) stay, and `ZL` is never reused.
