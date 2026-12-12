# ADR 0010: Temporary recovery delegation (CommandCenter and GYST)

Date: 2026-12-03 · Status: accepted by Jay in principle (2026-12-03, with amendments 1 to 9). Effective only when Jay
merges this PR and the matching GYST PR (`docs/adr/0003-recovery-delegation.md` in gyst-lifeops). Source: Jay's
"Company Recovery Sprint and Future Operating Model" direction and his amendments of 2026-12-03.

## Context

The ticket-by-ticket flow made Command Center and GYST slow, expensive and dependent on Jay for every plan, merge and
deploy. Jay wants a short recovery sprint in which two recovery teams finish the important work of both apps, under
written limits, before a permanent Build/Care operating model replaces this ADR.

## Duration

- **Starts:** when Jay merges the later of the two policy PRs. The recovery CTO records the start time and the hard
  expiry time in Command Center within one hour of that merge.
- **Ends at the earliest of:** 14 days after the start; Jay accepting the recovery completion report; Jay revoking it
  in any channel. Only Jay can extend it, in his own words.
- When it ends, every rule this ADR suspended applies again unchanged.

## Scope

CommandCenter and GYST only, worked by the recovery teams: `recovery-cto`, `cc-recovery-claude`,
`cc-recovery-codex`, `gyst-recovery-claude`, `gyst-recovery-codex`, and the seats they start. All other projects keep
their existing authority unchanged.

## What the recovery teams may do without Jay's individual approval

1. **Plan:** only matters this ADR reserves for Jay ("Still Jay's") need his plan approval during recovery; every
   other plan, including risky tickets outside that list, is approved inside the team. Pick and order existing tickets; write a short developer-written plan (criteria, files, tests) in the
   ticket for ordinary work. Dedicated investigators and plan reviews are the exception, for risky or unclear work.
   Defer low-value tickets with a one-line reason. Cancelling is Jay's: duplicates and obsolete tickets go to him in
   one consolidated list. Never cancel completed work or remove a useful unfinished implementation.
