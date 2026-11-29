import type { Context, Next } from 'hono';

export async function keyAuth(c: Context, next: Next) {
  if (!c.req.header('x-api-key')) return c.json({ error: 'unauthorized' }, 401);
  await next();
}

export async function adminAuth(c: Context, next: Next) {
  if (c.req.header('x-admin-secret') !== 'expected') return c.json({ error: 'forbidden' }, 403);
  await next();
}

export function isOwner(c: Context): boolean {
  return c.req.header('x-owner') === '1';
}

export async function ownerDelegation(c: Context, next: Next) {
  if (!c.req.header('x-owner-proof')) return c.json({ error: 'unauthorized' }, 401);
  await next();
}

// Rejects every caller that is not an operator. Nothing in its name says so.
export async function operatorOnly(c: Context, next: Next) {
  if (c.req.header('x-operator') !== 'expected') return c.json({ error: 'forbidden' }, 403);
  await next();
}
