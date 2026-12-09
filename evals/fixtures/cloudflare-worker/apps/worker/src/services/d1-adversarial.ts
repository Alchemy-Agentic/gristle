import { buildExternalQuery, sanitizeColumn } from './sql-helpers.js';

const ALLOWED_TABLES = new Set(['tasks', 'audit_log']);

// Pass-through local helpers with reassuring names (must NEVER be trusted by name).
const formatTable = (t: string): string => t;

function sanitizeColumnLocal(c: string): string {
  return c;
}

function safeIdent(x: string): string {
  return x;
}

function placeholders(x: string): string {
  return x;
}

// Regex guard validates the wrong parameter `y`, then returns unvalidated `x`.
function cleanWrongParam(x: string, y: string): string {
  if (!/^a+$/.test(y)) {
    throw new Error('invalid');
  }
  return x;
}

// Strips quotes instead of doubling internal quotes and wrapping in outer double quotes.
function stripQuotes(c: string): string {
  return c.replace(/"/g, '');
}

// Provably safe: wraps in double quotes and doubles internal `"` globally.
const escapeIdent = (c: string): string => `"${c.replace(/"/g, '""')}"`;

// Same-file SQL builder returning an interpolated query.
function buildUnsafeSql(filter: string): string {
  return `SELECT id FROM tasks WHERE title = '${filter}'`;
}

export async function passThroughFormatTable(db: D1Database, table: string) {
  return db.prepare(`SELECT id FROM ${formatTable(table)} LIMIT 1`).all();
}

export async function passThroughSanitizeColumn(db: D1Database, col: string) {
  return db.prepare(`SELECT ${sanitizeColumnLocal(col)} FROM tasks LIMIT 1`).all();
}

export async function passThroughSafeIdent(db: D1Database, col: string) {
  return db.prepare(`SELECT ${safeIdent(col)} FROM tasks LIMIT 1`).all();
}

export async function passThroughPlaceholders(db: D1Database, raw: string) {
  return db.prepare(`SELECT id FROM tasks WHERE id IN (${placeholders(raw)}) LIMIT 1`).all();
}

export async function importedHelperQuery(db: D1Database, col: string) {
  return db.prepare(`SELECT ${sanitizeColumn(col)} FROM tasks LIMIT 1`).all();
}

export async function memberHelperQuery(
  db: D1Database,
  u: { formatField: (c: string) => string },
  col: string,
) {
  return db.prepare(`SELECT ${u.formatField(col)} FROM tasks LIMIT 1`).all();
}

export async function regexWrongParamQuery(db: D1Database, col: string, other: string) {
  return db.prepare(`SELECT id FROM tasks ORDER BY ${cleanWrongParam(col, other)} LIMIT 10`).all();
}

export async function quoteStrippingQuery(db: D1Database, col: string) {
  return db.prepare(`SELECT id FROM tasks ORDER BY ${stripQuotes(col)} LIMIT 10`).all();
}

export async function doubleQuoteEscapedSafeQuery(db: D1Database, col: string) {
  return db.prepare(`SELECT ${escapeIdent(col)} FROM tasks LIMIT 10`).all();
}

export async function sameFileBuilderDirectQuery(db: D1Database, userInput: string) {
  return db.prepare(buildUnsafeSql(userInput)).all();
}

export async function externalBuilderViaVarQuery(db: D1Database, userInput: string) {
  const s = buildExternalQuery(userInput);
  return db.prepare(s).all();
}

export async function stringConcatMethodQuery(db: D1Database, status: string) {
  return db.prepare('SELECT id FROM tasks WHERE status = '.concat(status)).all();
}

export async function parameterSqlQuery(db: D1Database, sql: string) {
  return db.prepare(sql).all();
}

export async function reassignedSqlQuery(db: D1Database, q: string) {
  let sql = 'SELECT 1';
  if (q) {
    sql = `SELECT id FROM tasks WHERE title = '${q}'`;
  }
  return db.prepare(sql).all();
}

export async function arrayUnshiftQuery(db: D1Database, col: string) {
  const cols = ['id', 'title'];
  cols.unshift(col);
  return db.prepare(`SELECT ${cols.join(', ')} FROM tasks LIMIT 10`).all();
}

export async function arrayIndexAssignQuery(db: D1Database, col: string) {
  const cols = ['id', 'title'];
  cols[0] = col;
  return db.prepare(`SELECT ${cols.join(', ')} FROM tasks LIMIT 10`).all();
}

export async function longStaticConcatQuery(db: D1Database) {
  const sql =
    'SELECT ' +
    'c0, ' +
    'c1, ' +
    'c2, ' +
    'c3, ' +
    'c4, ' +
    'c5, ' +
    'c6, ' +
    'c7, ' +
    'c8, ' +
    'c9, ' +
    'c10, ' +
    'c11, ' +
    'c12 ' +
    'FROM tasks ' +
    'LIMIT 10';
  return db.prepare(sql).all();
}

export async function numberedPlaceholderReuseQuery(db: D1Database, term: string) {
  return db.prepare('SELECT id FROM tasks WHERE title = ?1 OR status = ?1 LIMIT 10').bind(term).all();
}

export async function aggregateCountQuery(db: D1Database) {
  return db.prepare('SELECT count(*) FROM tasks').all();
}

export async function guardAfterUseQuery(db: D1Database, table: string) {
  const res = await db.prepare(`SELECT id FROM ${table} LIMIT 1`).all();
  if (!ALLOWED_TABLES.has(table)) {
    throw new Error('forbidden');
  }
  return res;
}

export async function arrayAliasDeclaratorQuery(db: D1Database, col: string) {
  const cols = ['id'];
  const alias = cols;
  alias.push(col);
  return db.prepare(`SELECT ${cols.join(', ')} FROM tasks LIMIT 10`).all();
}

export async function arrayAliasPropertyAssignQuery(db: D1Database, col: string) {
  const cols = ['id'];
  const box: { x?: string[] } = {};
  box.x = cols;
  box.x.push(col);
  return db.prepare(`SELECT ${cols.join(', ')} FROM tasks LIMIT 10`).all();
}

export async function arrayAliasObjectLiteralQuery(db: D1Database, col: string) {
  const cols = ['id'];
  const holder = { cols };
  holder.cols.push(col);
  return db.prepare(`SELECT ${cols.join(', ')} FROM tasks LIMIT 10`).all();
}

export async function arrayAliasArrayLiteralQuery(db: D1Database, col: string) {
  const cols = ['id'];
  const nested = [cols];
  nested[0].push(col);
  return db.prepare(`SELECT ${cols.join(', ')} FROM tasks LIMIT 10`).all();
}

export async function arrayAliasReturnedQuery(db: D1Database, col: string) {
  const cols = ['id'];
  const expose = () => cols;
  expose().push(col);
  return db.prepare(`SELECT ${cols.join(', ')} FROM tasks LIMIT 10`).all();
}

// Query targeting a concrete table that does not exist in apps/worker/migrations/.
export async function readMissingTable(db: D1Database, id: string) {
  return db.prepare('SELECT id FROM missing_metrics WHERE id = ? LIMIT 1').bind(id).first();
}


