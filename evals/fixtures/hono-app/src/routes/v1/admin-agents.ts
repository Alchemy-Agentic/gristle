import { Hono } from 'hono';

export const agents = new Hono();

agents.get('/:id', (c) => c.json({ id: c.req.param('id') }));
