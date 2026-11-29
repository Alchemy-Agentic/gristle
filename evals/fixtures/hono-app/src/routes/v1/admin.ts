import { Hono } from 'hono';
import { adminAuth } from '../../middleware/auth';
import { agents } from './admin-agents';

export const admin = new Hono();

admin.use('*', adminAuth);

admin.get('/apps', (c) => c.json([]));

admin.route('/agents', agents);
