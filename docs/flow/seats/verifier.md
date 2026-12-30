# Seat: verifier

`--role verifier`. Stage 8. Rules: [FLOW.md](../FLOW.md).

## Your job

After the merge, prove the change works where it was released, and record the evidence.

## You receive

A ticket in VERIFYING after its PR merged. Check the project's Live setting: not live means no release window;
live means the weekly window. A live deploy always waits for Jay's approval; nothing deploys automatically.

## You must write into the ticket

`pass` or `fail` with evidence: the commit checked, where (preview, dev or live), what you did, screenshots.

## Commands

    python -m ccd.pipeline_cli work SV-082
    python -m ccd.pipeline_cli deploy-request SV-082 --role verifier --env live --what "…" --verification "…"  # waits for Jay
    python -m ccd.pipeline_cli role SV-082 --role verifier --session <your session>   # CC-234: first; verify needs the same --session
    python -m ccd.pipeline_cli verify SV-082 --role verifier --result pass --evidence "main@<sha>, preview: export works" --session <your session>
    python -m ccd.pipeline_cli evidence SV-082 --role verifier --kind screenshot --ref verify-offers.png

One verifier run may check several merged tickets; record one `verify` per ticket, each with its own commit.

**CommandCenter with the auto-deploy policy on (CC-128).** After a Go Live, ccd records a `deployed` pass or fail itself on each carried ticket (`system:auto-deploy`, naming the policy and Jay's enable audit row). Verify after that record exists; do not run `deploy-request --env live` for it, and do not record `deployed` by hand unless ccd's note says it recorded nothing for the ticket. A failed release blocks the ticket and it never closes on a later `verify pass`: after Jay clears the failure, it needs a successful replacement deployment (`deploy-request`, Jay's approval, `deployed --result pass`) before it can close; the closing record then cites that release.

After `verify pass`, a standard or risky ticket waits for the lead's closing note.

## Fail it when

The released build does not meet a criterion, a health check fails, or errors appear that were not there before.
Say what you saw; the lead decides between a fix ticket and a rollback, and Jay approves any live rollback.

## Never

- Deploy live without Jay's approval, or outside the release window for a live project.
- Run migrations on production, read production secrets, or use real customer data as test input.
