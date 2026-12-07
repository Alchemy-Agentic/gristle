import { Hono } from 'hono';
import type { AppEnv } from '../env.js';

const tasks = new Hono<AppEnv>();

tasks.get('/', async (c) => {
  const { results } = await c.env.DB.prepare('SELECT id, title FROM tasks').all();
  return c.json({ tasks: results });
});

tasks.get('/:id', async (c) => {
  const id = c.req.param('id');
  const cached = await c.env.CACHE.get(id);
  if (cached) {
    return c.json(JSON.parse(cached));
  }
  const row = await c.env.DB.prepare('SELECT id, title FROM tasks WHERE id = ?').bind(id).first();
  return c.json({ id, row });
});

tasks.post('/', async (c) => {
  const { DB, JOBS } = c.env;
  const body = await c.req.json();
  await DB.prepare('INSERT INTO tasks (title) VALUES (?)').bind(body.title).run();
  await JOBS.send({ kind: 'created' });
  return c.json(body, 201);
});

tasks.patch('/:id', async (c) => {
  const id = c.req.param('id');
  const attachment = await c.env.FILES.get(id);
  // Intentionally undeclared in both wrangler.toml and Env to exercise undeclared-use checks.
  const extra = await (c.env as Record<string, any>).MISSING_KV.get(id);
  // Intentionally undeclared secret read to exercise referenced-undeclared secret detection.
  const webhookSig = (c.env as Record<string, any>).UNDECLARED_WEBHOOK_SECRET;
  return c.json({ id, attachment, extra, hasSig: Boolean(webhookSig), ...(await c.req.json()) });
});

tasks.delete('/:id', async (c) => {
  await c.env.DB.prepare('DELETE FROM tasks WHERE id = ?').bind(c.req.param('id')).run();
  return c.body(null, 204);
});

export default tasks;
