#!/usr/bin/env bash
# go-live.sh — switch the LIVE Command Center (127.0.0.1:7777) to origin/main, safely, in one step.
#
#   scripts/go-live.sh [--dry-run] [--branch <name> --i-know] [--launch-id <32 hex>]
#
#   scripts/go-live.sh --dry-run                  # print the target sha, the new commits and the rollback runbook; change nothing
#   scripts/go-live.sh                            # deploy origin/main
#   scripts/go-live.sh --branch <name> --i-know   # emergency only: deploy another branch
#   scripts/go-live.sh --launch-id <id>           # CC-128: the one-time ID ccd put in the Go Live message; optional. It only
#                                                 # lets ccd match this release to that press; it is no permission to deploy
#   CC_REPO=/srv/server/repos/CommandCenter bash go-live.sh   # run a copy fetched from the branch
#
# main is the reviewed release line. Any other branch is unreviewed and needs --branch <name> --i-know.
#
# Run it on jay-server from the live checkout (/srv/server/repos/CommandCenter). It:
#   1. refuses if tracked files have uncommitted changes (untracked files such as .claude/ are left alone)
#   2. fetches, prints the target sha, the new commits and the commits leaving live (live = the commit named by
#      the UI release ccd serves, else HEAD), and refuses if the local branch has diverged
#      (--dry-run stops here and writes nothing)
#      CC-129: then the CI gate (server/ccd/ci_gate.py) refuses unless main's CI is a green backend+web pair on
#      that exact sha; --i-know does not skip it. The switch fast-forwards to that sha and nothing else.
#   3. backs up tasks.db with SQLite's backup API (~/command-center/backups/tasks.db.pre-<branch>-<stamp>;
#      CCD_BACKUP_DIR names another absolute folder for a rehearsal)
#   4. frees the branch if another worktree (e.g. ~/cc-preview) has it checked out (that worktree is
#      left on the same commit, detached — its files do not change)
#   5. switches to the branch and fast-forwards it to origin
#   6. installs the server requirements, builds and installs the UI as an atomic release, and rebuilds the
#      Windows launcher offered under Settings → Desktop app
#   7. links Claude's /night-shift and /ui-test skills into ~/.claude/skills and sets the AskUserQuestion hook in
#      ~/.claude/settings.json (scripts/install-claude-commands.sh)
#   8. leaves ccd the launch context (CC-128, server/ccd/launch_context.py), then restarts ccd (which applies any
#      additive tasks.db migration)
#   9. runs the release check (server/ccd/release_check.py) for about 3 minutes in this pane (CC-063): it changes
#      nothing. Healthy: one line, exit 0. Not healthy: it alerts Jay in Messages and here, linking the rollback
#      runbook, and go-live exits non-zero (3 failed, 2 the check could not run or gave a code it
#      does not use, 1 stopped part-way or the restart failed): do NOT record the deploy as a pass. go-live prints no rollback
#      commands and never rolls back: a wrong rollback (an old release on a newer database, a step failing
#      half-way) is worse than waiting for Jay (Q220), who follows the runbook.
# It never deletes anything and never touches herdr or any agent.
set -Eeuo pipefail

usage() {
  echo "usage: go-live.sh [--dry-run] [--branch <name> --i-know] [--launch-id <32 hex>]   (default branch: main, the reviewed release line)" >&2
  exit 2
}
BRANCH=main
DRY_RUN=0
I_KNOW=0
LAUNCH_ID=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --i-know) I_KNOW=1 ;;
    --launch-id)
      # CC-128: exactly what ccd issues (32 lowercase hex); anything else is a usage error before anything changes.
      [ $# -ge 2 ] || usage
      [[ "$2" =~ ^[0-9a-f]{32}$ ]] || usage
      LAUNCH_ID="$2"
      shift ;;
    --branch)
      [ $# -ge 2 ] || usage
      case "$2" in ""|-*) usage ;; esac
      BRANCH="$2"
      shift ;;
    *) usage ;;
  esac
  shift
