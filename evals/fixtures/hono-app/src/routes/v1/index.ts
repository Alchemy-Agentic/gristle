import { Hono } from 'hono';
import { isOwner, keyAuth, ownerDelegation } from '../../middleware/auth';
import { admin } from './admin';
import { chat } from './chat';
import { makeItemRoutes } from './items';
import { testGaps } from './test-gaps';
import { webhooks } from './webhooks';

export const v1 = new Hono();

// Mounted BEFORE the key check: each brings its own.
v1.route('/admin', admin);
v1.route('/webhooks', webhooks);

v1.use('*', async (c, next) => (isOwner(c) ? ownerDelegation(c, next) : keyAuth(c, next)));

v1.route('/chat', chat);
v1.route('/', makeItemRoutes());
v1.route('/test-gaps', testGaps);
