import { Hono } from 'hono';
import { operatorOnly } from '../middleware/auth';

export const ops = new Hono();

ops.use('*', operatorOnly);

ops.get('/status', (c) => c.json({ status: 'ok' }));
