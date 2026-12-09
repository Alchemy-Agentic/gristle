-- Evolve tasks (rename, add, drop columns), add indexes, and drop retired legacy_notes.

ALTER TABLE tasks RENAME COLUMN task_title TO title;
ALTER TABLE tasks ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks DROP COLUMN legacy_flag;

CREATE INDEX idx_tasks_archived ON tasks (archived);
CREATE INDEX idx_audit_log_actor ON audit_log (actor);

DROP TABLE legacy_notes;
