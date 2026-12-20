"""Tickets: Command Center's own task system. Durable product data.

Lives in its own SQLite file (`tasks.db`), apart from `ccd.db`:

    ccd.db    operational: event log (pruned after 30 days), caches, alerts
    tasks.db  product: tickets, comments, relations, links, the audit trail

Losing ccd.db costs a little history; losing tasks.db loses Jay's work, so it
is never pruned, migrated only forward, and backed up as data.

Rules the schema enforces, not just the code:

  * a ticket key (SV-056) is allocated once from its project's counter and is
    never reused: tickets cannot be deleted (archive instead) and a ticket's
    project, number and key cannot change
  * every mutation writes a `ticket_events` row in the same transaction, so the
    history of a ticket can be rebuilt from its events alone
  * GitHub is an integration, not the model: a PR is a row in `ticket_links`
    (provider, kind, ref), so another forge can be added without touching
    tickets

One writer (the daemon's event loop). Reads are cheap enough to run per request.
"""
import contextlib
import json
import re
import sqlite3
import time

from . import github, registry

STATUSES = ("INBOX", "PROPOSED", "RESEARCHING", "READY_TO_IMPLEMENT", "IN_PROGRESS", "IN_REVIEW",
            "READY_TO_MERGE", "VERIFYING", "DONE")
OFF_PIPELINE = ("BLOCKED", "DENIED", "CANCELLED")
ALL_STATUSES = STATUSES + OFF_PIPELINE
CLOSED = ("DONE", "DENIED", "CANCELLED")
PRIORITIES = ("NO_PRIORITY", "URGENT", "HIGH", "MEDIUM", "LOW")
DEFAULT_TYPES = ("FEATURE", "BUG", "SECURITY", "INFRA", "DESIGN", "RESEARCH", "DOCS", "MAINTENANCE", "LEGAL",
                 "OWNER_ACTION")
ROLES = ("COORDINATOR", "PLANNER", "IMPLEMENTER", "REVIEWER", "VERIFIER")
FLAGS = ("needs_jay", "needs_legal", "needs_ui_review", "needs_deploy")
FLAG_LABEL = {"needs_jay": "needs:jay", "needs_legal": "needs:legal", "needs_ui_review": "needs:ui-review",
              "needs_deploy": "needs:deploy"}
RELATION_KINDS = ("blocks", "related", "duplicates")  # "blocked_by" is the inverse view of "blocks"
LINK_PROVIDERS = ("github", "legacy", "url")
LINK_KINDS = ("pr", "issue", "legacy_id", "commit", "url", "import_source")
# CC-071: owner/repo#N, no leading zero on N, no "." or ".." repo, no spaces or newlines (matched with fullmatch).
PR_REF_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}#[1-9][0-9]{0,6}")

# Fields a PATCH may change, and how each is checked. Everything else is read-only.
TEXT_FIELDS = {"title": 300, "description": 20000, "branch": 200}
# Prefixes live in ccd/registry.py — the one authoritative project registry.
PREFIX_RE = registry.PREFIX_RE
KEY_RE = re.compile(r"^([A-Z][A-Z0-9]{0,8}(?:-[A-Z0-9]{1,8})?)-(\d{1,6})$")
LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9:._/-]{0,39}$")
ACTOR_RE = re.compile(r"^(jay|system:[a-z0-9_-]{1,32}|agent:[a-z0-9_:-]{1,64})$")


class TaskError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _q(values):
    return ",".join(f"'{v}'" for v in values)


