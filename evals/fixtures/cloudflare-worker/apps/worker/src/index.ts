import { Hono } from 'hono';
import type { AppEnv, Env } from './env.js';
import { handleTaskQueue } from './handlers/queue.js';
import { requireAuth } from './middleware/auth.js';
import tasks from './routes/tasks.js';

const app = new Hono<AppEnv>();

// Public routes registered outside /v1.
app.get('/', (c) => c.text('task-board worker'));
app.get('/health', (c) => c.json({ ok: true, env: c.env.APP_ENV }));

// Path-scoped authentication protecting all /v1/* routes and mounted sub-apps.
app.use('/v1/*', requireAuth());

app.get('/v1/me', (c) => c.json({ user: 'current', origin: c.env.PUBLIC_API_ORIGIN }));
app.route('/v1/tasks', tasks);

async function purgeStaleCache(env: Env): Promise<void> {
  await env.CACHE.delete('stale');
}

export { PresenceRoom, TaskRoom } from './do/task-room.js';

export default {
  fetch: app.fetch,
  async scheduled(_controller: ScheduledController, env: Env) {
    try {
      await purgeStaleCache(env);
    } catch (err) {
      // Intentionally logs without rethrowing to exercise swallows_errors detection.
      console.error('scheduled cleanup failed', err);
    }
  },
  queue: handleTaskQueue,
};
