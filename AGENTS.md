# Command Center: rules for agents

Command Center (ccd) is the control plane for Jay's agent fleet on jay-server: a loopback-only daemon in
`server/ccd/` and the browser UI in `web/app/`. These rules apply to every agent, Claude or Codex, working in this
repository. How tickets move between seats is in **[docs/flow/FLOW.md](docs/flow/FLOW.md)**; read it, then your
seat's page in [docs/flow/seats/](docs/flow/seats/).

## Layout

    server/ccd/      the daemon (Python 3.14, standard library first; see server/requirements.txt)
    server/tests/    unittest suite, with a fake herdr that speaks the real protocol
    web/app/         React + TypeScript + Vite UI, served by ccd at /
    policy/          project profiles and Jay's decisions (TOML)
    docs/            API.md, SECURITY.md, ARCHITECTURE.md, decisions, ADRs, runbooks, flow/
    scripts/ launcher/  systemd units, installer, CLIs, the Windows launcher

## Before you push

    cd server && python -m pip install -r requirements-dev.txt && python -m unittest discover -s tests -t .
    cd web/app && npm ci && npm run typecheck && npm test        # when you touched web/app

CI (`.github/workflows/ci.yml`) runs both on every PR; `web-e2e.yml` runs the browser tests when `web/app/**` or
`server/ccd/api.py` changes. Never skip, disable or loosen a test to get green.

## Rules that do not bend

- **Loopback only.** ccd binds 127.0.0.1:7777. Never add a public listener, tunnel or TCP bridge to the herdr socket.
- **herdr owns every Claude pane.** ccd does not start, split or supervise agents beyond the exceptions in README.md.
- **No dangerous endpoints.** No API merges, deploys, touches production, secrets, Docker, destructive git or rule
  files. The only exceptions are Jay's three presses, Merge ready, Go Live and Update from main (README.md). A test asserts the route
  table exactly; a new route needs its test updated and a reason in the PR.
- **One project registry.** Project names, ticket prefixes and roots live in `server/ccd/registry.py` only.
- **tasks.db changes are additive** (new columns with defaults, new tables) with a numbered migration, a rollback
  runbook in `docs/runbooks/`, and a migration drill.
- **No secrets or customer data** in code, tests, fixtures, tickets, logs or docs. SQLite holds operational metadata only.
- **New and changed API routes** are documented in `docs/API.md` in the same PR.
- **Comments say why**, not what: the bug, constraint or decision (with its ticket or D-number) behind a non-obvious line.

## Protected paths: Jay approves every change

> **Recovery delegation in effect (ADR 0010, temporary).** While ADR 0010 is in effect, its merge, deploy and
> protected-path rules replace "Jay merges", "Jay approves every change" (except the rails) and "every merge, every
> live deploy" below, for the recovery teams only. It ends after 14 days, on Jay's acceptance of the recovery report,
> or on his revocation; then the rules below apply unchanged. See `docs/adr/0010-recovery-delegation.md`.


D-007 names the rails: `server/ccd/autonomy.py`, `broker.py`, `security.py`, `profiles.py`, `merge_policy.py`,
`policy/**` and agent permission rules. This project's target policy (`policy/projects/commandcenter.toml`,
`self_protection`, evaluated in shadow, not enforced by ccd yet) widens that to the list below. Treat the whole list as
a rule for agents now:


`server/ccd/**`, `scripts/**`, `launcher/**`, `.github/**`, `policy/**`, `web/app/src/**`, `.claude/**`,
`AGENTS.md`, `CLAUDE.md`. Never weaken the rails, and never change your own or another agent's authority.
CI configuration is never changed without Jay's explicit approval.

Approval tiers (D-010, FLOW.md): a plan that touches the D-007 rails, `.claude/**`, `.github/**`,
`AGENTS.md`, `CLAUDE.md`, adds a migration, a screen or feature or anything customers see is Tier 2 and needs Jay's plan
approval first; a fix, polish, tests or small change is Tier 1 only for a code, test, doc or style file in a folder FLOW.md names
(Command Center: `server/tests`, `web/app/src`, `web/app/tests`, `web/app/e2e`, `docs` except `docs/flow`) and skips that
plan gate, never the code review, user check or Jay's merge; unclear is Tier 2.

## Git and pull requests

- One ticket, one branch, one worktree, one PR. Branch names start with the ticket key (`CC-123-short-name`).
- PR title starts with the ticket key; the body lists each acceptance criterion and how it is met.
- Never force-push a shared branch, rewrite main's history, merge, tag or release. Jay decides every merge; only the lead runs it, after Jay's own "merge it" for that PR and head, with that head's full SHA as `--match-head-commit`; a new head needs a new "merge it" (docs/flow/seats/lead.md); a
  repository's stricter rule wins (GYST's rule 13). A word typed in a pane is not recorded: this is a written rule, not a
  block. ADR 0007's low-risk policy is the only exception, and it is off: CC-080 keeps `auto_merge` off until its retarget slice lands).
- Feature flags stay off unless Jay turns them on: `auto_merge`, `onboarding_groundwork`, `phase2_*`, `chat_start_leads`.

## Who decides

> **Recovery delegation in effect (ADR 0010, temporary).** While ADR 0010 is in effect, its merge, deploy and
> protected-path rules replace "Jay merges", "Jay approves every change" (except the rails) and "every merge, every
> live deploy" below, for the recovery teams only. It ends after 14 days, on Jay's acceptance of the recovery report,
> or on his revocation; then the rules below apply unchanged. See `docs/adr/0010-recovery-delegation.md`.


Jay decides anything the project profile, D-005 or D-007 sends to him, every merge, every live deploy, and every
staffing change. Ask with a multiple-choice question (2 or 3 options, one recommended, one-line why) through
`pipeline_cli ask`; see FLOW.md.
