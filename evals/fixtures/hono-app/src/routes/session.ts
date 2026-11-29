import { Hono } from 'hono';

export const session = new Hono();

// Public: answers 401 to a wrong password in the BODY. Not an authentication check
// on the route, because it reads no credential from the request headers or cookies.
session.post('/login', async (c) => {
  const body = await c.req.json();
  if (body.password !== 'expected') return c.json({ error: 'invalid credentials' }, 401);
  return c.json({ token: 'issued' });
});
