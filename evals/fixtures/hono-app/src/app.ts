import { Hono } from 'hono';
import { logger } from 'hono/logger';
import { docs } from './routes/docs';
import { feed } from './routes/feed';
import { health } from './routes/health';
import { legacy } from './routes/legacy';
import { operatorKeyOnly } from './middleware/auth';
import { ops } from './routes/ops';
import { session } from './routes/session';
import { v1 } from './routes/v1/index';

const app = new Hono();

app.use('*', logger());

// Auth applied in a loop. Covers /legacy and what is under it, not /health.
for (const path of ['/legacy', '/legacy/*']) {
  app.use(path, operatorKeyOnly);
}

app.route('/', health);
app.route('/docs', docs);
app.route('/ops', ops);
app.route('/session', session);
app.route('/feed', feed);
app.route('/legacy', legacy);
app.route('/v1', v1);

export default app;
