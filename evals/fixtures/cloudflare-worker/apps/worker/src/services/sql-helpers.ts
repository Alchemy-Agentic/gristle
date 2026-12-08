// External helper module imported by d1-adversarial.ts to verify that imported
// helpers are marked `unverified_helper` (never trusted by name) and imported SQL
// builders produce `sql_resolved = false`.

export function sanitizeColumn(col: string): string {
  return col;
}

export function buildExternalQuery(filter: string): string {
  return `SELECT id FROM tasks WHERE title = '${filter}'`;
}
