export interface Env {
  SEARCH_DB: D1Database;
}

export async function readSearchTerms(env: Env, term: string) {
  return env.SEARCH_DB.prepare('SELECT id, term FROM search_terms WHERE term = ? LIMIT 10').bind(term).all();
}

export async function searchDocsFts(env: Env, query: string) {
  return env.SEARCH_DB.prepare('SELECT title FROM docs WHERE docs MATCH ? LIMIT 10').bind(query).all();
}

export async function listOpenTasksView(env: Env) {
  return env.SEARCH_DB.prepare('SELECT id, term FROM open_tasks LIMIT 20').all();
}

export async function readOtherUnderIncompleteReplay(env: Env, id: string) {
  return env.SEARCH_DB.prepare('SELECT id FROM other_unverified WHERE id = ? LIMIT 1').bind(id).first();
}
