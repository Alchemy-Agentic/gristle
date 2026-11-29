import { Hono } from 'hono';
import { logger } from 'hono/logger';
import { docs } from './routes/docs';
import { health } from './routes/health';
import { ops } from './routes/ops';
import { v1 } from './routes/v1/index';

const app = new Hono();

app.use('*', logger());
app.route('/', health);
app.route('/docs', docs);
app.route('/ops', ops);
app.route('/v1', v1);

export default app;
