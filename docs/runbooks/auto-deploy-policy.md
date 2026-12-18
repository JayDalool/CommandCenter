# Auto-deploy policy (CC-128): switch it on, off, and what to do when it says nothing

What it does: after a Go Live you pressed, ccd records the release check's verdict (`deployed` pass or fail) on each
CommandCenter ticket the release carried, so the verifier can verify without a per-ticket approval. It deploys,
merges and rolls back nothing. It is off until you turn it on. Rules and limits: docs/SECURITY.md, "Auto-deploy policy".

## Turn it on or off (Jay only)

1. HQ, Settings, Live projects and release day.
2. Unlock Developer mode, then press **On** (or **Off**) on "Automatic deploy records".
3. The row shows the state ccd read back. If it says the stored record is not valid, it stays off. Pressing On writes the
   next row, linked to the newest one (see "A stray or invalid switch record" below); look at the audit rows with
   method `SWITCH` first if you do not know why it is invalid.

It reads the switch when ccd starts, so turn it on before the Go Live you want recorded, not during it.

## Turn it off in a hurry

Press **Off**. Later writes stop at once, even between two tickets of one release. Nothing already recorded is rolled
back: correct a wrong record by hand through the usual ticket steps (`deployed`, `verify`).

## When ccd records nothing

A note in Messages (the Command Center conversation) says why. Common reasons: the release was a branch release or
had no launch context, no Go Live press was on record, ccd restarted during the 3-minute release check, main moved,
CI was not green, or the first release after rollout (no previous start on record), or go-live could not write its launch context (the writer is cut off after 10 s, `LAUNCH_CONTEXT_TIMEOUT`; the release still restarts and is checked, and go-live says so on stderr). Record each carried ticket by
hand with `deployed`, as before.

## Press, launch ID and a failed live release

Each Go Live press for CommandCenter gives the coordinator a one-time launch ID in its message. After you confirm the deploy in the pane, the coordinator runs `scripts/go-live.sh --launch-id <ID>`. ccd counts the press only if the launch carries that exact ID, the ID is unused, and the press was made within the hour (3600 s) before the launch and not after it. The ID is stored before the message goes out: if it cannot be stored, the press is refused (503, "Go Live could not be recorded, nothing was sent") and nothing is delivered, so the older press stays as it was. The one exception is a switch that reads as confirmed off (read, off, nothing invalid): then the press goes out without an ID and records nothing automatically. An unreadable or invalid switch is refused like On. A ticket you pulled in Slack (before the press, or while the release runs) gets no automatic record and keeps its live-deploy gate; the notice lists it as "Withheld by you in Slack, not recorded". If the Slack pulls cannot be read, or the press record is an older one without the pull list (or one that is not a list of ticket keys), nothing is recorded automatically for that run and the notice says so; record by hand. If the pulls become unreadable part-way through the records, the tickets already recorded stay recorded, and the notice lists only the rest ("for the rest"): record those by hand. A pull list that is not what ccd writes counts as unreadable, never as "none pulled": a Go Live press is then refused (503) and the HQ review says the pulls could not be read. After a release that withheld a ticket, the next normal release no longer contains that merge SHA (it is already live), so once the hold is lifted the ticket is NOT recorded automatically: record it by hand with `deployed` (then `verify`) as in the steps above. A process of that user can change or forge the switch's records; the owner accepted that risk. If the delivery then fails, the older press's ID is put back (not if a newer press stored its own meanwhile); if ccd restarts in between, the older press is gone and nothing is recorded automatically. A newer successful press cancels the older one: if two successful presses fall between the older press and the launch, ccd records nothing. A newer press replaces the older press's ID; an ID is spent at the first start that carries it. The ID is not a secret and not a permission to deploy: you still confirm the deploy in the pane. Run go-live without the ID and it works as before, but ccd records nothing automatically and leaves the "no Go Live press was on record" note above; record the tickets by hand. A preview or dev deploy request is refused (409) only over an automatic live failure in CommandCenter, so that ticket stays open until a live record succeeds: redeploy live, then record it. Other projects, and failures recorded by hand, are not affected.

## After an upgrade that changes the row format

Rows written before the `prev=` link existed do not match the current format, so after such an upgrade the switch reads
**off** and ccd posts the "stored switch record is not valid" note at start. Jay presses **On** (Developer Unlock) once; that
writes a new, linked row and nothing is deleted. Until then record each carried ticket by hand with `deployed`.

## Rotate the developer token (the switch goes off)

Every switch row is signed with `developer.token` (`~/.config/command-center/developer.token`, 0600). Changing the
token makes every old row fail its signature, so the stored record cannot be verified and the policy reads **off**. That is
deliberate: nothing signed by the old token is believed. It also ends every Developer Unlock session.

1. Rotate the token as you do for any developer.token change and restart ccd. Never paste the token into a ticket,
   chat or log.
2. At startup ccd posts the "stored switch record is not valid" note in Messages, and Settings shows "The stored switch
   record cannot be verified". Automatic records stay off; record each carried ticket by hand with `deployed` until
   step 3.
3. Jay unlocks Developer mode with the new token and presses **On** (HQ, Settings, Live projects and release day). That
   writes the next switch row, signed with the new token, numbered and linked after the newest row. The earlier rows
   are kept as they are, unverified; none is edited or deleted, and no database restore is needed.
4. Check the row shows On. It takes effect for the next ccd start, as always.

## The record cannot be verified and you did not rotate the token

Settings says "It may be left over from a rotation of the developer key, or forged." ccd cannot tell the two apart: the
newest row is well formed and its signature does not verify with the current token. Do not press On yet.

1. Open Audit in Settings and look at the `SWITCH` rows: who wrote them and when.
2. Ask the lead to look at them with you. Keep recording each carried ticket by hand with `deployed` meanwhile.
3. Once you are satisfied, press **On** as above. It writes the next linked row; the rows you looked at are kept.

## A stray or invalid switch record (fails closed)

Cause: a `SWITCH` audit row that Jay did not make through the Settings button (a stray insert, a replayed old row, a
row taken out of the middle), or a rotated developer.token (above). ccd fails closed: the policy is **off**, no ticket
is recorded automatically, and a note names this runbook at every start.

Recovery is the same as after a rotation: Jay presses **On** with Developer Unlock, which writes the next row, signed with the current token and linked after the newest row; the
stray or old rows are then history (kept, never edited or deleted). **Off** over an invalid record writes a normal signed Off row, linked to the newest row, so it sticks even if the stray row is removed or the old token comes back. Over a broken audit chain Off is refused (409): the record already counts as off, the press could not be saved, and this runbook says what to do. Off over a record ccd could not read at all is refused with a 500 (it is not reported as done); try again. No audit row is ever edited or
deleted.

One case is different: if the note says the audit chain is broken, **On** is refused (409) because a new row cannot repair
the chain. Ask the lead to look at it first.

Trust boundary: the one Unix user that runs ccd, go-live and the agents (docs/SECURITY.md). A process of that user can change or forge the switch's records; the owner accepted that risk.
