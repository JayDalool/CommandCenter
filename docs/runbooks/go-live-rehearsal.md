# Rehearsing go-live on a throwaway copy (CC-123, ADR 0010 prerequisite 1)

Never run `scripts/go-live.sh` in a rehearsal without every override below. Without them it restarts the real `ccd`
unit, writes `~/command-center/deploys`, `~/.claude` skills and settings, posts to Messages on port 7777, and can
fast-forward the live checkout if `CC_REPO` is a worktree of it.

## What go-live deploys

`go-live.sh` deploys **`origin/main`** of the repository it runs in. A clone's `origin` is the live repository, so a
rehearsal in a plain clone would deploy the live repository's main, not the commit under test. Point the rehearsal
clone at a **rehearsal remote** whose `main` is the commit under test (step 2).

## Recipe

1. **A separate clone**, never a worktree of the live repo:
   `git clone --no-hardlinks <live repo> /var/tmp/<name>/clone`.
2. **A rehearsal remote**: `git init --bare /var/tmp/<name>/origin.git`, push the commit under test to its `main`, then
   `git -C /var/tmp/<name>/clone remote set-url origin /var/tmp/<name>/origin.git`. Check with `git ls-remote`.
3. **A fresh venv for the rehearsal**: `python3 -m venv /var/tmp/<name>/venv` and install `server/requirements.txt`
   into it, then `ln -s /var/tmp/<name>/venv /var/tmp/<name>/clone/server/.venv` (go-live runs
   `server/.venv/bin/python` and `pip install -r`). **Never link the live `server/.venv`**: go-live would change the
   packages the live ccd runs with.
4. **A throwaway HOME and empty database**. Replace `<name>` with the same new rehearsal directory from steps 1–3.
   Both subdirectories must be new. If `mkdir` fails, stop and choose a fresh rehearsal directory.

   ```bash
   rehearsal_root='/var/tmp/<name>'
   export HOME="$rehearsal_root/home" CCD_DATA_DIR="$rehearsal_root/data"
   mkdir -m 700 -- "$HOME" "$CCD_DATA_DIR" &&
     (umask 077; python3 -I -c 'import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute("VACUUM")' "$CCD_DATA_DIR/tasks.db")
   ```

   This creates an empty SQLite database. The rehearsal ccd initializes its schema in step 8.
   Never copy the live `tasks.db` or its sidecar files.
5. **Its own port**: `CCD_PORT=<not 7777>`.
6. **Its own folders, all absolute** (empty or relative exits 2):
   - `CCD_SHARE_DIR=/var/tmp/<name>/share`
   - `CCD_WEB_DIR` must equal `$CCD_SHARE_DIR/web`: deploy-web writes `CCD_WEB_DIR`, and the ccd serves
     `$CCD_SHARE_DIR/web/current`. A different value deploys a UI ccd never serves.
   - `CCD_BACKUP_DIR=/var/tmp/<name>/backups`, `CCD_DEPLOY_DIR=/var/tmp/<name>/deploys/commandcenter`,
     `CCD_LAUNCHER_DIR=/var/tmp/<name>/launcher`.
   - `CCD_TOKEN_FILE=/var/tmp/<name>/ccd.token`, not the live token.
7. **A systemctl stub first on PATH**, in `/var/tmp/<name>/bin/systemctl` (executable). It answers only the rehearsal's
   own ccd process and never a real unit:
   - `systemctl --user show ccd -p ActiveState -p MainPID -p NRestarts` prints the rehearsal process's state;
   - `systemctl --user restart ccd` stops that process and starts the rehearsal ccd (step 8);
   - anything else exits 1.
8. **Start the rehearsal ccd** as a plain process (never a unit), with `env -i` so nothing inherited (a CCD_* variable,
   CCBOARD_HOME, GH_TOKEN) can point it at live state or real PRs. Only the listed variables are set:
   `env -i PATH=/usr/bin:/bin HOME=/var/tmp/<name>/home CCD_PORT=<port> CCD_DATA_DIR=/var/tmp/<name>/data
   CCD_STATE_DIR=/var/tmp/<name>/state CCD_CONFIG=/var/tmp/<name>/config.json CCD_TOKEN_FILE=/var/tmp/<name>/ccd.token
   CCD_SHARE_DIR=/var/tmp/<name>/share CCD_HANDOFF=/var/tmp/<name>/handoff CCD_HERDR_SOCKET=/var/tmp/<name>/no-herdr.sock
   CCD_UI_DIR=/var/tmp/<name>/share/web/current PYTHONUNBUFFERED=1 <venv>/bin/python -m ccd > /var/tmp/<name>/ccd.log 2>&1 &`,
   run from the clone's `server/`. Record its pid in the file the stub reads.
9. **Run**: from the clone, `--dry-run` first, then `bash scripts/go-live.sh` with the env above and
   `PATH=/var/tmp/<name>/bin:$PATH`.

## What stays untouched

The live ccd unit, the live checkout, `~/command-center`, `~/.claude`, Messages, and port 7777. Check with
`ss -ltnp | grep 7777` before and after, and `git -C <live> status` before and after.

## Clean up

Leave the throwaway copies in place and list them; delete nothing without asking.

## The CI gate in a rehearsal (CC-129)

go-live.sh refuses unless main's CI is green on the sha it deploys. A rehearsal target is a throwaway commit with no
main CI run, so the rehearsal needs a `gh` stub on PATH that answers a green backend+web pair for that one sha only
(the same shape as server/tests/test_go_live.py's GH_STUB). Never point a rehearsal at the real GitHub answer for
main, and never leave the stub on PATH for a real release. A rehearsal that runs with no stub must refuse, and that
refusal is the expected result.