# Forward-only migrations. Each runs in one transaction with its version bump,
# so a crash leaves the database at the previous version, never half-applied.
MIGRATIONS = [
    (1, f"""
CREATE TABLE task_projects (
  key         TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  prefix      TEXT NOT NULL UNIQUE,
  next_number INTEGER NOT NULL DEFAULT 1 CHECK (next_number >= 1),
  created_at  REAL NOT NULL
);
CREATE TABLE ticket_types (
  name     TEXT PRIMARY KEY,
  position INTEGER NOT NULL,
  archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE tickets (
  id               INTEGER PRIMARY KEY,
  project          TEXT NOT NULL REFERENCES task_projects(key),
  number           INTEGER NOT NULL CHECK (number >= 1),
  key              TEXT NOT NULL UNIQUE,
  title            TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 300),
  description      TEXT NOT NULL DEFAULT '',
  status           TEXT NOT NULL CHECK (status IN ({_q(ALL_STATUSES)})),
  priority         TEXT NOT NULL DEFAULT 'NO_PRIORITY' CHECK (priority IN ({_q(PRIORITIES)})),
  type             TEXT REFERENCES ticket_types(name),
  creator          TEXT NOT NULL,
  assignee_kind    TEXT CHECK (assignee_kind IN ('jay', 'role', 'agent')),
  assignee_ref     TEXT,
  agent_role       TEXT CHECK (agent_role IS NULL OR agent_role IN ({_q(ROLES)})),
  agent_pane_id    TEXT,
  agent_session_id TEXT,
  parent_id        INTEGER REFERENCES tickets(id),
  branch           TEXT,
  cycle_id         INTEGER,            -- reserved for a future Cycle; unused in V1
  created_at       REAL NOT NULL,
  updated_at       REAL NOT NULL,
  started_at       REAL,
  completed_at     REAL,
  due_at           REAL,
  estimate         REAL,
  needs_jay        INTEGER NOT NULL DEFAULT 0 CHECK (needs_jay IN (0, 1)),
  needs_legal      INTEGER NOT NULL DEFAULT 0 CHECK (needs_legal IN (0, 1)),
  needs_ui_review  INTEGER NOT NULL DEFAULT 0 CHECK (needs_ui_review IN (0, 1)),
  needs_deploy     INTEGER NOT NULL DEFAULT 0 CHECK (needs_deploy IN (0, 1)),
  archived         INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
  UNIQUE (project, number),
  CHECK ((assignee_kind IS NULL) = (assignee_ref IS NULL)),
  CHECK (parent_id IS NULL OR parent_id != id)
);
CREATE INDEX tickets_project_status ON tickets(project, status);
CREATE INDEX tickets_parent ON tickets(parent_id);
CREATE INDEX tickets_updated ON tickets(updated_at);
CREATE TRIGGER tickets_never_deleted BEFORE DELETE ON tickets
  BEGIN SELECT RAISE(ABORT, 'tickets are archived, never deleted'); END;
CREATE TRIGGER tickets_identity_fixed BEFORE UPDATE OF project, number, key ON tickets
  WHEN NEW.project != OLD.project OR NEW.number != OLD.number OR NEW.key != OLD.key
  BEGIN SELECT RAISE(ABORT, 'a ticket key never changes'); END;
CREATE TRIGGER task_projects_counter_forward BEFORE UPDATE OF next_number, prefix ON task_projects
  WHEN NEW.next_number < OLD.next_number OR NEW.prefix != OLD.prefix
  BEGIN SELECT RAISE(ABORT, 'ticket numbers are never recycled'); END;

CREATE TABLE ticket_labels (
  ticket_id INTEGER NOT NULL REFERENCES tickets(id),
  label     TEXT NOT NULL,
  PRIMARY KEY (ticket_id, label)
);
CREATE TABLE ticket_relations (
  id         INTEGER PRIMARY KEY,
  src_id     INTEGER NOT NULL REFERENCES tickets(id),
  dst_id     INTEGER NOT NULL REFERENCES tickets(id),
  kind       TEXT NOT NULL CHECK (kind IN ({_q(RELATION_KINDS)})),
  created_at REAL NOT NULL,
  UNIQUE (src_id, dst_id, kind),
  CHECK (src_id != dst_id)
);
CREATE INDEX ticket_relations_dst ON ticket_relations(dst_id);
CREATE TABLE ticket_comments (
  id         INTEGER PRIMARY KEY,
  ticket_id  INTEGER NOT NULL REFERENCES tickets(id),
  author     TEXT NOT NULL,
  body       TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 20000),
  created_at REAL NOT NULL
);
CREATE INDEX ticket_comments_ticket ON ticket_comments(ticket_id, id);
CREATE TABLE ticket_links (
  id         INTEGER PRIMARY KEY,
  ticket_id  INTEGER NOT NULL REFERENCES tickets(id),
  provider   TEXT NOT NULL,
  kind       TEXT NOT NULL,
  ref        TEXT NOT NULL,
  url        TEXT,
  title      TEXT,
  created_at REAL NOT NULL,
  created_by TEXT NOT NULL,
  UNIQUE (ticket_id, provider, kind, ref)
);
CREATE INDEX ticket_links_ref ON ticket_links(provider, kind, ref);
CREATE TABLE ticket_events (
  id         INTEGER PRIMARY KEY,
  ticket_id  INTEGER NOT NULL REFERENCES tickets(id),
  at         REAL NOT NULL,
  actor      TEXT NOT NULL,
  kind       TEXT NOT NULL,
  field      TEXT,
  from_value TEXT,
  to_value   TEXT,
  trigger    TEXT,
  data       TEXT NOT NULL DEFAULT '{{}}'
);
CREATE INDEX ticket_events_ticket ON ticket_events(ticket_id, id);
CREATE TRIGGER ticket_events_append_only_u BEFORE UPDATE ON ticket_events
  BEGIN SELECT RAISE(ABORT, 'the audit trail is append-only'); END;
CREATE TRIGGER ticket_events_append_only_d BEFORE DELETE ON ticket_events
  BEGIN SELECT RAISE(ABORT, 'the audit trail is append-only'); END;
"""),
    # 2: a project may retire a prefix (GauzeMate GM → GZ). The keys already
    # minted with the old prefix keep working and keep their numbers; nothing
    # new is ever minted with it, and no other project can ever claim it.
    (2, """
CREATE TABLE task_project_aliases (
  prefix     TEXT PRIMARY KEY,
  project    TEXT NOT NULL REFERENCES task_projects(key),
  retired_at REAL NOT NULL
);
CREATE INDEX task_project_aliases_project ON task_project_aliases(project);
CREATE TRIGGER task_project_aliases_never_deleted BEFORE DELETE ON task_project_aliases
  BEGIN SELECT RAISE(ABORT, 'a retired prefix is history; it is never deleted'); END;
CREATE TRIGGER task_project_aliases_never_moved BEFORE UPDATE ON task_project_aliases
  BEGIN SELECT RAISE(ABORT, 'a retired prefix is history; it is never changed'); END;
CREATE TRIGGER task_project_aliases_not_another_projects BEFORE INSERT ON task_project_aliases
  WHEN EXISTS (SELECT 1 FROM task_projects WHERE prefix = NEW.prefix AND key != NEW.project)
  BEGIN SELECT RAISE(ABORT, 'that prefix is another project''s live prefix'); END;

-- Replaces the v1 trigger: the counter is still forward-only, but a prefix may
-- now change -- only after the old one is retired into task_project_aliases in
-- the same transaction, so a prefix can never simply vanish.
DROP TRIGGER task_projects_counter_forward;
CREATE TRIGGER task_projects_counter_forward BEFORE UPDATE OF next_number ON task_projects
  WHEN NEW.next_number < OLD.next_number
  BEGIN SELECT RAISE(ABORT, 'ticket numbers are never recycled'); END;
CREATE TRIGGER task_projects_prefix_retired BEFORE UPDATE OF prefix ON task_projects
  WHEN NEW.prefix != OLD.prefix AND NOT EXISTS (
    SELECT 1 FROM task_project_aliases WHERE prefix = OLD.prefix AND project = OLD.key)
  BEGIN SELECT RAISE(ABORT, 'retire the old prefix into task_project_aliases first'); END;
CREATE TRIGGER task_projects_prefix_not_retired BEFORE UPDATE OF prefix ON task_projects
  WHEN EXISTS (SELECT 1 FROM task_project_aliases WHERE prefix = NEW.prefix AND project != NEW.key)
  BEGIN SELECT RAISE(ABORT, 'that prefix is another project''s retired prefix'); END;
"""),
    # 3: the ticket pipeline (plans/TICKET-PIPELINE-V1.md). Additive only: one row of durable
    # work state per ticket that entered the pipeline, and structured review/owner findings.
    (3, """
CREATE TABLE ticket_work (
  ticket_id      INTEGER PRIMARY KEY REFERENCES tickets(id),
  plan           TEXT NOT NULL DEFAULT '{}',
  plan_state     TEXT NOT NULL DEFAULT 'none' CHECK (plan_state IN ('none', 'proposed', 'accepted')),
  gate           TEXT CHECK (gate IS NULL OR gate IN ('plan', 'merge', 'ui', 'deploy', 'failure')),
  gate_reason    TEXT,
  confirmed      TEXT NOT NULL DEFAULT '[]',
  worktree       TEXT,
  roles          TEXT NOT NULL DEFAULT '{}',
  review_verdict TEXT CHECK (review_verdict IS NULL OR review_verdict IN ('APPROVE', 'REQUEST_CHANGES')),
  review_head    TEXT,
  review_pr      TEXT,
  review_cycles  INTEGER NOT NULL DEFAULT 0 CHECK (review_cycles >= 0),
  verification   TEXT,
  handoff        TEXT,
  blocked        TEXT,
  merge          TEXT,
  updated_at     REAL NOT NULL
);
CREATE TABLE ticket_findings (
  id        INTEGER PRIMARY KEY,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id),
  at        REAL NOT NULL,
  source    TEXT NOT NULL CHECK (source IN ('review', 'owner', 'verifier')),
  scope     TEXT NOT NULL CHECK (scope IN ('in', 'out')),
  category  TEXT NOT NULL CHECK (length(category) BETWEEN 1 AND 40),
  summary   TEXT NOT NULL CHECK (length(summary) BETWEEN 1 AND 2000),
  head      TEXT
);
CREATE INDEX ticket_findings_ticket ON ticket_findings(ticket_id, id);
CREATE TRIGGER ticket_findings_append_only_u BEFORE UPDATE ON ticket_findings
  BEGIN SELECT RAISE(ABORT, 'findings are append-only'); END;
CREATE TRIGGER ticket_findings_append_only_d BEFORE DELETE ON ticket_findings
  BEGIN SELECT RAISE(ABORT, 'findings are append-only'); END;
"""),
    # 4: the control room (plans/COMMAND-CENTER-CONTROL-ROOM.md). Additive only: structured questions
    # for Jay, an evidence trail per ticket, and on the work row the worktree's one writer, the last
    # Codex/Claude checkpoint, the live-deploy request and what was released when the ticket closed.
    (4, """
CREATE TABLE ticket_questions (
  id          INTEGER PRIMARY KEY,
  ticket_id   INTEGER NOT NULL REFERENCES tickets(id),
  batch       INTEGER NOT NULL,
  position    INTEGER NOT NULL,
  text        TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 1000),
  kind        TEXT NOT NULL DEFAULT 'text' CHECK (kind IN ('text', 'choice', 'yesno')),
  options     TEXT NOT NULL DEFAULT '[]',
  asked_at    REAL NOT NULL,
  asked_by    TEXT NOT NULL,
  answer      TEXT CHECK (answer IS NULL OR length(answer) <= 4000),
  answered_at REAL,
  answered_by TEXT
);
CREATE INDEX ticket_questions_ticket ON ticket_questions(ticket_id, batch, position);
CREATE TRIGGER ticket_questions_never_deleted BEFORE DELETE ON ticket_questions
  BEGIN SELECT RAISE(ABORT, 'questions are history; they are never deleted'); END;
CREATE TRIGGER ticket_questions_answer_once BEFORE UPDATE ON ticket_questions
  WHEN OLD.answered_at IS NOT NULL OR NEW.text != OLD.text OR NEW.batch != OLD.batch
  BEGIN SELECT RAISE(ABORT, 'a question is answered once and never rewritten'); END;
CREATE TABLE ticket_evidence (
  id        INTEGER PRIMARY KEY,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id),
  at        REAL NOT NULL,
  actor     TEXT NOT NULL,
  stage     TEXT,
  kind      TEXT NOT NULL CHECK (kind IN ('screenshot', 'image', 'link', 'file', 'test', 'pr', 'ci', 'deploy', 'note')),
  ref       TEXT NOT NULL CHECK (length(ref) BETWEEN 1 AND 500),
  note      TEXT CHECK (note IS NULL OR length(note) <= 2000)
);
CREATE INDEX ticket_evidence_ticket ON ticket_evidence(ticket_id, id);
CREATE TRIGGER ticket_evidence_append_only_u BEFORE UPDATE ON ticket_evidence
  BEGIN SELECT RAISE(ABORT, 'evidence is append-only'); END;
CREATE TRIGGER ticket_evidence_append_only_d BEFORE DELETE ON ticket_evidence
  BEGIN SELECT RAISE(ABORT, 'evidence is append-only'); END;
ALTER TABLE ticket_work ADD COLUMN writer TEXT;
ALTER TABLE ticket_work ADD COLUMN checkpoint TEXT;
ALTER TABLE ticket_work ADD COLUMN deploy TEXT;
ALTER TABLE ticket_work ADD COLUMN released TEXT;
"""),
    # 5: the task check. A question can carry a purpose: 'stale' is Claude proposing that a task is no longer
    # needed; Jay's "Cancel it" answer cancels the ticket. Additive only.
    (5, """
ALTER TABLE ticket_questions ADD COLUMN purpose TEXT CHECK (purpose IS NULL OR purpose IN ('stale'));
"""),
    # 6: the Autonomy Engine's shadow record (v2 Phase 1, D-008; ccd/autonomy.py). One row per decision ccd made:
    # what it did, what the agreed target policy would have done, and whether they agree. Additive and
    # append-only; nothing reads it to act.
    (6, """
CREATE TABLE autonomy_shadow (
  id             INTEGER PRIMARY KEY,
  at             REAL NOT NULL,
  ticket_id      INTEGER REFERENCES tickets(id),
  project        TEXT NOT NULL,
  action         TEXT NOT NULL CHECK (action IN ('plan', 'merge', 'deploy')),
  observed       TEXT NOT NULL CHECK (observed IN ('auto', 'jay', 'refuse')),
  engine         TEXT NOT NULL CHECK (engine IN ('auto', 'jay', 'refuse')),
  agree          INTEGER NOT NULL CHECK (agree = (observed = engine)),
  rule           TEXT NOT NULL,
  reasons        TEXT NOT NULL DEFAULT '[]',
  missing        TEXT NOT NULL DEFAULT '[]',
  facts          TEXT NOT NULL DEFAULT '{}',
  policy         TEXT NOT NULL,
  engine_version INTEGER NOT NULL
);
CREATE INDEX autonomy_shadow_at ON autonomy_shadow(at);
CREATE INDEX autonomy_shadow_disagree ON autonomy_shadow(agree, id);
CREATE TRIGGER autonomy_shadow_append_only_u BEFORE UPDATE ON autonomy_shadow
  BEGIN SELECT RAISE(ABORT, 'the shadow record is append-only'); END;
CREATE TRIGGER autonomy_shadow_append_only_d BEFORE DELETE ON autonomy_shadow
  BEGIN SELECT RAISE(ABORT, 'the shadow record is append-only'); END;
"""),
    # 7: Decision and Approval records (v2 Phase 1, PR 4; ccd/ledger.py). Additive. Decisions are append-only (a change
    # supersedes). An Approval is bound to its subject hash, moves only forward (pending → approved → consumed, or
    # → void / rejected), is approved only by Jay, and is never deleted. Mirror only: gates still decide.
    (7, """
CREATE TABLE decisions (
  id           INTEGER PRIMARY KEY,
  ref          TEXT,
  project      TEXT NOT NULL,
  ticket_id    INTEGER REFERENCES tickets(id),
  question     TEXT NOT NULL CHECK (length(question) BETWEEN 1 AND 1000),
  options      TEXT NOT NULL DEFAULT '[]',
  decision     TEXT NOT NULL CHECK (length(decision) BETWEEN 1 AND 4000),
  rationale    TEXT NOT NULL DEFAULT '',
  decided_by   TEXT NOT NULL,
  via          TEXT,
  rules        TEXT NOT NULL DEFAULT '[]',
  reconsider   TEXT,
  evidence     TEXT NOT NULL DEFAULT '[]',
  decided_at   REAL,
  recorded_at  REAL NOT NULL,
  supersedes   INTEGER REFERENCES decisions(id),
  source       TEXT NOT NULL CHECK (source IN ('policy', 'question')),
  source_ref   TEXT NOT NULL,
  content_sha  TEXT NOT NULL,
  profile_hash TEXT,
  UNIQUE (source, source_ref, content_sha, supersedes)
);
CREATE INDEX decisions_ticket ON decisions(ticket_id, id);
CREATE TRIGGER decisions_append_only_u BEFORE UPDATE ON decisions
  BEGIN SELECT RAISE(ABORT, 'decisions are append-only; record a new one that supersedes it'); END;
CREATE TRIGGER decisions_append_only_d BEFORE DELETE ON decisions
  BEGIN SELECT RAISE(ABORT, 'decisions are append-only; record a new one that supersedes it'); END;

CREATE TABLE approvals (
  id            INTEGER PRIMARY KEY,
  project       TEXT NOT NULL,
  ticket_id     INTEGER REFERENCES tickets(id),
  subject_type  TEXT NOT NULL CHECK (subject_type IN ('plan', 'merge', 'ui', 'deploy', 'failure')),
  subject_hash  TEXT NOT NULL,
  action        TEXT NOT NULL,
  required      TEXT NOT NULL DEFAULT 'jay',
  state         TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'rejected', 'consumed', 'void')),
  reason        TEXT,
  requested_at  REAL NOT NULL,
  requested_by  TEXT NOT NULL,
  expires_at    REAL,
  decided_at    REAL,
  decided_by    TEXT CHECK (decided_by IS NULL OR decided_by = 'jay'),
  via           TEXT,
  consumed_at   REAL,
  voided_at     REAL,
  void_reason   TEXT,
  profile_hash  TEXT,
  CHECK (state NOT IN ('approved', 'consumed') OR decided_by IS 'jay')
);
CREATE UNIQUE INDEX approvals_one_open ON approvals(ticket_id, subject_type) WHERE state IN ('pending', 'approved');
CREATE INDEX approvals_state ON approvals(state, id);
CREATE TRIGGER approvals_never_deleted BEFORE DELETE ON approvals
  BEGIN SELECT RAISE(ABORT, 'approvals are history; they are never deleted'); END;
CREATE TRIGGER approvals_subject_fixed BEFORE UPDATE ON approvals
  WHEN NEW.subject_hash IS NOT OLD.subject_hash OR NEW.subject_type IS NOT OLD.subject_type
    OR NEW.ticket_id IS NOT OLD.ticket_id OR NEW.project IS NOT OLD.project OR NEW.requested_at IS NOT OLD.requested_at
    OR NEW.requested_by IS NOT OLD.requested_by OR NEW.expires_at IS NOT OLD.expires_at
  BEGIN SELECT RAISE(ABORT, 'an approval is bound to its subject; it never changes'); END;
CREATE TRIGGER approvals_forward_only BEFORE UPDATE OF state ON approvals
  WHEN NOT ((OLD.state = 'pending' AND NEW.state IN ('approved', 'rejected', 'void'))
         OR (OLD.state = 'approved' AND NEW.state IN ('consumed', 'void')))
  BEGIN SELECT RAISE(ABORT, 'an approval only moves forward: pending, approved, consumed (or void / rejected)'); END;
CREATE TRIGGER approvals_decision_fixed BEFORE UPDATE ON approvals
  WHEN OLD.decided_at IS NOT NULL AND (NEW.decided_at IS NOT OLD.decided_at OR NEW.decided_by IS NOT OLD.decided_by
    OR NEW.via IS NOT OLD.via)
  BEGIN SELECT RAISE(ABORT, 'who approved and when is recorded once'); END;
"""),
    # 8: worker nodes (v2 Phase 1, PR 5; ccd/workers.py). Additive. A node is pending until Jay approves it, can be
    # revoked (final) and keeps only its token's SHA-256. ccd writes each status change and its append-only
    # worker_events row in one transaction (workers.Workers._tx).
    (8, """
CREATE TABLE worker_nodes (
  id             TEXT PRIMARY KEY CHECK (id GLOB '[a-z]*' AND id NOT GLOB '*[^a-z0-9-]*' AND length(id) BETWEEN 2 AND 32),
  kind           TEXT NOT NULL CHECK (kind IN ('server', 'laptop', 'gpu', 'cloud')),
  owner          TEXT NOT NULL DEFAULT 'jay',
  status         TEXT NOT NULL CHECK (status IN ('pending', 'active', 'revoked')),
  capabilities   TEXT NOT NULL DEFAULT '{}',
  version        TEXT,
  enrolled_at    REAL NOT NULL,
  enrolled_by    TEXT NOT NULL,
  approved_at    REAL,
  approved_by    TEXT CHECK (approved_by IS NULL OR approved_by = 'jay'),
  token_sha      TEXT,
  last_heartbeat REAL,
  revoked_at     REAL,
  CHECK (status != 'active' OR (approved_by IS 'jay' AND approved_at IS NOT NULL)),
  CHECK (status != 'revoked' OR revoked_at IS NOT NULL),
  CHECK (revoked_at IS NULL OR status = 'revoked'),
  CHECK (approved_at IS NULL OR approved_at >= enrolled_at),
  CHECK (status != 'active' OR id = 'server' OR enrolled_by NOT GLOB 'agent:*'),
  CHECK (json_valid(capabilities)),
  CHECK (owner = 'jay'),
  CHECK (id != 'server' OR (kind = 'server' AND token_sha IS NULL)),
  CHECK (kind != 'server' OR id = 'server')
);
CREATE TRIGGER worker_nodes_never_deleted BEFORE DELETE ON worker_nodes
  BEGIN SELECT RAISE(ABORT, 'a worker node is history; revoke it instead'); END;
CREATE TRIGGER worker_nodes_revoked_is_final BEFORE UPDATE OF status ON worker_nodes
  WHEN OLD.status = 'revoked' OR (OLD.status = 'active' AND NEW.status = 'pending')
  BEGIN SELECT RAISE(ABORT, 'a node moves pending, active, revoked; revoked is final'); END;
CREATE TRIGGER worker_nodes_server_not_revoked BEFORE UPDATE OF status ON worker_nodes
  WHEN OLD.id = 'server' AND NEW.status != 'active'
  BEGIN SELECT RAISE(ABORT, 'the server node is ccd''s own host; it cannot be revoked'); END;
CREATE TRIGGER worker_nodes_identity_fixed BEFORE UPDATE ON worker_nodes
  WHEN NEW.id IS NOT OLD.id OR NEW.kind IS NOT OLD.kind OR NEW.token_sha IS NOT OLD.token_sha
    OR NEW.enrolled_at IS NOT OLD.enrolled_at OR NEW.enrolled_by IS NOT OLD.enrolled_by OR NEW.owner IS NOT OLD.owner
    OR (OLD.approved_at IS NOT NULL AND NEW.approved_at IS NOT OLD.approved_at)
    OR (OLD.approved_by IS NOT NULL AND NEW.approved_by IS NOT OLD.approved_by)
    OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NOT OLD.revoked_at)
  BEGIN SELECT RAISE(ABORT, 'a node''s identity, token, approval and revocation are written once'); END;
CREATE TABLE worker_events (
  id      INTEGER PRIMARY KEY,
  node_id TEXT NOT NULL REFERENCES worker_nodes(id),
  at      REAL NOT NULL,
  kind    TEXT NOT NULL CHECK (kind IN ('registered', 'enrolled', 'approved', 'revoked')),
  actor   TEXT NOT NULL CHECK (kind NOT IN ('approved', 'revoked') OR actor = 'jay'),
  data    TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(data))
);
CREATE TRIGGER worker_events_append_only_u BEFORE UPDATE ON worker_events
  BEGIN SELECT RAISE(ABORT, 'worker events are append-only'); END;
CREATE TRIGGER worker_events_append_only_d BEFORE DELETE ON worker_events
  BEGIN SELECT RAISE(ABORT, 'worker events are append-only'); END;
"""),
    # 9: verified actor identity, the global audit trail and usage metering (v2 Phase 1, PR 7; ccd/identity.py,
    # ccd/audit.py, ccd/meter.py). Additive. Recorded, not enforced: nothing here refuses a request yet.
    (9, """
CREATE TABLE actor_tokens (
  id         INTEGER PRIMARY KEY,
  actor      TEXT NOT NULL CHECK (actor GLOB 'agent:?*' AND actor NOT GLOB '*[^a-z0-9_:-]*' AND length(actor) <= 70),
  token_sha  TEXT NOT NULL UNIQUE CHECK (length(token_sha) = 64),
  issued_at  REAL NOT NULL,
  issued_by  TEXT NOT NULL CHECK (issued_by IS 'jay'),
  expires_at REAL NOT NULL,
  revoked_at REAL,
  note       TEXT NOT NULL DEFAULT ''
);
CREATE TRIGGER actor_tokens_never_deleted BEFORE DELETE ON actor_tokens
  BEGIN SELECT RAISE(ABORT, 'an actor token is history; revoke it instead'); END;
CREATE TRIGGER actor_tokens_fixed BEFORE UPDATE ON actor_tokens
  WHEN NEW.id IS NOT OLD.id OR NEW.actor IS NOT OLD.actor OR NEW.token_sha IS NOT OLD.token_sha
    OR NEW.issued_at IS NOT OLD.issued_at OR NEW.issued_by IS NOT OLD.issued_by OR NEW.expires_at IS NOT OLD.expires_at
    OR NEW.note IS NOT OLD.note OR OLD.revoked_at IS NOT NULL
  BEGIN SELECT RAISE(ABORT, 'an actor token can only be revoked, once'); END;
CREATE TABLE audit_events (
  id           INTEGER PRIMARY KEY,
  at           REAL NOT NULL,
  actor        TEXT NOT NULL,
  verified     INTEGER NOT NULL CHECK (verified IN (0, 1)),
  via          TEXT NOT NULL CHECK (via IN ('developer', 'token', 'none', 'system')),
  token_actor  TEXT,
  method       TEXT NOT NULL,
  path         TEXT NOT NULL,
  status       INTEGER NOT NULL,
  project      TEXT,
  ref          TEXT,
  body_sha     TEXT,
  body_keys    TEXT NOT NULL DEFAULT '[]',
  summary      TEXT NOT NULL DEFAULT '',
  profile_hash TEXT,
  prev_sha     TEXT NOT NULL,
  sha          TEXT NOT NULL UNIQUE,
  CHECK (verified = 0 OR via != 'none')
);
CREATE INDEX audit_events_actor ON audit_events(actor, id);
CREATE TRIGGER audit_events_append_only_u BEFORE UPDATE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'the audit trail is append-only'); END;
CREATE TRIGGER audit_events_append_only_d BEFORE DELETE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'the audit trail is append-only'); END;
CREATE TABLE usage_records (
  id           INTEGER PRIMARY KEY,
  at           REAL NOT NULL,
  source       TEXT NOT NULL CHECK (source IN ('claude', 'codex', 'reported')),
  ref          TEXT NOT NULL,
  session      TEXT,
  project      TEXT,
  ticket_key   TEXT,
  actor        TEXT,
  model        TEXT,
  input        INTEGER NOT NULL DEFAULT 0 CHECK (input >= 0),
  output       INTEGER NOT NULL DEFAULT 0 CHECK (output >= 0),
  cache_read   INTEGER NOT NULL DEFAULT 0 CHECK (cache_read >= 0),
  cache_write  INTEGER NOT NULL DEFAULT 0 CHECK (cache_write >= 0),
  cost_usd     REAL,
  UNIQUE (source, ref)
);
CREATE INDEX usage_records_at ON usage_records(at);
CREATE TRIGGER usage_records_append_only_u BEFORE UPDATE ON usage_records
  BEGIN SELECT RAISE(ABORT, 'usage records are append-only'); END;
CREATE TRIGGER usage_records_append_only_d BEFORE DELETE ON usage_records
  BEGIN SELECT RAISE(ABORT, 'usage records are append-only'); END;
CREATE TABLE usage_cursor (
  path    TEXT PRIMARY KEY,
  inode   INTEGER NOT NULL,
  offset  INTEGER NOT NULL,
  context TEXT NOT NULL DEFAULT '{}'
);
"""),
    # 10: onboarding groundwork (D-024 proposed; Jay 2026-10-23: records, drafts, validation, audit and read-only APIs
    # behind the disabled `onboarding_groundwork` flag; ccd/onboarding.py). Additive. RECORDS ONLY: an agent here is
    # `registered` or `retired`; there is no active state, no grant column and no credential, so nothing in these
    # tables can let an agent act. Every write is Jay's (CHECK), and each lands with its append-only event row.
    (10, """
CREATE TABLE agent_registrations (
  id           TEXT PRIMARY KEY CHECK (id GLOB 'agent:[a-z]?*' AND substr(id, 7) NOT GLOB '*[^a-z0-9-]*'
                                       AND length(id) BETWEEN 8 AND 38),
  display_name TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 32),
  status       TEXT NOT NULL CHECK (status IN ('registered', 'retired')),
  created_at   REAL NOT NULL,
  created_by   TEXT NOT NULL CHECK (created_by IS 'jay'),
  from_draft   TEXT,
  retired_at   REAL,
  retired_by   TEXT CHECK (retired_by IS NULL OR retired_by = 'jay'),
  CHECK (status != 'retired' OR (retired_at IS NOT NULL AND retired_by IS 'jay')),
  CHECK (retired_at IS NULL OR status = 'retired')
);
CREATE TRIGGER agent_registrations_never_deleted BEFORE DELETE ON agent_registrations
  BEGIN SELECT RAISE(ABORT, 'an agent registration is history; retire it instead'); END;
CREATE TRIGGER agent_registrations_fixed BEFORE UPDATE ON agent_registrations
  WHEN NEW.id IS NOT OLD.id OR NEW.display_name IS NOT OLD.display_name OR NEW.created_at IS NOT OLD.created_at
    OR NEW.created_by IS NOT OLD.created_by OR NEW.from_draft IS NOT OLD.from_draft OR OLD.status = 'retired'
  BEGIN SELECT RAISE(ABORT, 'an agent registration can only be retired, once; its ID is never reused'); END;
CREATE TABLE agent_config_versions (
  agent_id   TEXT NOT NULL REFERENCES agent_registrations(id),
  version    INTEGER NOT NULL CHECK (version >= 1),
  config     TEXT NOT NULL CHECK (json_valid(config)),
  config_sha TEXT NOT NULL CHECK (length(config_sha) = 64),
  created_at REAL NOT NULL,
  created_by TEXT NOT NULL CHECK (created_by IS 'jay'),
  note       TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (agent_id, version)
);
CREATE TRIGGER agent_config_versions_append_only_u BEFORE UPDATE ON agent_config_versions
  BEGIN SELECT RAISE(ABORT, 'agent configuration versions are append-only'); END;
CREATE TRIGGER agent_config_versions_append_only_d BEFORE DELETE ON agent_config_versions
  BEGIN SELECT RAISE(ABORT, 'agent configuration versions are append-only'); END;
CREATE TABLE onboarding_drafts (
  id         TEXT PRIMARY KEY CHECK (id GLOB 'd-*' AND length(id) <= 40),
  kind       TEXT NOT NULL CHECK (kind IN ('agent', 'project')),
  state      TEXT NOT NULL CHECK (state IN ('open', 'registered', 'discarded')),
  body       TEXT NOT NULL CHECK (json_valid(body) AND length(body) <= 65536),
  body_sha   TEXT NOT NULL CHECK (length(body_sha) = 64),
  revision   INTEGER NOT NULL CHECK (revision >= 1),
  created_at REAL NOT NULL,
  created_by TEXT NOT NULL CHECK (created_by IS 'jay'),
  updated_at REAL NOT NULL,
  closed_at  REAL,
  result     TEXT,
  CHECK ((state = 'open') = (closed_at IS NULL)),
  CHECK ((state = 'registered') = (result IS NOT NULL)),
  CHECK (state != 'registered' OR kind = 'agent')
);
CREATE TRIGGER onboarding_drafts_never_deleted BEFORE DELETE ON onboarding_drafts
  BEGIN SELECT RAISE(ABORT, 'a draft is history; discard it instead'); END;
CREATE TRIGGER onboarding_drafts_fixed BEFORE UPDATE ON onboarding_drafts
  WHEN NEW.id IS NOT OLD.id OR NEW.kind IS NOT OLD.kind OR NEW.created_at IS NOT OLD.created_at
    OR NEW.created_by IS NOT OLD.created_by OR OLD.state != 'open' OR NEW.revision < OLD.revision
  BEGIN SELECT RAISE(ABORT, 'a closed draft is final; an open one keeps its identity'); END;
CREATE TABLE onboarding_events (
  id      INTEGER PRIMARY KEY,
  subject TEXT NOT NULL CHECK (subject GLOB 'agent:?*' OR subject GLOB 'draft:d-?*'),
  at      REAL NOT NULL,
  kind    TEXT NOT NULL CHECK (kind IN ('draft_created', 'draft_updated', 'draft_discarded', 'registered',
                                       'retired')),
  actor   TEXT NOT NULL CHECK (actor IS 'jay'),
  data    TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(data))
);
CREATE INDEX onboarding_events_subject ON onboarding_events(subject, id);
CREATE TRIGGER onboarding_events_append_only_u BEFORE UPDATE ON onboarding_events
  BEGIN SELECT RAISE(ABORT, 'onboarding events are append-only'); END;
CREATE TRIGGER onboarding_events_append_only_d BEFORE DELETE ON onboarding_events
  BEGIN SELECT RAISE(ABORT, 'onboarding events are append-only'); END;
"""),
    # 11: Phase 2 shadow step 1 (Jay, 2026-10-25): typed identity tokens and the per-write identity record
    # (ccd/identity.py resolve(), ccd/audit.py). Additive. Recorded, never enforced: identity_observations.enforced
    # can only be 0, so no row can claim a request was refused.
    (11, """
CREATE TABLE identity_tokens (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL CHECK (kind IN ('agent', 'service')),
  subject    TEXT NOT NULL CHECK (length(subject) <= 70 AND subject NOT GLOB '*[^a-z0-9_:-]*'
                                  AND ((kind = 'agent' AND subject GLOB 'agent:?*')
                                       OR (kind = 'service' AND subject GLOB 'svc:?*'))),
  project    TEXT CHECK (project IS NULL OR (length(project) BETWEEN 1 AND 40 AND project NOT GLOB '*[^a-z0-9-]*')),
  token_sha  TEXT NOT NULL UNIQUE CHECK (length(token_sha) = 64),
  issued_at  REAL NOT NULL,
  issued_by  TEXT NOT NULL CHECK (issued_by IS 'jay'),
  expires_at REAL NOT NULL,
  revoked_at REAL,
  note       TEXT NOT NULL DEFAULT ''
);
CREATE TRIGGER identity_tokens_never_deleted BEFORE DELETE ON identity_tokens
  BEGIN SELECT RAISE(ABORT, 'an identity token is history; revoke it instead'); END;
CREATE TRIGGER identity_tokens_fixed BEFORE UPDATE ON identity_tokens
  WHEN NEW.id IS NOT OLD.id OR NEW.kind IS NOT OLD.kind OR NEW.subject IS NOT OLD.subject
    OR NEW.project IS NOT OLD.project OR NEW.token_sha IS NOT OLD.token_sha OR NEW.issued_at IS NOT OLD.issued_at
    OR NEW.issued_by IS NOT OLD.issued_by OR NEW.expires_at IS NOT OLD.expires_at OR NEW.note IS NOT OLD.note
    OR OLD.revoked_at IS NOT NULL
  BEGIN SELECT RAISE(ABORT, 'an identity token can only be revoked, once'); END;
CREATE TRIGGER identity_tokens_no_replace BEFORE INSERT ON identity_tokens
  WHEN EXISTS (SELECT 1 FROM identity_tokens WHERE id = NEW.id OR token_sha = NEW.token_sha)
  BEGIN SELECT RAISE(ABORT, 'an identity token is history; it is never replaced'); END;
CREATE TABLE identity_observations (
  audit_id       INTEGER PRIMARY KEY,
  audit_sha      TEXT NOT NULL CHECK (length(audit_sha) = 64),
  asserted_actor TEXT,
  resolved_actor TEXT NOT NULL,
  via            TEXT NOT NULL CHECK (via IN ('developer', 'token', 'none')),
  token_kind     TEXT CHECK (token_kind IS NULL OR token_kind IN ('agent', 'service')),
  token_fp       TEXT,
  token_project  TEXT,
  would_refuse   INTEGER NOT NULL CHECK (would_refuse IN (0, 1)),
  reasons        TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(reasons)),
  enforced       INTEGER NOT NULL DEFAULT 0 CHECK (enforced = 0),
  prev_sha       TEXT NOT NULL,
  sha            TEXT NOT NULL UNIQUE
);
CREATE INDEX identity_observations_refuse ON identity_observations(would_refuse, audit_id);
CREATE TRIGGER identity_observations_append_only_u BEFORE UPDATE ON identity_observations
  BEGIN SELECT RAISE(ABORT, 'identity observations are append-only'); END;
CREATE TRIGGER identity_observations_append_only_d BEFORE DELETE ON identity_observations
  BEGIN SELECT RAISE(ABORT, 'identity observations are append-only'); END;
CREATE TRIGGER identity_observations_no_replace BEFORE INSERT ON identity_observations
  WHEN EXISTS (SELECT 1 FROM identity_observations WHERE audit_id = NEW.audit_id OR sha = NEW.sha)
  BEGIN SELECT RAISE(ABORT, 'identity observations are append-only'); END;
"""),
    # 12: Phase 2 shadow step 2 (Jay 2026-10-25): worker node keys and signed requests, RECORDED ONLY
    # (ccd/nodekeys.py). A node may send an Ed25519 public key when it enrols; the key waits for its own approval.
    # Each accepted enrol and each heartbeat is checked (signature, timestamp, nonce, node state) and an observation is kept with
    # the reasons Phase 2 would refuse it. Nothing is refused: `enforced` is always 0. Written only when config
    # phase2_node_shadow is true. Additive.
    (12, """
CREATE TABLE node_keys (
  id          INTEGER PRIMARY KEY,
  node_id     TEXT NOT NULL REFERENCES worker_nodes(id),
  public_key  TEXT NOT NULL CHECK (length(public_key) = 43 AND public_key NOT GLOB '*[^A-Za-z0-9_-]*'),
  key_fp      TEXT NOT NULL UNIQUE CHECK (length(key_fp) = 19),
  added_at    REAL NOT NULL,
  added_by    TEXT NOT NULL CHECK (added_by NOT GLOB 'agent:*'),
  approved_at REAL,
  approved_by TEXT CHECK (approved_by IS NULL OR approved_by = 'jay'),
  revoked_at  REAL,
  CHECK ((approved_at IS NULL) = (approved_by IS NULL))
);
CREATE UNIQUE INDEX node_keys_one_live ON node_keys(node_id) WHERE revoked_at IS NULL;
CREATE TRIGGER node_keys_never_deleted BEFORE DELETE ON node_keys
  BEGIN SELECT RAISE(ABORT, 'a node key is history; revoke it instead'); END;
CREATE TRIGGER node_keys_fixed BEFORE UPDATE ON node_keys
  WHEN NEW.id IS NOT OLD.id OR NEW.node_id IS NOT OLD.node_id OR NEW.public_key IS NOT OLD.public_key
    OR NEW.key_fp IS NOT OLD.key_fp OR NEW.added_at IS NOT OLD.added_at OR NEW.added_by IS NOT OLD.added_by
    OR (OLD.approved_at IS NOT NULL AND (NEW.approved_at IS NOT OLD.approved_at OR NEW.approved_by IS NOT OLD.approved_by))
    OR OLD.revoked_at IS NOT NULL
  BEGIN SELECT RAISE(ABORT, 'a node key is approved once and revoked once; nothing else changes'); END;
CREATE TRIGGER node_keys_no_replace BEFORE INSERT ON node_keys
  WHEN EXISTS (SELECT 1 FROM node_keys WHERE id = NEW.id OR key_fp = NEW.key_fp)
  BEGIN SELECT RAISE(ABORT, 'a node key is history; it is never replaced'); END;
CREATE TABLE node_observations (
  id           INTEGER PRIMARY KEY,
  at           REAL NOT NULL,
  node_id      TEXT NOT NULL CHECK (length(node_id) <= 40),
  kind         TEXT NOT NULL CHECK (kind IN ('enrol', 'heartbeat')),
  outcome      INTEGER NOT NULL,
  key_fp       TEXT,
  signed       INTEGER NOT NULL CHECK (signed IN (0, 1)),
  verified     INTEGER NOT NULL CHECK (verified IN (0, 1)),
  skew         REAL,
  would_refuse INTEGER NOT NULL CHECK (would_refuse IN (0, 1)),
  reasons      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(reasons)),
  enforced     INTEGER NOT NULL DEFAULT 0 CHECK (enforced = 0),
  prev_sha     TEXT NOT NULL,
  sha          TEXT NOT NULL UNIQUE
);
CREATE INDEX node_observations_node ON node_observations(node_id, id);
CREATE TRIGGER node_observations_append_only_u BEFORE UPDATE ON node_observations
  BEGIN SELECT RAISE(ABORT, 'node observations are append-only'); END;
CREATE TRIGGER node_observations_append_only_d BEFORE DELETE ON node_observations
  BEGIN SELECT RAISE(ABORT, 'node observations are append-only'); END;
CREATE TRIGGER node_observations_no_replace BEFORE INSERT ON node_observations
  WHEN EXISTS (SELECT 1 FROM node_observations WHERE id = NEW.id OR sha = NEW.sha)
  BEGIN SELECT RAISE(ABORT, 'node observations are append-only'); END;
CREATE TABLE node_nonces (
  node_id TEXT NOT NULL,
  nonce   TEXT NOT NULL,
  seen_at REAL NOT NULL,
  PRIMARY KEY (node_id, nonce)
);
CREATE INDEX node_nonces_seen ON node_nonces(seen_at);
"""),
    # 13: Phase 2 shadow step 3 (Jay 2026-10-25): the Capability Broker, RECORDED ONLY (ccd/broker.py). One row per
    # action that exercises authority (merge, go-live approval, deploy request/record, pane input, repository writes,
    # worktree removal) with the eight checks and whether Phase 2 would refuse it. Nothing is refused: `enforced` is
    # always 0. Written only when config phase2_broker_shadow is true. Additive.
    (13, """
CREATE TABLE broker_observations (
  id           INTEGER PRIMARY KEY,
  at           REAL NOT NULL,
  verb         TEXT NOT NULL CHECK (length(verb) <= 40),
  project      TEXT CHECK (project IS NULL OR length(project) <= 40),
  target       TEXT NOT NULL CHECK (length(target) <= 200),
  actor        TEXT NOT NULL,
  asserted     TEXT,
  via          TEXT NOT NULL,
  terms        TEXT NOT NULL CHECK (json_valid(terms)),
  would_refuse INTEGER NOT NULL CHECK (would_refuse IN (0, 1)),
  reasons      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(reasons)),
  enforced     INTEGER NOT NULL DEFAULT 0 CHECK (enforced = 0),
  version      INTEGER NOT NULL,
  prev_sha     TEXT NOT NULL,
  sha          TEXT NOT NULL UNIQUE
);
CREATE INDEX broker_observations_at ON broker_observations(at);
CREATE TRIGGER broker_observations_append_only_u BEFORE UPDATE ON broker_observations
  BEGIN SELECT RAISE(ABORT, 'broker observations are append-only'); END;
CREATE TRIGGER broker_observations_append_only_d BEFORE DELETE ON broker_observations
  BEGIN SELECT RAISE(ABORT, 'broker observations are append-only'); END;
CREATE TRIGGER broker_observations_no_replace BEFORE INSERT ON broker_observations
  WHEN EXISTS (SELECT 1 FROM broker_observations WHERE id = NEW.id OR sha = NEW.sha)
  BEGIN SELECT RAISE(ABORT, 'broker observations are append-only'); END;
"""),
    # 14: the delivery flow (ccd/flow.py, the shared flow contract). One row per ticket that has been sized or
    # reviewed under the nine-stage flow: its size, requirements and acceptance criteria, the technical reviewer's
    # plan review, the user check, the lead's closing note, send-back rounds per review stage, when its plan entered
    # technical review, and when ccd last marked it stale. A new table only, so the way back is to drop it.
    (14, """
CREATE TABLE ticket_flow (
  ticket_id    INTEGER PRIMARY KEY REFERENCES tickets(id),
  size         TEXT CHECK (size IS NULL OR size IN ('small', 'standard', 'risky')),
  requirements TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(requirements)),
  criteria     TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(criteria)),
  plan_review  TEXT CHECK (plan_review IS NULL OR json_valid(plan_review)),
  user_check   TEXT CHECK (user_check IS NULL OR json_valid(user_check)),
  closing      TEXT CHECK (closing IS NULL OR json_valid(closing)),
  rounds       TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(rounds)),
  review_due   REAL,
  stale_at     REAL,
  updated_at   REAL NOT NULL
);
"""),
    # 15: the weekly budget (CC-064 a, Jay 2026-11-23). budget_changes is an append-only record of every change to
    # the weekly budget: one row per save of the amount and the per-app shares ('settings'), and later of a temporary
    # release ('release', part b). The newest row of a kind wins. ccd.db's events are pruned after 30 days and keep
    # only a body hash, so who set the budget and through what needs its own durable record. A new table only, so the
    # way back is to drop it.
    (15, """
CREATE TABLE budget_changes (
  id             INTEGER PRIMARY KEY,
  at             REAL NOT NULL,
  actor          TEXT NOT NULL,
  via            TEXT NOT NULL CHECK (via IN ('hq', 'cto')),
  jay_message_id INTEGER,
  kind           TEXT NOT NULL CHECK (kind IN ('settings', 'release')),
  body           TEXT NOT NULL CHECK (json_valid(body))
);
CREATE INDEX budget_changes_kind ON budget_changes(kind, id);
CREATE TRIGGER budget_changes_append_only_u BEFORE UPDATE ON budget_changes
  BEGIN SELECT RAISE(ABORT, 'budget changes are append-only'); END;
CREATE TRIGGER budget_changes_append_only_d BEFORE DELETE ON budget_changes
  BEGIN SELECT RAISE(ABORT, 'budget changes are append-only'); END;
"""),
]
SCHEMA_VERSION = MIGRATIONS[-1][0]


