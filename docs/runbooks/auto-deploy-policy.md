# Auto-deploy policy (CC-128): switch it on, off, and what to do when it says nothing

What it does: after a Go Live you pressed, ccd records the release check's verdict (`deployed` pass or fail) on each
CommandCenter ticket the release carried, so the verifier can verify without a per-ticket approval. It deploys,
merges and rolls back nothing. It is off until you turn it on. Rules and limits: docs/SECURITY.md, "Auto-deploy policy".

## Turn it on or off (Jay only)

1. HQ, Settings, Live projects and release day.
2. Unlock Developer mode, then press **On** (or **Off**) on "Automatic deploy records".
3. The row shows the state ccd read back. If it says the stored record is not valid, it stays off: do not press On;
   ask the lead to look at the audit rows with method `SWITCH` first.

It reads the switch when ccd starts, so turn it on before the Go Live you want recorded, not during it.

## Turn it off in a hurry

Press **Off**. Later writes stop at once, even between two tickets of one release. Nothing already recorded is rolled
back: correct a wrong record by hand through the usual ticket steps (`deployed`, `verify`).

## When ccd records nothing

A note in Messages (the Command Center conversation) says why. Common reasons: the release was a branch release or
had no launch context, no Go Live press was on record, ccd restarted during the 3-minute release check, main moved,
CI was not green, or the first release after rollout (no previous start on record). Record each carried ticket by
hand with `deployed`, as before.
