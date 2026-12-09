-- Search D1 migrations with intentionally unresolved CREATE VIRTUAL TABLE and CREATE VIEW.
-- Queries on docs, open_tasks, or any other unmatched table must be unverified_tables,
-- never reported as missing_tables.

CREATE TABLE search_terms (
  id TEXT PRIMARY KEY,
  term TEXT NOT NULL
);

CREATE VIRTUAL TABLE docs USING fts5(title, body);

CREATE VIEW open_tasks AS SELECT id, term FROM search_terms;