def migrate(db, migrations=None):
    """Apply every migration newer than the file's user_version. Returns the versions applied.

    `migrations` defaults to MIGRATIONS; the migration drill passes a prefix of it to act as an older ccd."""
    migrations = MIGRATIONS if migrations is None else migrations
    latest = migrations[-1][0]
    current = db.execute("PRAGMA user_version").fetchone()[0]
    if current > latest:
        raise RuntimeError(f"tasks.db is schema v{current}, newer than this ccd (v{latest}); refusing to run")
    applied = []
    for version, sql in migrations:
        if version <= current:
            continue
        db.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
        applied.append(version)
    return applied


# The way back for a migration that only ADDS tables: drop them, newest first, and set the older version. The daemon
# never calls this; `python -m ccd.migration_safety rollback` does, with ccd stopped and a backup taken first.
# A table that holds rows is history, so `downgrade` refuses and the backup taken before the upgrade is the way back.
# A migration that is not listed here has no in-place way back.
DOWNGRADES = {
    10: ("onboarding_events", "onboarding_drafts", "agent_config_versions", "agent_registrations"),
    11: ("identity_observations", "identity_tokens"),
    12: ("node_nonces", "node_observations", "node_keys"),
    13: ("broker_observations",),
    14: ("ticket_flow",),
    15: ("budget_changes",),
}


