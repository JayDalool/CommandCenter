# CC branch send guard (CC-206)

`scripts/cc-branch-send-guard` is a Claude Code PreToolUse hook for the Bash tool that can only refuse. It never
prints an allow decision, so the current recovery guard and the permission rules still decide everything; this is a
second lock beside them. Jay installs it. Agents never install, edit or move it.

## What it lets through

Exactly `git push origin CC-<n>-<slug>`, and only when all of this holds (Jay's answers, Dec 27):

- the board (`GET /api/tasks/CC-<n>/work`, read only, token from `~/.config/command-center/ccd.token`) shows that
  ticket `IN_PROGRESS` with that exact branch and worktree (compared by real path), project `commandcenter`;
- the command runs in that worktree, on that branch (not detached, no tag of the same name), with no git hooks;
- `origin` is `github.com/JayDalool/CommandCenter` and no config redirects a send (url rewrites, push urls, hook or
  ssh overrides, proxies, includes at repo level, `GIT_*` in the environment, a `git` on PATH other than `/usr/bin/git`);
- the sent branch's `.github` folder equals origin main's (Q1: GitHub runs the workflow files of the sent commit).
  The guard reads main with `git ls-remote origin refs/heads/main` after the config checks, never fetches, and
  refuses with "fetch main first" when that commit is not in the local repo.

"No objection" is exit 0 with no output. Every other command naming both git and the send verb is refused (Q2),
and so is any error, timeout (15 s total), or odd board answer (exit 2, one stderr line).

## Install (Jay, from his terminal)

1. Copy `scripts/cc-branch-send-guard` to a folder agents cannot edit (for example next to the recovery guard).
2. Add a PreToolUse Bash hook entry with command `/usr/bin/python3 -I <that copy> || exit 2` and timeout 30,
   in the hook config that applies to CommandCenter checkouts and worktrees only (Q4: never user level, so
   GYST, SamVision and MFE sessions are not touched). The tracked project file for this is the checkout's
   `.claude/settings.json`; it is a protected path, so Jay makes that change.
3. Add deny rules for editing and writing the agent config files in CC checkouts and worktrees at the same scope
   (the CTO's required condition: a branch must not be able to remove the hook).

The `|| exit 2` wrapper matters: Claude Code only blocks on exit 2; any other exit code or a timeout would let the
call run.

## Smoke checks (Jay)

- In a fresh CC worktree session, `git push --force origin CC-1-x` is refused with a `cc-branch-send-guard` line
  (proves the guard is present in a new worktree). `ls` is not affected.
- In a started ticket's worktree on its branch, the plain form is accepted by this guard (the other guard and
  the permission rules still apply).
- In a GYST, SamVision or MFE session the guard is absent.

## Uninstall

Remove the hook entry. Nothing else changes: the guard writes nothing, to the board or anywhere.
