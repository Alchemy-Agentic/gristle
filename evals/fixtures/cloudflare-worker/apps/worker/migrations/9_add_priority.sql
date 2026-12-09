-- Number 9: must sort before 10_rename_priority.sql (Wrangler numeric ordering).

ALTER TABLE tasks ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