def schema_objects(db):
    """Every table, index, trigger and view as (type, name, table, sql). SQLite's own statistics are left out."""
    return {tuple(r) for r in db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master "
                                         "WHERE name NOT LIKE 'sqlite_stat%'")}


def reference_schema(version):
    """The schema a fresh database has at `version`, built in memory from MIGRATIONS."""
    ref = sqlite3.connect(":memory:", isolation_level=None)
    try:
        migrate(ref, [m for m in MIGRATIONS if m[0] <= version])
        return schema_objects(ref)
    finally:
        ref.close()


def downgrade(db, target):
    """Undo additive migrations down to `target` in one transaction. Refuses (and changes nothing) when a step has
    no entry in DOWNGRADES, when a table it would drop holds any row, or when the result is not exactly the schema
    of `target`. Every other table and row is left as it is. Returns the versions undone, newest first."""
    current = db.execute("PRAGMA user_version").fetchone()[0]
    if current > SCHEMA_VERSION:
        raise RuntimeError(f"tasks.db is schema v{current}, newer than this ccd (v{SCHEMA_VERSION})")
    if not 1 <= target < current:
        raise RuntimeError(f"tasks.db is schema v{current}; nothing to undo down to v{target}")
    steps = list(range(current, target, -1))
    missing = [v for v in steps if v not in DOWNGRADES]
    if missing:
        raise RuntimeError(f"migration v{missing[0]} has no in-place downgrade; restore the backup taken before it")
    tables = [t for v in steps for t in DOWNGRADES[v]]
    expected = reference_schema(target)
    db.execute("BEGIN IMMEDIATE")
    try:
        held = {}
        for t in tables:
            n = db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            if n:
                held[t] = n
        if held:
            raise RuntimeError("these tables hold history, so they are not dropped: "
                               + ", ".join(f"{t} ({n} row{'' if n == 1 else 's'})" for t, n in held.items())
                               + "; restore the backup taken before the upgrade instead")
        for t in tables:
            db.execute(f"DROP TABLE {t}")           # its indexes and triggers go with it
        db.execute(f"PRAGMA user_version = {target}")
        if schema_objects(db) != expected:
            raise RuntimeError(f"the schema after the downgrade is not exactly v{target}; nothing was changed")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("integrity or foreign-key check failed after the downgrade; nothing was changed")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return steps