2. **Build and test** in isolated worktrees, by Claude or Codex. GYST work uses synthetic data only.
3. **Merge** a PR, only when all of these hold, rechecked immediately before the merge:
   - required CI is green on the exact head (a known flake is named and rerun, never ignored);
   - an independent reviewer (never the builder, never the builder's session) recorded APPROVE at that exact head;
   - a change to a screen also has a user check pass at that head, by a seat that used the app;
   - the ticket records the authorizing actor: which recovery lead merged it, on which review and which CI run;
   - the command is `gh pr merge N --merge --match-head-commit <reviewed sha>`; never `--admin`, `--auto`, a
     force-push or a merge of a PR that touches a "Still Jay's" item below.
   Merge evidence work (reuse CC-057/#145 and CC-117, no parallel system) is recovery priority P0. Until ccd records
   the authorizing actor itself, the merging lead writes it to the ticket as evidence and in the PR as a comment.
4. **Deploy** eligible merged work, only through the verified release procedures below, after their prerequisites
   are met. This includes routine `ccd` restarts and GYST Docker deployments by those procedures.

## Deployment safety

- **Command Center:** `scripts/go-live.sh` checks health after the deploy and alerts on failure. **It does not roll
  back automatically and prints no rollback commands**; rolling back follows the `tasks-db-vN-rollback.md` runbook for
  the schema in use. ADR 0010 gives no automatic rollback.
- **GYST:** the deploy script takes a `lifeops backup` first and stops unless it reports `integrity_check ok`, then
  builds, starts and checks health. Going back means starting the previous image tag; the database is never
  rolled back automatically.
- **Prerequisites before the first deploy under this ADR,** each recorded with evidence in Command Center:
  1. In an isolated environment (a throwaway copy with its own port, directory, volume and database copy, never the
     live one): the health check catches a failing build, the pre-deploy backup is created and opens, and the
     rollback procedure brings back the previous version.
  2. Production is never broken on purpose to test a rollback.
  3. No procedure overwrites a newer production database with an older backup automatically. Restoring a database is
     always Jay's decision.
  4. Command Center release blockers, resolved 2026-12-03: the earlier "hold for CC-114 and CC-120" was advice, never
     recorded in ccd. CC-102 duplicates CC-114 (both track #133, live since bc26024); CC-114 carries Jay's answers
     (308, 412, 427) and stays. Neither CC-114 nor CC-120 is in the undeployed change (#152 only), so neither blocks a
     deploy. CC-120 (raw error text in Slack replies, including `daemon.py` per answer 424) is a live security defect:
     it is recovery priority P0 and ships in the first deploy after it merges.
- After every deploy, a verifier checks the live version and records the result in the ticket.

## Backups (Jay, 2026-12-03)

- Routine scheduled backup creation is authorized once the mechanism and target are verified (GYST-046: the
  existing `lifeops backup`, nightly, a restore test into an isolated database, an alert on failure).
- Deleting backups, restoring a database and pruning or applying retention stay Jay's decisions. Jay configures the
  encryption key himself; agents never see it.

## Still Jay's

- **The rails:** the D-007 files (`server/ccd/autonomy.py`, `broker.py`, `security.py`, `profiles.py`,
  `merge_policy.py`), `policy/**`, agent permission rules and guards, `.github/**` (CI configuration), `.claude/**`,
  `AGENTS.md`, `CLAUDE.md`, branch protection and repository settings, and this ADR.
- Secrets; spending, budget or plan changes (including any GitHub plan upgrade); feature flags.
- Destructive operations: deleting data, volumes or backups; restoring a database; pruning backups or retention.
- **GYST:**
  - direct access to or changes of Jay's real personal and health records;
  - authentication and authorization boundaries;
  - AI provenance semantics (what an AI label means and where it must appear);
  - live-data migrations, secrets and destructive operations;
  - personal-agent consequential actions.
  GYST-AG-01 to AG-06 are deferred until recovery ends. Handling personal-data fields in ordinary features (food
  logging, dashboards, dates, data-correctness fixes) on synthetic data does **not** by itself need Jay.
- Anything outside CommandCenter and GYST.
- Agents never widen their own or another agent's permissions and never route around a guard: if a guard, the
  sandbox or a classifier refuses a step, the agent stops and reports the exact refused line.

## Suspended while this ADR is in effect (CommandCenter)

- AGENTS.md "Jay merges" and "Who decides … every merge, every live deploy": replaced by items 3 and 4.
- AGENTS.md "Protected paths: Jay approves every change", for `server/ccd/**` (except the D-007 files), `scripts/**`,
  `launcher/**` and `web/app/src/**`: an independent review on the exact head, by a fresh Codex or Claude Opus seat that
  did not build it, stands in for Jay's per-change approval. The rails above stay Jay's.
- ADR 0007 rule 2 "Agents never merge", for merges under item 3. ccd's own `auto_merge` flag stays off.
- ADR 0006 "Jay confirms the deploy", for deploys under item 4 after the prerequisites.

## Communication

No routine stage messages to Jay. He hears about decisions he must make (batched, each with a recommended answer and
its consequence), recommendations, new tool, permission, budget or infrastructure needs, incidents and real blockers,
deployed features ready to use, and one consolidated report at 8 AM America/Winnipeg. Full records stay in Command
Center. Every merge and deploy under this ADR is listed in the next 8 AM report.

## Cost

No fixed work-in-progress limit: concurrency follows file overlap, resources and measured progress. Sonnet for
routine reviews, user checks and verifiers; Opus for complex or security-sensitive work. Investigations stop at a
checkpoint and hand off cleanly. Usage is measured deterministically per project, ticket and role, with API-priced
estimates kept apart from billed spend; no extra AI supervisor.
