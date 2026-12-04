# Rehearsing go-live on a throwaway copy (CC-123, ADR 0010 prerequisite 1)

Never run `scripts/go-live.sh` in a rehearsal without every override below. Without them it restarts the real
`ccd` unit, writes `~/command-center/deploys`, `~/.claude` skills and settings, posts to Messages on port 7777,
and can fast-forward the live checkout if `CC_REPO` is a worktree of it.

## Recipe

1. **A separate clone**, never a worktree of the live repo: `git clone --no-hardlinks <live repo> /var/tmp/<name>/clone`,
   then check out the commit to rehearse.
2. **A throwaway HOME and data**: `HOME=/var/tmp/<name>/home`, `CCD_DATA_DIR=/var/tmp/<name>/data` (a copy of tasks.db).
3. **Its own port**: `CCD_PORT=<not 7777>`. The release check and the healthy-check ccd use it.
4. **Its own folders**: `CCD_WEB_DIR`, `CCD_BACKUP_DIR`, `CCD_DEPLOY_DIR`, `CCD_LAUNCHER_DIR`, `CCD_SHARE_DIR`, and a
   `CCD_TOKEN_FILE` that is not the live token. Each must be an absolute path (empty or relative exits 2).
5. **A systemctl stub first on PATH**: it answers `systemctl --user show ccd -p ActiveState -p MainPID -p NRestarts`
   and `systemctl --user restart ccd` for the rehearsal's own process, and nothing else. No unit is created.
6. **Run**: `CC_REPO=/var/tmp/<name>/clone PATH=<stub-dir>:$PATH HOME=... CCD_PORT=... bash clone/scripts/go-live.sh`
   from the clone, with `--dry-run` first.

## What stays untouched

The live ccd unit, the live checkout, `~/command-center`, `~/.claude`, Messages, and port 7777. Check with
`ss -ltnp | grep 7777` before and after, and `git -C <live> status` before and after.

## Clean up

Leave the throwaway copies in place and list them; delete nothing without asking.
