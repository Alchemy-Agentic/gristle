import { Hono } from 'hono';
import { requireAuth } from './middleware/auth.js';
import tasks from './routes/tasks.js';

const app = new Hono();

// Public routes registered outside /v1.
app.get('/', (c) => c.text('task-board worker'));
app.get('/health', (c) => c.json({ ok: true }));

// Path-scoped authentication protecting all /v1/* routes and mounted sub-apps.
app.use('/v1/*', requireAuth());

app.get('/v1/me', (c) => c.json({ user: 'current' }));
app.route('/v1/tasks', tasks);

export default {
  fetch: app.fetch,
};
