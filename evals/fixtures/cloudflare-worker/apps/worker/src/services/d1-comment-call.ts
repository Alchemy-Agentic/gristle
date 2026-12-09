// Standalone file whose only D1 call places a block comment between dot and prepare,
// ensuring file-level D1 pre-filtering never drops commented member access.
export async function commentBeforePrepare(db: D1Database, user: string) {
  return db./*x*/prepare(`SELECT id FROM tasks WHERE title = '${user}' LIMIT 10`).all();
}
