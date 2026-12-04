import { Hono } from 'hono';

const tasks = new Hono();

tasks.get('/', (c) => c.json({ tasks: [] }));
tasks.get('/:id', (c) => c.json({ id: c.req.param('id') }));
tasks.post('/', async (c) => c.json(await c.req.json(), 201));
tasks.patch('/:id', async (c) => c.json({ id: c.req.param('id'), ...(await c.req.json()) }));
tasks.delete('/:id', (c) => c.body(null, 204));

export default tasks;
