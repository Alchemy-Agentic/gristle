import type { Env } from '../env.js';

const TASK_COLUMNS = ['id', 'title', 'status'].join(', ');

function quoteIdent(name: string): string {
  if (!/^[a-zA-Z_][a-zA-Z0-9_]*$/.test(name)) {
    throw new Error('Invalid SQL identifier');
  }
  return `"${name}"`;
}

// Safe identifier-helper interpolation through a local alias (`const db = env.DB`).
export async function countRowsInTable(env: Env, table: string, orgId: string) {
  const db = env.DB;
  return db
    .prepare(`SELECT COUNT(*) AS total FROM ${quoteIdent(table)} WHERE org_id = ? LIMIT 1`)
    .bind(orgId)
    .first();
}

// Safe fixed column-list interpolation with bound parameters and LIMIT.
export async function listTasksByStatus(env: Env, status: string, limit: number) {
  const db = env.DB;
  return db
    .prepare(`SELECT ${TASK_COLUMNS} FROM tasks WHERE status = ? LIMIT ?`)
    .bind(status, limit)
    .all();
}

// Intentionally injectable raw-variable interpolation (no .bind()).
export async function searchTasksUnsafe(env: Env, statusFilter: string) {
  return env.DB.prepare(`SELECT id, title FROM tasks WHERE status = '${statusFilter}'`).all();
}

// Safe .batch([...]) with two bound INSERT statements through a local alias.
export async function createTaskWithAudit(env: Env, title: string, actor: string) {
  const db = env.DB;
  return db.batch([
    db.prepare('INSERT INTO tasks (title) VALUES (?)').bind(title),
    db.prepare('INSERT INTO audit_log (action, actor) VALUES (?, ?)').bind('create_task', actor),
  ]);
}

// Query executed inside a Promise.all(ids.map(...)) loop (N+1 round-trips).
export async function archiveTasksIndividually(env: Env, ids: string[]) {
  const db = env.DB;
  return Promise.all(
    ids.map((id) => db.prepare('UPDATE tasks SET archived = 1 WHERE id = ?').bind(id).run()),
  );
}
