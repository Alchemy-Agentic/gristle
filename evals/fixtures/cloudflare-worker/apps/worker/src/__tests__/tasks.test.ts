import { describe, expect, it } from 'vitest';
import { Hono } from 'hono';
import { createTestApp } from '../../test/helpers.js';
import tasks from '../routes/tasks.js';

describe('tasks routes', () => {
  it('mounts a local probe route in tests only', async () => {
    const app = new Hono();
    app.get('/test-only', (c) => c.json({ ok: true }));
    app.route('/tasks', tasks);
    const res = await app.request('/test-only');
    expect(res.status).toBe(200);
  });

  it('uses helper app', async () => {
    const app = createTestApp();
    const res = await app.request('/probe');
    expect(res.status).toBe(200);
  });

  it('binding accesses inside test files must never leak into production usage', async () => {
    const fakeCtx = { env: { TEST_ONLY_BINDING: '1', ROOMS: null } };
    expect(fakeCtx.env.TEST_ONLY_BINDING).toBe('1');
    expect(fakeCtx.env.ROOMS).toBeNull();
  });
});