done
# BRANCH must be a plain branch name: never a refspec (main:refs/heads/x, feature:refs/remotes/origin/main, main:).
case "$BRANCH" in *:*|*@\{*) usage ;; esac
git check-ref-format --branch "$BRANCH" >/dev/null 2>&1 || usage
git check-ref-format "refs/heads/$BRANCH" >/dev/null 2>&1 || usage
if [ "$BRANCH" != main ] && [ "$I_KNOW" != 1 ]; then
  echo "go-live: $BRANCH is not main; deploy only reviewed main, or add --i-know" >&2
  exit 2
fi

REPO="${CC_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DB="${CCD_DATA_DIR:-$HOME/command-center/data}/tasks.db"
# CC-063: the backup folder is overridable like the other paths, so a rehearsal on a throwaway copy never writes
# into the live one. The default is unchanged. Empty or relative would silently write into the live folder or
# under the checkout, so both are refused before anything changes.
BACKUPS="${CCD_BACKUP_DIR-$HOME/command-center/backups}"
case "$BACKUPS" in
  /*) ;;
  *) echo "go-live: CCD_BACKUP_DIR must be an absolute path (got '$BACKUPS'); nothing was changed" >&2; exit 2 ;;
esac
# CC-123: the release log folder is overridable too (default unchanged). Same rule as the backup folder: empty or
# relative is refused, because it would write into the live folder or under the checkout.
DEPLOY_DIR="${CCD_DEPLOY_DIR-$HOME/command-center/deploys/commandcenter}"
case "$DEPLOY_DIR" in
  /*) ;;
  *) echo "go-live: CCD_DEPLOY_DIR must be an absolute path (got '$DEPLOY_DIR'); nothing was changed" >&2; exit 2 ;;
esac
PORT="${CCD_PORT:-7777}"
cd "$REPO"

# Only real changes to tracked files stop the switch. Untracked files (e.g. Claude Code's local .claude/)
# are left exactly where they are; git itself refuses the switch if the branch would overwrite one.
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "go-live: $REPO has uncommitted changes to tracked files; commit or stash them first:" >&2
  git status --short --untracked-files=no >&2
  exit 1
fi
HEAD_SHA="$(git rev-parse HEAD)"
# What is live is what ccd serves: deploy-web.sh names each UI release <stamp>-<rev>[-dirty] from the commit it
# was built at, and ccd was restarted on that same commit. It is used only to list commits and to label the log;
# it is never a rollback target, because go-live prints no rollback commands (CC-063, Q220).
WEB="${CCD_WEB_DIR:-$HOME/.local/share/command-center/web}"
PREV_LINK="$(readlink "$WEB/current" 2>/dev/null || true)"
PREV_SHA=""
PREV_WEB_NAME=""
if [ -n "$PREV_LINK" ]; then
  case "$PREV_LINK" in /*) prev_dir="$PREV_LINK" ;; *) prev_dir="$WEB/$PREV_LINK" ;; esac
  prev_rev="$(basename "$PREV_LINK" | cut -s -d- -f2)"
  # Only a hex revision names a commit: "manual-HEAD" must not resolve to the current HEAD (Codex r4).
  case "$prev_rev" in *[!0-9a-f]*) prev_rev="" ;; esac
  if [ -n "$prev_rev" ] && [ -f "$prev_dir/index.html" ]; then
    PREV_SHA="$(git rev-parse -q --verify "$prev_rev^{commit}" 2>/dev/null || true)"
    [ -z "$PREV_SHA" ] || PREV_WEB_NAME="$(basename "$PREV_LINK")"
  fi
fi
if [ -z "$PREV_SHA" ]; then
  echo "note: no previous release is recorded ($WEB/current names no commit this checkout has, or no index.html)"
elif [ "$PREV_SHA" != "$HEAD_SHA" ]; then
  echo "note: the checkout is at ${HEAD_SHA:0:12} but live is ${PREV_SHA:0:12}; commit lists use live"
fi
safe="$(echo "$BRANCH" | tr '/' '-')"
backup="$BACKUPS/tasks.db.pre-$safe-<stamp>"

# The one rollback text go-live ever prints: a pointer, never commands. Which steps are safe depends on the schema
# the old release supports and on rows written since, which a script cannot judge (Q220). Never "cp <backup>
# tasks.db": it loses every row written since go-live (Q182).
# The runbook index (docs/runbooks/ has no README.md): Jay picks the page for the schema the release has (Q296).
RUNBOOK="$REPO/docs/runbooks/"
RUNBOOK_URL="https://github.com/JayDalool/CommandCenter/tree/main/docs/runbooks"
rollback_text() {
  echo "Rollback: nothing was rolled back and go-live prints no rollback commands. If Jay decides to go back, follow"
  echo "  the runbook index: $RUNBOOK ($RUNBOOK_URL), the tasks-db-vN-rollback.md page for the schema in use."
  [ -n "$PREV_SHA" ] || echo "  No previous release is recorded for this deploy, so there is nothing recorded to go back to."
  echo "  The tasks.db backup is $backup; never copy it over tasks.db (it loses rows written since go-live)."
}

echo "== fetch $BRANCH"
git fetch -q origin "refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"
TARGET="$(git rev-parse "origin/$BRANCH")"
echo "== deploying $BRANCH @ $TARGET"
if [ "$BRANCH" != main ]; then
  echo "!! NOT main: $BRANCH has not been reviewed for release (--i-know given)"
fi
if [ -n "$PREV_SHA" ]; then
  log="$(git log --oneline "$PREV_SHA..origin/$BRANCH")"
  echo "${log:-(already at target)}"
  leaving="$(git log --oneline "origin/$BRANCH..$PREV_SHA")"
else
  echo "(no previous release is recorded: cannot list the new commits)"
  leaving=""
fi
echo "leaving live:"
echo "${leaving:-(none)}"

# A local branch that is not behind origin (diverged or ahead) cannot be fast-forwarded: stop before any change.
if git show-ref -q --verify "refs/heads/$BRANCH" && ! git merge-base --is-ancestor "$BRANCH" "origin/$BRANCH"; then
  echo "go-live: local $BRANCH has diverged from origin/$BRANCH; fix it by hand first (nothing was changed)" >&2
  exit 1
fi

# CC-129: deploy only what main's CI says is green on this exact sha. The gate runs for every branch (a
# non-main branch never has a main CI run, so --i-know cannot get it past the gate), before the dry-run exit, so a
# dry run gives the same verdict a real run would. It is read-only; see server/ccd/ci_gate.py.
if ! python3 -I "$REPO/server/ccd/ci_gate.py" --sha "$TARGET"; then
  echo "go-live: main CI is not green on ${TARGET:0:12} (nothing was changed)" >&2
  exit 1
fi

if [ "$DRY_RUN" = 1 ]; then
  echo
  echo "Rollback would be:"
  rollback_text
  echo
  echo "(dry run: nothing was changed)"
  exit 0
fi

stamp="$(date +%Y%m%dT%H%M%S)"
backup="$BACKUPS/tasks.db.pre-$safe-$stamp"
mkdir -p "$BACKUPS"
if [ -f "$DB" ]; then
  echo "== back up tasks.db -> $backup"
  server/.venv/bin/python - "$DB" "$backup" <<'PY'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
else
  echo "== no tasks.db at $DB (nothing to back up)"
fi

# A branch can be checked out in one worktree only: detach any other worktree that holds it.
other="$(git worktree list --porcelain | awk -v b="refs/heads/$BRANCH" -v me="$REPO" '
  /^worktree /{w=substr($0,10)} $0=="branch " b && w!=me {print w}')"
if [ -n "$other" ]; then
  echo "== $other has $BRANCH checked out; detaching it there (its files stay as they are)"
  git -C "$other" switch -q --detach
fi

# The old ccd's process id (read only), so the check can tell the new process from it. Unknown stays 0. `timeout`
# bounds it: an unavailable user bus must not stall the deploy (Codex r4).
OLD_PID="$(timeout 5 systemctl --user show ccd -p MainPID --value 2>/dev/null || true)"
case "$OLD_PID" in ""|*[!0-9]*) OLD_PID=0 ;; esac

# From here on the checkout, the UI or ccd may be half changed. A failing step must say where it stopped and point at
# the runbook, not just exit (before CC-063 set -e left no text at all). Nothing is rolled back for you.
STEPS="$(mktemp)"
trap 'rm -f "$STEPS"' EXIT
STEP="switch to $BRANCH"
rollback_text > "$STEPS"
on_err() {
  local rc=$?
  trap - ERR
  echo "go-live stopped at: $STEP (exit $rc). Nothing was rolled back." >&2
  cat "$STEPS" >&2
  echo "go-live: do not record deployed as pass" >&2
  exit 1
}
trap on_err ERR

echo "== switch to $BRANCH"
if git show-ref -q --verify "refs/heads/$BRANCH"; then
  git switch -q "$BRANCH"
  # CC-129: fast-forward to the sha the gate checked, not to whatever origin/$BRANCH says by now.
  git merge -q --ff-only "$TARGET"
else
  git switch -q -c "$BRANCH" --track "origin/$BRANCH"
  git merge -q --ff-only "$TARGET"
fi
if [ "$(git rev-parse HEAD)" != "$TARGET" ]; then
  echo "go-live: the checkout is not at the checked sha ${TARGET:0:12} (nothing was deployed)" >&2
  exit 1
fi
echo "   now at $(git rev-parse --short HEAD)"

STEP="server requirements"
echo "== server requirements"
server/.venv/bin/pip install -q -r server/requirements.txt

STEP="UI release"
echo "== UI release"
scripts/deploy-web.sh
NEW_LINK="$(readlink "$WEB/current" 2>/dev/null || true)"

STEP="Windows launcher"
echo "== Windows launcher (Settings → Desktop app download)"
LAUNCHER_VERSION=""
if command -v go >/dev/null 2>&1 || [ -x "$HOME/.local/go/bin/go" ]; then
  if scripts/build-launcher.sh >/dev/null; then
    LAUNCHER_VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' \
      "${CCD_LAUNCHER_DIR:-$HOME/.local/share/command-center/launcher}/launcher.json" 2>/dev/null || true)"
    echo "   CommandCenter.exe ${LAUNCHER_VERSION:+$LAUNCHER_VERSION }ready to download"
  else
    echo "   launcher build failed (Command Center itself is unaffected): run scripts/build-launcher.sh to see why"
  fi
else
  echo "   Go is not installed here; the Desktop app page keeps the old exe"
fi

STEP="Claude skills"
echo "== Claude skills (/night-shift, /ui-test) and the AskUserQuestion hook"
scripts/install-claude-commands.sh | sed 's/^/   /'

STEP="launch context"
# CC-128: tell ccd which release this restart is, for every branch (a branch release replaces a main one, so an old main
# context never outlives it). ccd's auto-deploy policy reads it once at startup and also needs Jay's audited Go Live
# press; a missing context only means no automatic records, so a failure here never stops the release.
# The helper is bounded on its own (LAUNCH_CONTEXT_TIMEOUT, default 10 s): a writer that stalls takes the same path as
# a missing helper, so the restart and the release check still run (Codex review P1). The warning is best effort too:
# with stderr closed an unguarded echo would fire the ERR trap before the restart (P2).
# GNU timeout treats 0 as "no limit", so the override must be a plain positive whole number of seconds (at most 120);
# anything else falls back to 10 (Codex review of c615b11, P2).
LC_TIMEOUT="${LAUNCH_CONTEXT_TIMEOUT:-10}"
case "$LC_TIMEOUT" in
  *[!0-9]*) LC_TIMEOUT="" ;;
  # Bound the normalized digits before numeric comparison. Bash can wrap a huge decimal into 1..120 (CC-128).
  *) LC_TIMEOUT="${LC_TIMEOUT#"${LC_TIMEOUT%%[!0]*}"}" ;;
esac
if [ -z "$LC_TIMEOUT" ] || [ "${#LC_TIMEOUT}" -gt 3 ] || [ "$LC_TIMEOUT" -gt 120 ]; then
  LC_TIMEOUT=10
  echo "go-live: invalid LAUNCH_CONTEXT_TIMEOUT; using 10 seconds" >&2 || true
fi
LC_LAUNCH=()
[ -z "$LAUNCH_ID" ] || LC_LAUNCH=(--launch "$LAUNCH_ID")
timeout -k 2 "$LC_TIMEOUT" python3 -I "$REPO/server/ccd/launch_context.py" \
    --file "$DEPLOY_DIR/launch-context.json" --branch "$BRANCH" \
    --to "$(git rev-parse HEAD)" --from "$PREV_SHA" --web "$(basename "$NEW_LINK")" ${LC_LAUNCH[@]+"${LC_LAUNCH[@]}"} \
  || { rm -f "$DEPLOY_DIR/launch-context.json" 2>/dev/null || true
       echo "go-live: the launch context was not written; no automatic deploy records for this release" >&2 || true; }

STEP="restart ccd"
echo "== restart ccd"
# A failing restart no longer aborts: the release check below sees an inactive unit and reports it with the steps.
# The failure is kept: a later healthy-looking sample must not turn it into exit 0 (Codex r3).
RESTART_FAILED=0
RESTART_ARG=()
systemctl --user restart ccd || { RESTART_FAILED=1; RESTART_ARG=(--restart-failed); echo "go-live: systemctl restart ccd failed; the release check still runs" >&2; }

# The release check watches ~3 minutes and changes nothing (CC-063). Run go-live under the 10-minute Bash limit.
STEP="release check"
echo "== release check (about 3 minutes; it changes nothing)"
check_rc=0
python3 -I "$REPO/server/ccd/release_check.py" --port "$PORT" --steps-file "$STEPS" \
    --log-file "$DEPLOY_DIR/releases.jsonl" \
    --token-file "${CCD_TOKEN_FILE:-$HOME/.config/command-center/ccd.token}" \
    --from "$PREV_SHA" --to "$(git rev-parse HEAD)" --web "$(basename "$NEW_LINK")" --prev-web "$PREV_WEB_NAME" \
    --old-pid "$OLD_PID" "${RESTART_ARG[@]}" || check_rc=$?
# 0 (healthy) and 3 (failed) are the checker's only verdicts (a stray 4 is an old checker's "unclear": failed, never healthy).
# Anything else, 5 (an old checker's "healthy but not logged") included, means no verdict: no python3, a missing or broken file, a crash. Say so and point at the runbook instead of passing a stray 1, 5 or 127 through; it is never healthy.
case "$check_rc" in
  0|3) ;;
  4) echo "go-live: the release check exited 4, which it no longer uses: treated as failed" >&2; check_rc=3 ;;
  *) echo "go-live: the release check could not run (exit $check_rc)" >&2; cat "$STEPS" >&2; check_rc=2 ;;
esac
trap - ERR
if [ "$check_rc" -ne 0 ]; then
  echo "go-live: release check exit $check_rc (3 failed, 2 could not run): do not record deployed as pass" >&2
  exit "$check_rc"
fi
if [ "$RESTART_FAILED" = 1 ]; then
  echo "go-live: the restart of ccd failed earlier although the check looked healthy: do not record deployed as pass" >&2
  cat "$STEPS" >&2
  exit 1
fi

cat <<EOF

Live is on $BRANCH ($(git rev-parse --short HEAD)).
Next: Settings → Desktop app → download CommandCenter.exe${LAUNCHER_VERSION:+ ($LAUNCHER_VERSION)}, put it in place, double-click it once.
Sign in: start CommandCenter.exe on Windows, or run
  $REPO/scripts/cc-session --url
and open the link.

$(rollback_text)

Old Command Center UI tickets (dry run first, then --apply):
  $REPO/scripts/reconcile-cc-ui.py
EOF