def _now():
    return time.time()


def _actor(actor):
    actor = str(actor or "")
    if not ACTOR_RE.match(actor):
        raise TaskError(400, "actor must be jay, system:<name> or agent:<name>")
    return actor


def _printable(text, limit, field, multiline=False):
    if not isinstance(text, str):
        raise TaskError(400, f"{field} must be text")
    bad = r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]" if multiline else r"[\x00-\x1f\x7f]"
    if re.search(bad, text):
        raise TaskError(400, f"{field} has control characters")
    if len(text) > limit:
        raise TaskError(400, f"{field} is longer than {limit} characters")
    return text


def parse_assignee(value):
    """'jay' | 'role:IMPLEMENTER' | 'agent:<name or pane id>' | None → (kind, ref)."""
    if value in (None, ""):
        return None, None
    if not isinstance(value, str):
        raise TaskError(400, "assignee must be jay, role:<ROLE>, agent:<name> or null")
    if value == "jay":
        return "jay", "jay"
    kind, _, ref = value.partition(":")
    if kind == "role" and ref in ROLES:
        return "role", ref
    if kind == "agent" and re.match(r"^[A-Za-z0-9_:.-]{1,64}$", ref or ""):
        return "agent", ref
    raise TaskError(400, f"assignee must be jay, role:<{'|'.join(ROLES)}>, agent:<name> or null")


def assignee_str(kind, ref):
    if kind is None:
        return None
    return "jay" if kind == "jay" else f"{kind}:{ref}"


