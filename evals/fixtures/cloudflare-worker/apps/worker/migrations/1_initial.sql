-- Initial D1 schema for the public cloudflare-worker precision fixture.

CREATE TABLE tasks (
  id TEXT PRIMARY KEY,
  task_title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  legacy_flag INTEGER DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  action TEXT NOT NULL,
  actor TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE legacy_notes (
  id TEXT PRIMARY KEY,
  body TEXT NOT NULL
);

CREATE INDEX idx_tasks_status ON tasks (status);
