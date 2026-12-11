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
CI was not green, or the first release after rollout (no previous start on record), or go-live could not write its launch context (the writer is cut off after 10 s, `LAUNCH_CONTEXT_TIMEOUT`; the release still restarts and is checked, and go-live says so on stderr). Record each carried ticket by
hand with `deployed`, as before.

## Rotate the developer token (the switch goes off)

Every switch row is signed with `developer.token` (`~/.config/command-center/developer.token`, 0600). Changing the
token therefore makes every old row fail its signature, so the stored record is "not valid" and the policy reads
**off**. That is deliberate: nothing signed by the old token is believed. It also ends every Developer Unlock session.

1. Rotate the token as you do for any developer.token change and restart ccd. Never paste the token into a ticket,
   chat or log.
2. At startup ccd posts the "stored switch record is not valid" note in Messages. Automatic records stay off; record
   each carried ticket by hand with `deployed` until step 4.
3. Pressing **On** is refused with 409 while an invalid row exists, and **Off** writes nothing. There is no button
   that clears the record, by design (an audit row can never be edited or removed).
4. To switch it on again, follow "A stray or invalid switch record" below.

## A stray or invalid switch record (fails closed)

Cause: a `SWITCH` audit row that Jay did not make through the Settings button (a stray insert, a broken audit chain,
a replayed old row), or a rotated developer token (above). ccd fails closed: the policy is **off**, no ticket is
recorded automatically, a note names this runbook at every start, and a per-ticket approval is needed as before.

Recovery (needs Jay; there is no code path that deletes or rewrites an audit row):

1. Ask the lead to list the rows (read only): `SELECT id, actor, verified, summary FROM audit_events WHERE
   method='SWITCH'`. Find the first row that is not Jay's or fails its signature; after a rotation that is row 1.
2. If the rows are only stale (a rotation) or unwanted, Jay decides: stop ccd, restore `tasks.db` from the last backup
   taken before the bad row (go-live keeps `tasks.db.pre-main-*` under its backup dir), start ccd, press **On**. The
   restore loses every change after that backup, so ask Jay first through `pipeline_cli ask`.
3. If you suspect the bad row was written by someone without the token, treat it as a security incident: rotate the
   token first, then restore as above.

Limit: a purpose-built "start a new switch record" step does not exist yet; it needs a ticket and Jay's approval.
