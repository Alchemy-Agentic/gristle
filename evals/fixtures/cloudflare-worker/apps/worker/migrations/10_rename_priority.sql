-- Number 10: must sort after 9_add_priority.sql (lexical sort would fail here).

ALTER TABLE tasks RENAME COLUMN priority TO priority_level;
