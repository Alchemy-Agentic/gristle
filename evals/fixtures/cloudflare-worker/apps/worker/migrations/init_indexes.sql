-- Unnumbered file: must sort after all numbered migrations (1_, 0002_, 9_, 10_).

CREATE INDEX idx_tasks_priority ON tasks (priority_level);
