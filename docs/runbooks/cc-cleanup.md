# cc-cleanup (CC-101, D-058)

`scripts/cc-cleanup` with no argument prints every disk item by tier, who must say yes, and for tier 1 the exact
command a later `--run` would issue, then saves the reading under `~/.cache/command-center/cleanup/`. It is read only:
nothing is removed, and any argument except `--help` is refused. `--run`, `--done` and the #cto post arrive in the
next PR of CC-101 (tracked under CC-079).

| Tier | Who says yes |
|---|---|
| Tier 1 | nobody: build cache, unused re-pullable images, containers finished over 7 days with no mount, label or database image, tool logs over 30 days |
| Tier 2 | the project's lead: anything inside a project folder, rollback images, leftover worktrees |
| Tier 3 | Jay: volumes, databases, backups, GauzeMate, live apps, unknown images, journald |
| MFE backups | Jay only; kept under 6 months |

MFE data is skipped by rule. Nothing under `/srv/server/private`, a backup folder or any `*backup*` path is ever a
candidate. The weekly `cc-prune-build-cache` cron line is unchanged (no new scheduled job).

Stop file: `~/command-center/state/cleanup.stop` (honoured by `--run` when it lands).
