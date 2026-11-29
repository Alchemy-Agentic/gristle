import { Hono } from 'hono';
import { optionalAuth } from '../middleware/auth';

export const feed = new Hono();

// Attaches the user when a token is present and lets everyone through.
feed.use('*', optionalAuth);

feed.get('/latest', (c) => c.json([]));
