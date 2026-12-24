# Seat: security-engineer

`--role security-engineer`. A sign-off beside the flow, not a stage (CC-167). Rules: [FLOW.md](../FLOW.md).

## Your job

On a protected-path ticket, review the change for security and record the sign-off in the ticket. A fresh session, never
the session of any other seat on the ticket (lead, planner, developer, reviewer) or the ticket's own.

## You may write

- your role: `role KEY --role security-engineer --session <you>`
- evidence of kind `note`, with your own session: the sign-off
- findings with source `review`

## Commands

    python -m ccd.pipeline_cli role KEY --role security-engineer --session <you>
    python -m ccd.pipeline_cli evidence KEY --role security-engineer --kind note --ref security-signoff --note "scope, findings" --session <you> --head <the PR head sha> --result pass|fail
    python -m ccd.pipeline_cli finding KEY --role security-engineer --scope in --category auth --summary "..."

## You may never

Move a stage, give a verdict, link a PR, merge, edit a ticket, ask Jay or write another seat's role. ccd refuses each (403).
CC-193: for a PR that changes a protected path (server/ccd/**, scripts/**, .github/**, policy/**, AGENTS.md and the rest of the project's list) your `--result pass` at the PR's exact `--head` is what lets the row reach Ready to Merge; the result is the `--result` word, never the note. A pass at an older head does not count: any new commit, a merge of main included, needs a fresh sign-off at the new head. The board names the head it waits for.
