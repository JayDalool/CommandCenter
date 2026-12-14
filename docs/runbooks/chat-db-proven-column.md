# Chat database v1 migration and rollback

CC-083 adds `messages.proven INTEGER NOT NULL DEFAULT 0` and sets `PRAGMA user_version=1`
when ccd opens chat.db. The column and version advance in one SQLite write transaction.
Existing rows have zero proof. A version-zero database with the column already present advances
to version one on open.

## Roll back

Keep the database and file directory together. Use a SQLite backup to capture chat.db with its
committed WAL contents before deploying. To roll the code back, stop ccd and start the previous
version using the same database and file directory. Its explicit reads and inserts work with the
added column and preserve messages written since deployment. Leave the column and version in place.
A database restore requires Jay's approval and loses writes since the backup.

## Drill on a copy

From `server/`, run `python -m unittest tests.test_chat.Store.test_proof_migration_on_a_backup_and_old_queries`
in the worktree virtual environment. It seeds a version-zero SQLite database and backs it up into
isolated copies. It opens each copy twice, including a version-zero copy with the column already present.
Both copies reach version one, the original message reads with zero proof, and the previous query still
reads the message. The source stays at version zero.
