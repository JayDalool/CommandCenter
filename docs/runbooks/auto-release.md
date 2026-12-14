# Automatic release: the dry run (CC-081, slice 1)

A dry run that only records. For GYST and Command Center it notes what a weekly release window would ship and why
anything would be held. It never deploys, restarts, approves or rolls back; releases stay Jay's Go Live press.
Design and later slices: [ADR 0011](../adr/0011-automatic-release.md).

## The flag

`auto_release` in `~/command-center/board/config.json` is off by default. Only the exact string `"dry_run"` turns it
on; any other value reads as off. ccd reads it at start, so restart ccd after changing it.

## Stop it

Set `auto_release` back to `"off"` (or remove it) and restart ccd. To stop it without a restart, put anything at
`~/command-center/state/auto-release.stop`; recording stops from the next tick (about a minute), and removing the
file resumes it.

## Where the records go

- The ledger, in ccd's state database (key `auto_release:<project>`).
- `release.dry_run` entries on tickets' timelines.
- `GET /api/release`, field `autoRelease`.

## An unreadable ledger

If the saved ledger of a project cannot be read (not JSON, wrong shape, or a non-finite number inside), the project reads
as held with `unreadable: true` and ccd stops recording for it: nothing is written over the bad value until a
readable state replaces it. This slice has no clear; fixing the value by hand is the only way out. No screen shows
this yet; the screen is not built, so check `GET /api/release` for `unreadable`.

`server/ccd/autorelease.py` holds the full rule for when a window is or is not recorded.
