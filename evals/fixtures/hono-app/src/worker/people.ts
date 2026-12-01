import { Hono } from 'hono';

const people = new Hono();

people.get('/', (c) => c.json([]));
people.get('/:id', (c) => c.json({ id: c.req.param('id') }));
people.post('/', async (c) => c.json(await c.req.json(), 201));

export default people;