class TaskStore:
    # CC-116: set by Pipeline. after_update(tid, at) runs inside update()'s transaction after a status change and
    # returns what to announce; update_settled(ticket, that) runs only after the COMMIT.
    after_update = None
    update_settled = None

    def __init__(self, path, projects=(), readonly=False):
        self.path = str(path)
        self.last_change = None
        if readonly:
            # A second, read-only connection for work done off the event loop (the
            # import preview), so it never shares the writer's open transaction.
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None,
                                      check_same_thread=False)
            self.applied = []
            return
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")  # product data: durability over speed
        self.db.execute("PRAGMA foreign_keys=ON")
        self.applied = migrate(self.db)
        self._seed_types()
        self.sync_projects(projects)

    def close(self):
        self.db.close()

    # ---------- the weekly budget (CC-064 a): budget_changes is append-only; the newest row of a kind wins ----------

    def add_budget_change(self, actor, via, kind, body, jay_message_id=None, at=None):
        """Append one row and return it. There is no update or delete path (the table's triggers refuse both)."""
        at = time.time() if at is None else at
        # CC-087: also enforce one use in the append itself, even outside the route's write transaction.
        cur = self.db.execute("INSERT INTO budget_changes(at, actor, via, jay_message_id, kind, body) "
                              "SELECT ?,?,?,?,?,? WHERE ? IS NULL OR NOT EXISTS "
                              "(SELECT 1 FROM budget_changes WHERE jay_message_id=?)",
                              (at, actor, via, jay_message_id, kind, json.dumps(body, sort_keys=True),
                               jay_message_id, jay_message_id))
        if cur.rowcount != 1:
            raise TaskError(409, "that message already moved shares; ask Jay for a new instruction")
        return {"id": cur.lastrowid, "at": at, "actor": actor, "via": via, "jayMessageId": jay_message_id,
                "kind": kind, "body": body}

    def list_budget_changes(self, kind="settings", limit=10):
        rows = self.db.execute("SELECT id, at, actor, via, jay_message_id, kind, body FROM budget_changes "
                               "WHERE kind = ? ORDER BY id DESC LIMIT ?", (kind, limit))
        return [{"id": r[0], "at": r[1], "actor": r[2], "via": r[3], "jayMessageId": r[4],
                 "kind": r[5], "body": json.loads(r[6])} for r in rows]
    def budget_releases(self, week):
        # CC-086: a new release replaces the prior release on its own line, even if another line was released after it.
        return {(r["scope"], r["key"]): r for (body,) in self.db.execute(
            "SELECT body FROM budget_changes WHERE kind='release' AND json_extract(body, '$.week')=? ORDER BY id",
            (week,)) for r in (json.loads(body),)}

    def latest_budget_change(self, kind="settings"):
        return next(iter(self.list_budget_changes(kind, limit=1)), None)

    def budget_message_used(self, mid):
        return self.db.execute("SELECT 1 FROM budget_changes WHERE jay_message_id=? LIMIT 1", (mid,)).fetchone() is not None

    # One transaction around several writes (the import): while a batch is open,
    # create/link/relate join it instead of opening their own, and any error
    # rolls the whole batch back.
    _batch_depth = 0

    def _begin(self):
        if not self._batch_depth:
            self.db.execute("BEGIN IMMEDIATE")

    def _commit(self):
        if not self._batch_depth:
            self.db.execute("COMMIT")

    def _rollback(self):
        if not self._batch_depth:
            self.db.execute("ROLLBACK")

    @contextlib.contextmanager
    def batch(self):
        if self._batch_depth:
            raise TaskError(500, "batches do not nest")
        self.db.execute("BEGIN IMMEDIATE")
        self._batch_depth = 1
        try:
            yield self
            self._batch_depth = 0
            self.db.execute("COMMIT")
        except BaseException:
            self._batch_depth = 0
            self.db.execute("ROLLBACK")
            raise

    def ticket_by_link(self, provider, kind, ref):
        """The key of a ticket (archived or not) holding this exact link, else None."""
        r = self.db.execute("SELECT t.key FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id WHERE l.provider=? "
                            "AND l.kind=? AND l.ref=? ORDER BY t.id LIMIT 1", (provider, kind, ref)).fetchone()
        return r[0] if r else None

    def reader(self):
        """A read-only TaskStore on the same file (a :memory: store reads itself)."""
        if self.path == ":memory:":
            return self
        return TaskStore(self.path, readonly=True)

    # ---------- projects and types ----------

    def _seed_types(self):
        for i, t in enumerate(DEFAULT_TYPES):
            self.db.execute("INSERT OR IGNORE INTO ticket_types(name, position) VALUES (?, ?)", (t, i))

    def sync_projects(self, projects):
        """Register projects from the one project registry (ccd/registry.py).

        A project with no registry row and no explicit prefix can hold no
        tickets, and says so. A registered project whose live prefix has changed
        since this file was written (GauzeMate GM → GZ) retires the old prefix
        and switches: already-minted keys keep their prefix and their numbers,
        the counter does not move, and nothing new uses the retired prefix.
        """
        for p in projects:
            key = p["key"]
            prefix = registry.check(key, p.get("prefix"), registry.legacy_of(key))
            # A registered project's display name is the registry's, like its prefix.
            name = registry.name_of(key) if registry.project(key) else (p.get("name") or key)
            row = self.db.execute("SELECT prefix FROM task_projects WHERE key=?", (key,)).fetchone()
            if row is None:
                owner = self.db.execute("SELECT key FROM task_projects WHERE prefix=?", (prefix,)).fetchone()
                if owner and owner[0] != key:
                    raise registry.RegistryError(
                        f"ticket prefix {prefix} of {key} is already used by {owner[0]}")
                self.db.execute("INSERT INTO task_projects(key, name, prefix, created_at) VALUES (?,?,?,?)",
                                (key, name, prefix, _now()))
            elif row[0] != prefix:
                self._retire_prefix(key, row[0], prefix)
            self.db.execute("UPDATE task_projects SET name=? WHERE key=? AND name!=?", (name, key, name))

    def _retire_prefix(self, key, old, new):
        """Move a project to a new live prefix, keeping the old one as history."""
        if old not in registry.legacy_of(key):
            raise registry.RegistryError(
                f"{key} holds keys with the prefix {old} but the registry does not list it under 'legacy'; "
                f"add {old!r} to legacy for {key} before changing its prefix to {new}")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("INSERT OR IGNORE INTO task_project_aliases(prefix, project, retired_at) VALUES (?,?,?)",
                            (old, key, _now()))
            self.db.execute("UPDATE task_projects SET prefix=? WHERE key=?", (new, key))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def aliases(self):
        """retired prefix → project key, from this file (not the registry)."""
        return {r[0]: r[1] for r in self.db.execute("SELECT prefix, project FROM task_project_aliases")}

    def projects(self):
        rows = self.db.execute("SELECT key, name, prefix, next_number FROM task_projects ORDER BY key").fetchall()
        aliases = self.aliases()
        return [{"key": r[0], "name": r[1], "prefix": r[2], "nextNumber": r[3],
                 "legacyPrefixes": sorted(a for a, k in aliases.items() if k == r[0])} for r in rows]

    def types(self):
        return [r[0] for r in self.db.execute("SELECT name FROM ticket_types WHERE archived=0 ORDER BY position")]

    def prefixes(self):
        """Live prefix → project key. Only these mint new keys."""
        return {r[0]: r[1] for r in self.db.execute("SELECT prefix, key FROM task_projects")}

    def key_prefixes(self):
        """Every prefix a real ticket key can start with: live plus retired.

        Recognition is wider than minting on purpose: GM-014 must still resolve,
        link to a PR and show in history long after GauzeMate moved to GZ. The
        retired ones come from this file and from the registry, so a prefix the
        registry retires is recognised even before a key proves it.
        """
        out = self.prefixes()
        live = set(out.values())
        out.update({pre: key for pre, key in registry.legacy_prefixes().items() if key in live})
        out.update(self.aliases())
        return out

    def meta(self):
        return {"statuses": list(STATUSES), "offPipeline": list(OFF_PIPELINE), "priorities": list(PRIORITIES),
                "types": self.types(), "roles": list(ROLES), "flags": list(FLAGS),
                "relationKinds": list(RELATION_KINDS) + ["blocked_by"], "schemaVersion": SCHEMA_VERSION}

    # ---------- reading ----------

    _COLS = ("id, project, number, key, title, description, status, priority, type, creator, assignee_kind, "
             "assignee_ref, agent_role, agent_pane_id, agent_session_id, parent_id, branch, created_at, updated_at, "
             "started_at, completed_at, due_at, estimate, needs_jay, needs_legal, needs_ui_review, needs_deploy, "
             "archived")

    def _row(self, r, keys_by_id=None):
        t = dict(zip([c.strip() for c in self._COLS.split(",")], r))
        parent_key = None
        if t["parent_id"]:
            parent_key = (keys_by_id or {}).get(t["parent_id"]) or self._key_of(t["parent_id"])
        return {
            "id": t["id"], "key": t["key"], "project": t["project"], "number": t["number"],
            "title": t["title"], "description": t["description"], "status": t["status"],
            "priority": t["priority"], "type": t["type"], "creator": t["creator"],
            "assignee": assignee_str(t["assignee_kind"], t["assignee_ref"]),
            "agentRole": t["agent_role"], "agentPaneId": t["agent_pane_id"], "agentSessionId": t["agent_session_id"],
            "parent": parent_key, "branch": t["branch"],
            "createdAt": t["created_at"], "updatedAt": t["updated_at"], "startedAt": t["started_at"],
            "completedAt": t["completed_at"], "dueAt": t["due_at"], "estimate": t["estimate"],
            "flags": [f for f in FLAGS if t[f]], "archived": bool(t["archived"]),
        }

    def _key_of(self, ticket_id):
        row = self.db.execute("SELECT key FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        return row[0] if row else None

    def _id_of(self, key):
        row = self.db.execute("SELECT id FROM tickets WHERE key=?", (str(key or "").upper(),)).fetchone()
        if not row:
            raise TaskError(404, f"no ticket {key}")
        return row[0]

    def exists(self, key):
        return self.db.execute("SELECT 1 FROM tickets WHERE key=?", (str(key or "").upper(),)).fetchone() is not None

    def list(self, project=None, include_archived=False):
        """Every ticket, compact: what the table, board and filters need. No descriptions."""
        q = f"SELECT {self._COLS} FROM tickets WHERE 1=1"
        args = []
        if project:
            q += " AND project=?"
            args.append(project)
        if not include_archived:
            q += " AND archived=0"
        rows = self.db.execute(q + " ORDER BY updated_at DESC", args).fetchall()
        keys_by_id = dict(self.db.execute("SELECT id, key FROM tickets").fetchall())
        labels, links, rel, subs = self._labels_all(), self._links_all(), self._relations_all(), self._subtask_counts()
        out = []
        for r in rows:
            t = self._row(r, keys_by_id)
            t.pop("description")
            tid = t["id"]
            t["labels"] = labels.get(tid, [])
            t["links"] = links.get(tid, [])
            pr = next((l for l in reversed(t["links"]) if l["kind"] == "pr"), None)
            t["prNumber"], t["prUrl"] = (pr["number"], pr["url"]) if pr else (None, None)
            t["blockedBy"] = [keys_by_id[s] for s, d, k in rel if k == "blocks" and d == tid]
            t["blocks"] = [keys_by_id[d] for s, d, k in rel if k == "blocks" and s == tid]
            t["subtasks"] = subs.get(tid, {"total": 0, "done": 0})
            out.append(t)
        return out

    def _labels_all(self):
        out = {}
        for tid, label in self.db.execute("SELECT ticket_id, label FROM ticket_labels ORDER BY label"):
            out.setdefault(tid, []).append(label)
        return out

    @staticmethod
    def _link(r):
        provider, kind, ref, url, title, at, by = r
        num = None
        if kind == "pr" and "#" in ref:
            tail = ref.rsplit("#", 1)[1]
            num = int(tail) if tail.isdigit() else None
        # The stored URL is never trusted for GitHub: it is rebuilt from the ref.
        return {"provider": provider, "kind": kind, "ref": ref, "url": github.link_url(provider, kind, ref, url),
                "title": title, "number": num,
                "createdAt": at, "createdBy": by}

    def _links_all(self):
        out = {}
        for r in self.db.execute("SELECT ticket_id, provider, kind, ref, url, title, created_at, created_by "
                                 "FROM ticket_links ORDER BY id"):
            out.setdefault(r[0], []).append(self._link(r[1:]))
        return out

    def _relations_all(self):
        return self.db.execute("SELECT src_id, dst_id, kind FROM ticket_relations").fetchall()

    def _subtask_counts(self):
        out = {}
        for pid, status in self.db.execute("SELECT parent_id, status FROM tickets WHERE parent_id IS NOT NULL "
                                           "AND archived=0"):
            c = out.setdefault(pid, {"total": 0, "done": 0})
            c["total"] += 1
            c["done"] += status in CLOSED
        return out

    def get(self, key):
        """One ticket with everything: relations, subtasks, links, comments and its timeline."""
        tid = self._id_of(key)
        t = self._row(self.db.execute(f"SELECT {self._COLS} FROM tickets WHERE id=?", (tid,)).fetchone())
        t["labels"] = [r[0] for r in self.db.execute("SELECT label FROM ticket_labels WHERE ticket_id=? ORDER BY label",
                                                     (tid,))]
        t["links"] = [self._link(r) for r in self.db.execute(
            "SELECT provider, kind, ref, url, title, created_at, created_by FROM ticket_links WHERE ticket_id=? "
            "ORDER BY id", (tid,))]
        pr = next((l for l in reversed(t["links"]) if l["kind"] == "pr"), None)
        t["prNumber"], t["prUrl"] = (pr["number"], pr["url"]) if pr else (None, None)
        # CC-112: ccd's stored read of the PR's changed files (pipeline._surface_store), so pipeline.policy(ticket)
        # gives every caller, merge_policy included, the same route. None before any poll has read the PR.
        t["userSurface"] = None
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ticket_flow'").fetchone():
            r = self.db.execute("SELECT rounds FROM ticket_flow WHERE ticket_id=?", (tid,)).fetchone()
            try:
                t["userSurface"] = (json.loads(r[0]) if r and r[0] else {}).get("surface")
            except (ValueError, AttributeError):
                t["userSurface"] = None
        rel = {"blocks": [], "blocked_by": [], "related": [], "duplicates": [], "duplicated_by": []}
        for s, d, kind, k_s, k_d, t_s, t_d, st_s, st_d in self.db.execute(
                "SELECT r.src_id, r.dst_id, r.kind, a.key, b.key, a.title, b.title, a.status, b.status "
                "FROM ticket_relations r JOIN tickets a ON a.id=r.src_id JOIN tickets b ON b.id=r.dst_id "
                "WHERE r.src_id=? OR r.dst_id=? ORDER BY r.id", (tid, tid)):
            outgoing = s == tid
            other = {"key": k_d if outgoing else k_s, "title": t_d if outgoing else t_s,
                     "status": st_d if outgoing else st_s}
            if kind == "blocks":
                rel["blocks" if outgoing else "blocked_by"].append(other)
            elif kind == "duplicates":
                rel["duplicates" if outgoing else "duplicated_by"].append(other)
            else:
                rel["related"].append(other)
        t["relations"] = rel
        t["blocks"] = [r["key"] for r in rel["blocks"]]
        t["blockedBy"] = [r["key"] for r in rel["blocked_by"]]
        t["subtaskList"] = [{"key": r[0], "title": r[1], "status": r[2], "assignee": assignee_str(r[3], r[4])}
                            for r in self.db.execute(
                                "SELECT key, title, status, assignee_kind, assignee_ref FROM tickets "
                                "WHERE parent_id=? AND archived=0 ORDER BY number", (tid,))]
        t["subtasks"] = {"total": len(t["subtaskList"]),
                         "done": sum(1 for s in t["subtaskList"] if s["status"] in CLOSED)}
        t["comments"] = [{"id": r[0], "author": r[1], "body": r[2], "at": r[3]} for r in self.db.execute(
            "SELECT id, author, body, created_at FROM ticket_comments WHERE ticket_id=? ORDER BY id", (tid,))]
        t["timeline"] = self.timeline(tid)
        return t

    def timeline(self, tid, limit=500):
        return [{"id": r[0], "at": r[1], "actor": r[2], "kind": r[3], "field": r[4], "from": r[5], "to": r[6],
                 "trigger": r[7], "data": json.loads(r[8] or "{}")}
                for r in self.db.execute(
                    "SELECT id, at, actor, kind, field, from_value, to_value, trigger, data FROM ticket_events "
                    "WHERE ticket_id=? ORDER BY id LIMIT ?", (tid, limit))]

    def needs(self):
        """Open tickets that wait on Jay: any needs flag, or assigned to Jay and not closed."""
        rows = self.db.execute(
            "SELECT key, project, title, status, needs_jay, needs_legal, needs_ui_review, needs_deploy, "
            "assignee_kind, updated_at FROM tickets WHERE archived=0 AND status NOT IN ('DONE','DENIED','CANCELLED') "
            "AND (needs_jay=1 OR needs_legal=1 OR needs_ui_review=1 OR needs_deploy=1) ORDER BY updated_at").fetchall()
        out = []
        for key, project, title, status, nj, nl, nu, nd, _ak, at in rows:
            flags = [f for f, on in zip(FLAGS, (nj, nl, nu, nd)) if on]
            out.append({"project": project, "ref": key, "text": title, "kind": "ticket", "url": None,
                        "flags": flags, "status": status, "since": at})
        return out

    def counts(self):
        rows = self.db.execute("SELECT status, COUNT(*) FROM tickets WHERE archived=0 GROUP BY status").fetchall()
        return {s: n for s, n in rows}

    def _key_pattern(self):
        """Live and retired prefixes, longest alternative first (GYST before GY)."""
        prefixes = self.key_prefixes()
        if not prefixes:
            return None
        return "(" + "|".join(sorted(map(re.escape, prefixes), key=len, reverse=True)) + r")-(\d{1,6})"

    def find_keys(self, text):
        """Ticket keys named anywhere in free text, case-sensitive, restricted to known prefixes."""
        pat = self._key_pattern()
        if not pat or not text:
            return []
        seen = []
        for m in re.finditer(r"(?<![A-Za-z0-9])" + pat + r"(?![A-Za-z0-9])", text):
            key = f"{m.group(1)}-{int(m.group(2)):03d}"  # CC-12 and CC-012 are one ticket
            if key not in seen:
                seen.append(key)
        return seen

    def pr_keys(self, title, branch=""):
        """The tickets a PR is FOR, strictly: a key leading its title, or leading a branch segment.

        "SV-056: fix x", "feat(ui): SV-056 x", "[SV-056] x", branch "sv-056-fix" or
        "claude/SV-056" count. A key merely mentioned ("follow-up to SV-040"), a
        revert, or "gm-2fa" does not.
        """
        pat = self._key_pattern()
        if not pat:
            return []
        keys = []
        t = (title or "").strip()
        if not re.match(r"(?i)^revert\b", t):
            m = re.match(r"^\W{0,2}(?:[a-z]+(?:\([^)]*\))?!?:\s*)?\[?" + pat + r"(?![A-Za-z0-9])", t)
            if m:
                keys.append(f"{m.group(1)}-{int(m.group(2)):03d}")
        for seg in (branch or "").split("/"):
            m = re.match(r"(?i)^" + pat + r"(?=$|[-_.])", seg)
            if m:
                prefix = next(p for p in self.key_prefixes() if p.lower() == m.group(1).lower())
                k = f"{prefix}-{int(m.group(2)):03d}"
                if k not in keys:
                    keys.append(k)
                break
        return keys

    def links_by_key(self, provider, kind):
        """Every ticket's links of one kind, in one query: key → [{ref, url, title}]."""
        out = {}
        for key, ref, url, title in self.db.execute(
                "SELECT t.key, l.ref, l.url, l.title FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id "
                "WHERE l.provider=? AND l.kind=? AND t.archived=0 ORDER BY l.id", (provider, kind)):
            out.setdefault(key, []).append({"ref": ref, "url": url, "title": title})
        return out

    def keys_linked(self, provider, kind, ref):
        return [r[0] for r in self.db.execute(
            "SELECT t.key FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id WHERE l.provider=? AND l.kind=? "
            "AND l.ref=? AND t.archived=0", (provider, kind, ref))]

    def last_status_event(self, key):
        """The newest status change: {actor, from, to, trigger}. A manual edit has no trigger; every
        automatic or pipeline step records one."""
        r = self.db.execute("SELECT e.actor, e.from_value, e.to_value, e.trigger FROM ticket_events e JOIN tickets t "
                            "ON t.id=e.ticket_id WHERE t.key=? AND e.field='status' ORDER BY e.id DESC LIMIT 1",
                            (key,)).fetchone()
        return {"actor": r[0], "from": r[1], "to": r[2], "trigger": r[3]} if r else None

    def moved_by(self, key, to, trigger):
        """True if automation ever moved the ticket to `to` for exactly this trigger (a status event whose actor
        starts with `system:`). Lets a once-only rule such as "a PR's merge moves a ticket once" survive a reopen."""
        r = self.db.execute("SELECT 1 FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.key=? "
                            "AND e.field='status' AND e.to_value=? AND e.trigger=? AND e.actor LIKE 'system:%' LIMIT 1",
                            (key, to, trigger)).fetchone()
        return r is not None

    # ---------- writing ----------

    def _audit(self, tid, actor, kind, field=None, frm=None, to=None, trigger=None, data=None, at=None):
        def s(v):
            return None if v is None else (v if isinstance(v, str) else json.dumps(v))
        self.db.execute("INSERT INTO ticket_events(ticket_id, at, actor, kind, field, from_value, to_value, trigger, "
                        "data) VALUES (?,?,?,?,?,?,?,?,?)",
                        (tid, at or _now(), actor, kind, field, s(frm), s(to), trigger, json.dumps(data or {})))

    def _touch(self, tid, at):
        self.db.execute("UPDATE tickets SET updated_at=? WHERE id=?", (at, tid))
        self.last_change = at

    def _project(self, key):
        row = self.db.execute("SELECT key, prefix, next_number FROM task_projects WHERE key=?", (key,)).fetchone()
        if not row:
            raise TaskError(404, f"unknown project {key}")
        return row

    def create(self, project, title, actor="jay", *, number=None, prefix=None, **fields):
        """A new ticket. Only project and title are required; the key comes from the project counter.

        `number` is for the reviewed import only: it keeps an existing ID (SV-056)
        and moves the counter past it, so nothing is ever renumbered or reused.

        `prefix` is narrower still: it keeps a historical ID whose prefix the
        project has since retired (GM-014 after GauzeMate moved to GZ). It
        requires `number`, so a retired prefix can never take a number from the
        counter — every ticket ccd mints on its own is a live-prefix key.
        """
        actor = _actor(actor)
        title = _printable(str(title or "").strip(), TEXT_FIELDS["title"], "title")
        if not title:
            raise TaskError(400, "title is required")
        status = fields.pop("status", None) or "INBOX"
        if status not in ALL_STATUSES:
            raise TaskError(400, f"status must be one of {', '.join(ALL_STATUSES)}")
        at = _now()
        self._begin()
        try:
            pkey, live, nxt = self._project(project)
            use = live
            if prefix is not None and prefix != live:
                if number is None:
                    raise TaskError(400, "a retired prefix can only keep an existing number, never take a new one")
                if self.aliases().get(prefix) != pkey:
                    if prefix not in registry.legacy_of(pkey):
                        raise TaskError(400, f"{prefix} is not a retired prefix of {pkey}")
                    # The registry lists it as legacy but this file never saw the
                    # move (created on the live prefix): record it as history now.
                    self.db.execute("INSERT OR IGNORE INTO task_project_aliases(prefix, project, retired_at) "
                                    "VALUES (?,?,?)", (prefix, pkey, at))
                use = prefix
            if number is not None:
                if not isinstance(number, int) or isinstance(number, bool):
                    raise TaskError(400, "number must be an integer")
                if number < 1 or self.db.execute("SELECT 1 FROM tickets WHERE project=? AND number=?",
                                                  (pkey, number)).fetchone():
                    raise TaskError(409, f"{use}-{number:03d} already exists")
            else:
                number = nxt
            key = f"{use}-{number:03d}"
            self.db.execute("UPDATE task_projects SET next_number=MAX(next_number, ?) WHERE key=?", (number + 1, pkey))
            cur = self.db.execute(
                "INSERT INTO tickets(project, number, key, title, status, creator, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (pkey, number, key, title, status, actor, at, at))
            tid = cur.lastrowid
            self._audit(tid, actor, "created", to=key, data={"title": title, "status": status}, at=at)
            changes = self._apply(tid, fields, actor, at) if fields else []
            if status == "IN_PROGRESS":
                self.db.execute("UPDATE tickets SET started_at=? WHERE id=?", (at, tid))
            if status in CLOSED:
                self.db.execute("UPDATE tickets SET completed_at=? WHERE id=?", (at, tid))
            self._commit()
        except BaseException:
            self._rollback()
            raise
        self.last_change = at
        return self.get(key), changes

    def create_requested(self, project, title, description, actor, conv, mid):
        """Create one inbox ticket for a request, with its provenance in the same write transaction."""
        ref = f"{conv}:{mid}"
        last_change = self.last_change
        try:
            # BEGIN IMMEDIATE makes the lookup and link atomic even for separate TaskStore connections.
            with self.batch():
                existing = self.ticket_by_link("messages", "request", ref)
                if existing:
                    raise TaskError(409, f"This message already has ticket {existing}.")
                ticket, _ = self.create(project, title, actor, description=description)
                at = _now()
                self.db.execute("INSERT INTO ticket_links(ticket_id, provider, kind, ref, created_at, created_by) "
                                "VALUES (?, 'messages', 'request', ?, ?, ?)", (ticket["id"], ref, at, actor))
                self._audit(ticket["id"], actor, "linked", field="request", to=ref,
                            data={"provider": "messages", "url": None}, at=at)
                ticket = self.get(ticket["key"])
        except BaseException:
            self.last_change = last_change
            raise
        return ticket

    def update(self, key, fields, actor="jay", trigger=None):
        """Change fields. Each real change is one audit row; a no-op writes nothing."""
        actor = _actor(actor)
        if not isinstance(fields, dict) or not fields:
            raise TaskError(400, "nothing to change")
        at = _now()
        self.db.execute("BEGIN IMMEDIATE")
        settled = None
        try:
            tid = self._id_of(key)
            changes = self._apply(tid, fields, actor, at, trigger=trigger)
            # CC-116: a status change is settled in the same transaction (Pipeline._settle drops an approval a hand
            # move made stale), so no caller of update can forget it and a failure rolls the move back too.
            if changes and self.after_update is not None and any(c["field"] == "status" for c in changes):
                settled = self.after_update(tid, at)
            if changes:
                self._touch(tid, at)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        ticket = self.get(key)
        if settled and self.update_settled is not None:
            self.update_settled(ticket, settled)
        return ticket, changes

    def _apply(self, tid, fields, actor, at, trigger=None):
        cur: dict = dict(zip(("status", "priority", "type", "assignee_kind", "assignee_ref", "agent_role", "agent_pane_id",
                        "agent_session_id", "parent_id", "branch", "title", "description", "due_at", "estimate",
                        "archived", "started_at") + FLAGS,
                       self.db.execute("SELECT status, priority, type, assignee_kind, assignee_ref, agent_role, "
                                       "agent_pane_id, agent_session_id, parent_id, branch, title, description, "
                                       "due_at, estimate, archived, started_at, " + ", ".join(FLAGS) +
                                       " FROM tickets WHERE id=?", (tid,)).fetchone()))
        sets, changes = {}, []

        def change(field, column, old, new, kind="updated"):
            if old == new:
                return
            sets[column] = new
            changes.append({"field": field, "from": old, "to": new})
            self._audit(tid, actor, kind, field=field, frm=old, to=new, trigger=trigger, at=at)

        known = {"title", "description", "status", "priority", "type", "assignee", "agentRole", "agentPaneId",
                 "agentSessionId", "parent", "branch", "dueAt", "estimate", "archived", "labels", "flags"} | set(FLAGS)
        unknown = set(fields) - known
        if unknown:
            raise TaskError(400, f"cannot change {', '.join(sorted(unknown))}")

        for f, limit in TEXT_FIELDS.items():
            if f in fields:
                v = fields[f]
                if f == "branch" and v in (None, ""):
                    change(f, f, cur[f], None)
                    continue
                v = _printable(str(v if v is not None else ""), limit, f, multiline=(f == "description"))
                if f == "title":
                    v = v.strip()
                    if not v:
                        raise TaskError(400, "title cannot be empty")
                change(f, f, cur[f], v, kind="updated")
        if "status" in fields:
            st = fields["status"]
            if st not in ALL_STATUSES:
                raise TaskError(400, f"status must be one of {', '.join(ALL_STATUSES)}")
            if st != cur["status"]:
                if st == "DONE":
                    # Children first: a parent closes only after every child is DONE, DENIED or CANCELLED.
                    kids = self._open_children(tid)
                    if kids:
                        raise TaskError(409, f"{self._key_of(tid)} has open children: {', '.join(kids[:10])}"
                                             f"{' …' if len(kids) > 10 else ''}; finish them first")
                change("status", "status", cur["status"], st, kind="status")
                if st == "IN_PROGRESS" and not cur["started_at"]:
                    sets["started_at"] = at
                sets["completed_at"] = at if st in CLOSED else None
        if "priority" in fields:
            if fields["priority"] not in PRIORITIES:
                raise TaskError(400, f"priority must be one of {', '.join(PRIORITIES)}")
            change("priority", "priority", cur["priority"], fields["priority"])
        if "type" in fields:
            t = fields["type"] or None
            if t is not None and t not in self.types():
                raise TaskError(400, f"type must be one of {', '.join(self.types())}")
            change("type", "type", cur["type"], t)
        if "assignee" in fields:
            kind, ref = parse_assignee(fields["assignee"])
            old = assignee_str(cur["assignee_kind"], cur["assignee_ref"])
            new = assignee_str(kind, ref)
            if old != new:
                sets["assignee_kind"], sets["assignee_ref"] = kind, ref
                changes.append({"field": "assignee", "from": old, "to": new})
                self._audit(tid, actor, "assigned", field="assignee", frm=old, to=new, trigger=trigger, at=at)
        if "agentRole" in fields:
            r = fields["agentRole"] or None
            if r is not None and r not in ROLES:
                raise TaskError(400, f"agentRole must be one of {', '.join(ROLES)}")
            change("agentRole", "agent_role", cur["agent_role"], r)
        for f, col in (("agentPaneId", "agent_pane_id"), ("agentSessionId", "agent_session_id")):
            if f in fields:
                v = fields[f] or None
                if v is not None and not re.match(r"^[A-Za-z0-9_:.-]{1,80}$", str(v)):
                    raise TaskError(400, f"{f} is not a pane or session id")
                change(f, col, cur[col], v)
        if "parent" in fields:
            pid = None
            if fields["parent"]:
                pid = self._id_of(fields["parent"])
                if pid == tid:
                    raise TaskError(400, "a ticket cannot be its own parent")
                # no cycles: walk up from the new parent
                seen, walk = set(), pid
                while walk:
                    if walk == tid:
                        raise TaskError(400, "that would make a parent loop")
                    if walk in seen:
                        break
                    seen.add(walk)
                    walk = self.db.execute("SELECT parent_id FROM tickets WHERE id=?", (walk,)).fetchone()[0]
                # Two levels at most (the flow contract): a child cannot itself be a parent.
                if pid != cur["parent_id"]:
                    grand = self.db.execute("SELECT parent_id FROM tickets WHERE id=?", (pid,)).fetchone()[0]
                    if grand:
                        raise TaskError(400, f"{self._key_of(pid)} is already a child of {self._key_of(grand)}; "
                                             f"tickets nest two levels at most")
                    kids = self._open_children(tid, closed_too=True)
                    if kids:
                        raise TaskError(400, f"{self._key_of(tid)} has children of its own ({', '.join(kids[:5])}); "
                                             f"tickets nest two levels at most")
            if pid != cur["parent_id"]:
                old_k = self._key_of(cur["parent_id"]) if cur["parent_id"] else None
                new_k = self._key_of(pid) if pid else None
                sets["parent_id"] = pid
                changes.append({"field": "parent", "from": old_k, "to": new_k})
                self._audit(tid, actor, "parent", field="parent", frm=old_k, to=new_k, trigger=trigger, at=at)
        for f, col in (("dueAt", "due_at"), ("estimate", "estimate")):
            if f in fields:
                v = fields[f]
                if v is not None and not isinstance(v, (int, float)):
                    raise TaskError(400, f"{f} must be a number or null")
                change(f, col, cur[col], v)
        if "archived" in fields:
            change("archived", "archived", bool(cur["archived"]), bool(fields["archived"]), kind="archived")
            if "archived" in sets:
                sets["archived"] = int(sets["archived"])
        flag_values = dict(fields.get("flags") or {}) if isinstance(fields.get("flags"), dict) else {}
        if "flags" in fields and not isinstance(fields["flags"], dict):
            raise TaskError(400, "flags must be an object like {\"needs_jay\": true}")
        for f in FLAGS:
            if f in fields:
                flag_values[f] = fields[f]
        for f, v in flag_values.items():
            if f not in FLAGS:
                raise TaskError(400, f"unknown flag {f}")
            change(f, f, bool(cur[f]), bool(v), kind="flag")
            if f in sets:
                sets[f] = int(sets[f])
        if "labels" in fields:
            labels = fields["labels"]
            if not isinstance(labels, list) or not all(isinstance(l, str) and LABEL_RE.match(l) for l in labels):
                raise TaskError(400, "labels are lowercase words: a-z 0-9 : . _ / -, at most 40 characters")
            old = {r[0] for r in self.db.execute("SELECT label FROM ticket_labels WHERE ticket_id=?", (tid,))}
            new = set(labels)
            for l in sorted(new - old):
                self.db.execute("INSERT INTO ticket_labels(ticket_id, label) VALUES (?,?)", (tid, l))
                self._audit(tid, actor, "label_added", field="labels", to=l, trigger=trigger, at=at)
            for l in sorted(old - new):
                self.db.execute("DELETE FROM ticket_labels WHERE ticket_id=? AND label=?", (tid, l))
                self._audit(tid, actor, "label_removed", field="labels", frm=l, trigger=trigger, at=at)
            if new != old:
                changes.append({"field": "labels", "from": sorted(old), "to": sorted(new)})
        if sets:
            cols = ", ".join(f"{c}=?" for c in sets)
            self.db.execute(f"UPDATE tickets SET {cols} WHERE id=?", (*sets.values(), tid))
        return changes

    def _open_children(self, tid, closed_too=False):
        """Keys of this ticket's children that are still open (or all of them, closed_too), in number order.
        An archived child has been set aside, so it does not hold its parent open."""
        q = "SELECT key FROM tickets WHERE parent_id=?"
        if not closed_too:
            q += " AND status NOT IN ('DONE','DENIED','CANCELLED') AND archived=0"
        return [k for (k,) in self.db.execute(q + " ORDER BY number", (tid,))]

    def note(self, key, kind, actor="jay", data=None, name=None):
        """One audit row with no field change (attachment added/removed). Names and sizes, never contents."""
        actor = _actor(actor)
        if kind not in ("attachment_added", "attachment_removed"):
            raise TaskError(400, "unknown note kind")
        at = _now()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            tid = self._id_of(key)
            added = kind == "attachment_added"
            self._audit(tid, actor, kind, field="attachment", frm=None if added else name, to=name if added else None,
                        data=data or {}, at=at)
            self._touch(tid, at)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def comment(self, key, body, actor="jay"):
        actor = _actor(actor)
        body = _printable(str(body or "").strip(), 20000, "comment", multiline=True)
        if not body:
            raise TaskError(400, "comment is empty")
        at = _now()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            tid = self._id_of(key)
            cur = self.db.execute("INSERT INTO ticket_comments(ticket_id, author, body, created_at) VALUES (?,?,?,?)",
                                  (tid, actor, body, at))
            self._audit(tid, actor, "commented", data={"commentId": cur.lastrowid, "length": len(body)}, at=at)
            self._touch(tid, at)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return self.get(key)

    def relate(self, key, kind, target, actor="jay", remove=False):
        """blocks / blocked_by / related / duplicates between two tickets. Simple edges, no graph engine."""
        actor = _actor(actor)
        if kind not in RELATION_KINDS + ("blocked_by",):
            raise TaskError(400, f"kind must be one of {', '.join(RELATION_KINDS + ('blocked_by',))}")
        at = _now()
        self._begin()
        try:
            a, b = self._id_of(key), self._id_of(target)
            if a == b:
                raise TaskError(400, "a ticket cannot relate to itself")
            src, dst, stored = (b, a, "blocks") if kind == "blocked_by" else (a, b, kind)
            if stored == "related" and src > dst:
                src, dst = dst, src  # symmetric: one row whichever side adds it
            exists = self.db.execute("SELECT id FROM ticket_relations WHERE src_id=? AND dst_id=? AND kind=?",
                                     (src, dst, stored)).fetchone()
            changed = False
            if remove and exists:
                self.db.execute("DELETE FROM ticket_relations WHERE id=?", (exists[0],))
                changed = True
            elif not remove and not exists:
                if stored == "blocks" and self.db.execute(
                        "SELECT 1 FROM ticket_relations WHERE src_id=? AND dst_id=? AND kind='blocks'",
                        (dst, src)).fetchone():
                    raise TaskError(409, "these tickets already block each other the other way")
                self.db.execute("INSERT INTO ticket_relations(src_id, dst_id, kind, created_at) VALUES (?,?,?,?)",
                                (src, dst, stored, at))
                changed = True
            if changed:
                other = str(target).upper()
                verb = "relation_removed" if remove else "relation_added"
                self._audit(a, actor, verb, field=kind, to=None if remove else other, frm=other if remove else None,
                            at=at)
                self._audit(b, actor, verb, field=_inverse(kind), to=None if remove else key.upper(),
                            frm=key.upper() if remove else None, at=at)
                self._touch(a, at)
                self._touch(b, at)
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return self.get(key), changed

    def link(self, key, provider, kind, ref, url=None, title=None, actor="jay", trigger=None, remove=False):
        """Attach an external record (a PR, a legacy issue, a URL). Idempotent."""
        actor = _actor(actor)
        if provider not in LINK_PROVIDERS:
            raise TaskError(400, f"provider must be one of {', '.join(LINK_PROVIDERS)}")
        if kind not in LINK_KINDS:
            raise TaskError(400, f"kind must be one of {', '.join(LINK_KINDS)}")
        ref = _printable(str(ref or "").strip(), 300, "ref")
        if not ref:
            raise TaskError(400, "ref is required")
        if url is not None:
            url = _printable(str(url), 500, "url")
            if url and not re.match(r"^https?://", url):
                raise TaskError(400, "url must be http(s)")
        if title is not None:
            title = _printable(str(title), 300, "title")
        at = _now()
        self._begin()
        try:
            tid = self._id_of(key)
            row = self.db.execute("SELECT id FROM ticket_links WHERE ticket_id=? AND provider=? AND kind=? AND ref=?",
                                  (tid, provider, kind, ref)).fetchone()
            changed = False
            if remove and row:
                self.db.execute("DELETE FROM ticket_links WHERE id=?", (row[0],))
                self._audit(tid, actor, "unlinked", field=kind, frm=ref, trigger=trigger, data={"provider": provider},
                            at=at)
                changed = True
            elif not remove and not row:
                self.db.execute("INSERT INTO ticket_links(ticket_id, provider, kind, ref, url, title, created_at, "
                                "created_by) VALUES (?,?,?,?,?,?,?,?)", (tid, provider, kind, ref, url, title, at, actor))
                self._audit(tid, actor, "linked", field=kind, to=ref, trigger=trigger,
                            data={"provider": provider, "url": url}, at=at)
                changed = True
            if changed:
                self._touch(tid, at)
            self._commit()
        except BaseException:
            self._rollback()
            raise
        return self.get(key), changed

    def has_link(self, key, provider, kind, ref):
        return self.db.execute(
            "SELECT 1 FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id WHERE t.key=? AND l.provider=? "
            "AND l.kind=? AND l.ref=?", (key, provider, kind, ref)).fetchone() is not None

    def context(self, key):
        """Everything an agent needs to start on a ticket, as data and as a short brief."""
        t = self.get(key)
        parent = self.get(t["parent"]) if t["parent"] else None
        lines = [f"{t['key']} · {t['title']}",
                 f"project {t['project']} · status {t['status']} · priority {t['priority']}"
                 f"{' · type ' + t['type'] if t['type'] else ''}"
                 f"{' · assignee ' + t['assignee'] if t['assignee'] else ''}"]
        if t["flags"]:
            lines.append("flags: " + ", ".join(FLAG_LABEL[f] for f in t["flags"]))
        if parent:
            lines.append(f"parent: {parent['key']} {parent['title']} ({parent['status']})")
        if t["branch"]:
            lines.append(f"branch: {t['branch']}")
        for l in t["links"]:
            lines.append(f"link: {l['provider']} {l['kind']} {l['ref']}{' ' + l['url'] if l['url'] else ''}")
        for label, items in (("blocked by", t["relations"]["blocked_by"]), ("blocks", t["relations"]["blocks"]),
                             ("related", t["relations"]["related"])):
            if items:
                lines.append(f"{label}: " + ", ".join(f"{i['key']} ({i['status']})" for i in items))
        if t["subtaskList"]:
            lines.append("subtasks: " + ", ".join(f"{s['key']} ({s['status']})" for s in t["subtaskList"]))
        if t["description"]:
            lines += ["", t["description"]]
        if t["comments"]:
            lines += ["", "notes:"] + [f"- {c['author']}: {c['body']}" for c in t["comments"][-10:]]
        lines += ["", "Not authorized by this ticket: merge, deploy, production, --apply, secrets, rule changes."]
        return {"ticket": t, "parent": parent and {k: parent[k] for k in ("key", "title", "status")},
                "brief": "\n".join(lines)}


def _inverse(kind):
    return {"blocks": "blocked_by", "blocked_by": "blocks"}.get(kind, kind)
