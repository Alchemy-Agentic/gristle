import { createMiddleware } from 'hono/factory';
import type { AppEnv } from '../env.js';

export function requireAuth() {
  return createMiddleware<AppEnv>(async (c, next) => {
    const header = c.req.header('Authorization');
    if (!header || !header.startsWith('Bearer ')) {
      return c.json({ error: 'unauthorized' }, 401);
    }
    const { success } = await c.env.API_LIMITER.limit({ key: header });
    if (!success) {
      return c.json({ error: 'rate_limited' }, 429);
    }
    if (!c.env.AUTH_SIGNING_SECRET) {
      return c.json({ error: 'misconfigured' }, 500);
    }
    await next();
  });
}
