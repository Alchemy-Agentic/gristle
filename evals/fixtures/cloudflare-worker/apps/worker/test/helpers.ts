import { Hono } from 'hono';
import tasks from '../src/routes/tasks.js';

// Helper under singular `test/` directory: neither its probe route nor its unauthenticated
// mount of `tasks` may become a Route or mark `/v1/tasks` unauthenticated.
export function createTestApp() {
  const app = new Hono();
  app.get('/probe', (c) => c.json({ probe: true }));
  app.route('/', tasks);
  return app;
}
