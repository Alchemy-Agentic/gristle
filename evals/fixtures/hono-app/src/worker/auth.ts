import type { MiddlewareHandler } from 'hono';

// A factory: `app.use('/v1/*', requireAuth())` registers what it returns.
export const requireAuth = (): MiddlewareHandler => async (c, next) => {
  if (!c.req.header('Authorization')?.startsWith('Bearer ')) {
    return c.json({ error: 'unauthorized' }, 401);
  }
  await next();
};
