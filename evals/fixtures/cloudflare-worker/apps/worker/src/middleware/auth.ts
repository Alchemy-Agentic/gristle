import { createMiddleware } from 'hono/factory';

export function requireAuth() {
  return createMiddleware(async (c, next) => {
    const header = c.req.header('Authorization');
    if (!header || !header.startsWith('Bearer ')) {
      return c.json({ error: 'unauthorized' }, 401);
    }
    await next();
  });
}
