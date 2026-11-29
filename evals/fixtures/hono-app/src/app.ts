import { Hono } from 'hono';
import { logger } from 'hono/logger';
import { docs } from './routes/docs';
import { feed } from './routes/feed';
import { health } from './routes/health';
import { ops } from './routes/ops';
import { session } from './routes/session';
import { v1 } from './routes/v1/index';

const app = new Hono();

app.use('*', logger());
app.route('/', health);
app.route('/docs', docs);
app.route('/ops', ops);
app.route('/session', session);
app.route('/feed', feed);
app.route('/v1', v1);

export default app;
