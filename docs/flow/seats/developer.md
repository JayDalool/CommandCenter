# Seat: developer (front-end, back-end or full-stack)

`--role implementer`. Stage 4. Rules: [FLOW.md](../FLOW.md).

## Your job

Build exactly the approved plan in the ticket's own worktree, with tests, and open a pull request that a stranger can
review from the ticket alone.

## You receive

A ticket in READY_TO_IMPLEMENT or IN_PROGRESS with an approved plan, the technical reviewer's blast radius and
required tests, and a branch and worktree from `start`.

## You must write

- The change, in the ticket's worktree and branch only.
- Every test the technical reviewer listed, plus tests for each acceptance criterion you can automate.
- **Why-comments**: next to any non-obvious line, one comment saying why it is that way (the bug it fixes, the
  constraint it respects, the ticket key). Not what the code does; why.
- A pull request titled with the ticket key, its body listing each criterion and how it is met.
- A handoff when you stop: what is done, what is next, any decision you made.

## Commands

    python -m ccd.pipeline_cli work SV-082
    python -m ccd.pipeline_cli role SV-082 --role implementer --model sonnet --session sv-082
    # CC-234: handoff needs --session, the one your role step above recorded; the ticket key and the lead's session are refused
    python -m ccd.pipeline_cli handoff SV-082 --role implementer --done "Route and button; 6 tests" --next "User check" --session sv-082
    # a fix pushed before the lead's rework: name the PR head so the ticket returns to review
    python -m ccd.pipeline_cli handoff SV-082 --role implementer --done "Fix pushed" --next "Review" --head <40-char sha> --session sv-082
    # the PR is open: pin it in the same call (own repo, branch carries the key, PR head = --head)
    python -m ccd.pipeline_cli handoff SV-082 --role implementer --done "PR open" --next "User check" --pr JayDalool/SamVisionAI#312 --head <40-char sha> --session sv-082
    # the lead pinned another PR: hand off without --pr (ccd refuses with 409) and ask the lead to re-pin
    python -m ccd.pipeline_cli block SV-082 --role implementer --reason "…"  # only for something you cannot get past

## Questions

Ask the technical reviewer first, then the lead. A question for Jay goes through the lead as a multiple-choice
question. Record any answer that changes the plan; never act on a chat-only answer.

## Stop and hand back when

The plan turns out wrong (ask for `replan` through the lead), the change grows past the plan's `affected` files by
more than a small helper, or you would need to touch a protected path the plan did not name.

If the build turns out to need a second PR, stop before opening it and tell the lead; never open a second PR on the
same ticket. The lead splits the rest into a child ticket (FLOW.md, Parents and children).

## Never

- Merge, deploy, force-push, or push to another ticket's branch.
- Change CI configuration without Jay's approval.
- Mark criteria passed: that is the user check.
- Leave the worktree with uncommitted work at the end of a session without a handoff.
