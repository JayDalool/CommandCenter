# Automatic release: the dry run (CC-081, slice 1)

`server/ccd/autorelease.py` records what each weekly release window would ship for GYST and Command Center, and why
anything would be held. It never deploys, restarts, approves, rolls back or changes a gate. Releases stay Jay's Go
Live press. Design and later slices: [ADR 0010](../adr/0010-automatic-release.md).
Not every window is recorded. Nothing is recorded for a window when, among other cases, ccd does not tick inside it,
the flag is not `dry_run`, the stop file is present, the project is paused or not live, or the window is skipped (see
"Clock and schedule caution"); `autorelease.py` holds the full rule.

## Switch it on (Jay)

1. Release email (CC-078) must be on and the project marked live (Settings). Without a delivered digest every window
   records "no manifest emailed" (a window that is not recorded, see the top of this page, records nothing).
2. In `~/command-center/board/config.json` set `"auto_release": "dry_run"`. Only that exact string turns it on;
   `"on"`, `true` or a typo reads as off, and ccd logs a warning.
3. Restart ccd (`systemctl --user restart ccd`). It reads the value at start.

To switch off: set `"off"` (or remove the key) and restart.

## Stop at once

    touch ~/command-center/state/auto-release.stop      # (anything at that path, a link included) nothing more is written, from the next tick (60 s)
    rm ~/command-center/state/auto-release.stop         # resume

## Drill before relying on it (c7)

During a release window with the dry run on, restart ccd (`systemctl --user restart ccd`), wait two minutes, then
read the ledger (below). Unless that window is skipped (see "Clock and schedule caution"), there must be exactly one
`decision` row for it, and each manifest ticket's timeline shows one `release.dry_run` "would …" entry. If the window
was skipped, there is no new row. The CC-078 tests cover moving the window and a failed send;
the CC-081 tests (`server/tests/test_auto_release.py`, class `Dedup`) cover the same for the dry run.

## Read what it recorded

- `GET /api/release` → `autoRelease.projects.<project>`: `wouldRelease` (the newest decision) and `held`. Deploy
  outcomes are not recorded in this slice (slice 2).
- Each manifest ticket's timeline: `release.dry_run` entries by `system:auto-release`, "manifest ticket eligible to
  release in …; other changes in main are unchecked" or "manifest ticket would hold: …". At most one per ticket and window.
- The raw ledger: `sqlite3 ~/command-center/state/ccd.db "SELECT value FROM kv WHERE key='auto_release:commandcenter'"`.

Each row is the one `decision` of a window (one per project and window, also after a restart). A decision for a window
older than the newest one recorded is refused: it adds no decision row, evicts nothing and changes no `wouldRelease`.
The same tick can still write, though. In order, on that tick: ccd first checks for a hold, and may save one (if that
save is refused, the tick ends there). Then the old window is skipped. Then ccd walks every retained decision row not
yet marked `delivered`, in ledger order. For each such row it writes the row's pending `release.dry_run` ticket
events, then saves the row as `delivered: true`. Any retained pending decision row is finished this way, not only a
later one.

Clock and schedule caution: the guard compares each window with the newest decision on record. If the server clock was
once wrong and ahead, or Jay moves the window to an earlier time (about two hours or more) while the clock is inside
it, real dry-run windows are skipped. Recording resumes only at the next distinct window whose start is at least two
hours after the saved start. A start less than two hours before or after the saved one counts as the same release and
records nothing new. That can take weeks, and the 12-row retention does not shorten it. Only the dry-run record is
affected; nothing is deployed or changed by this. The ledger keeps the newest 12 rows: the 13th decision pushes the oldest out. Rows hold ticket keys, fixed
reasons and times only, never who deployed. A row stays `delivered: false` until every ticket note is written; a
later tick finishes it after a crash or a locked database.

## What each blocker means

| blocker | meaning | what clears it |
|---|---|---|
| no manifest emailed | no delivered digest for this release (none, failed, or may not have been sent) | Release email working before the next window |
| nothing scheduled | the digest listed nothing | nothing to do |
| manifest names a ticket outside the project | the digest listed a key not shaped like this project's (not stored) | check the digest |
| health checks not configured / rollback not configured | the project's policy profile `capabilities` are false | slice 2, then Jay sets them in `policy/projects/<project>.toml` |
| no rehearsal recorded / last rehearsal failed | no passing row in `~/command-center/deploys/<project>/rehearsals.jsonl` | slice 2's release drill |
| no health check recorded | no healthy row in `~/command-center/deploys/<project>/releases.jsonl` (CC-063); absent is never healthy | a release checked healthy |
| last release failed: held until Jay clears it | a failed or inconclusive line in `releases.jsonl`, or a ticket's live deploy recorded fail, newer than the last pass | slice 3 (below) |

Item reasons (one ticket): pulled from the release, ticket not found, not merged and verifying, no live deploy
requested, already deployed, urgent deploy has no window, verification has not passed, waits for a later window.

This slice checks no commit: it does not look at what main would ship, so an "eligible" row speaks of the manifest
tickets only and says nothing about other changes riding along in main. The pinned sha and the range check come with slice 2, once the digest carries a sha.

Expect "not eligible" for both projects until slice 2: capabilities are false and no rehearsal exists.

## A failed-release hold

This slice has no way to clear a hold: it stays in the dry-run record, which acts on nothing. Deleting or editing the
log does not clear it. Jay's clear (Developer Unlock only) comes with slice 3 ([ADR 0010](../adr/0010-automatic-release.md)).
A log line that cannot be read counts as a failure. Nothing is rolled back automatically: rollback stays Jay's, per
the project's own runbook.
