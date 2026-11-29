import type { Context, Next } from 'hono';
import { createMiddleware } from 'hono/factory';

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

// Read without a key: the one public legacy route.
const LEGACY_PUBLIC = new Set(['/legacy/status']);

// Built with a wrapper, so it is a variable holding a call, not a function.
export const operatorKeyOnly = createMiddleware(async (c, next) => {
  if (c.req.method === 'GET' && LEGACY_PUBLIC.has(c.req.path)) return next();
  const verdict = c.req.header('x-operator-key') === 'expected' ? 'ok' : 'denied';
  if (verdict !== 'ok') return c.json({ error: 'operator key required' }, 401);
  return next();
});

// Lets every request through; sets the user when a token is present.
export async function optionalAuth(c: Context, next: Next) {
  const token = c.req.header('authorization');
  if (token) c.set('user', token);
  await next();
}

// Rejects every caller that is not an operator. Nothing in its name says so.
export async function operatorOnly(c: Context, next: Next) {
  if (c.req.header('x-operator-key') !== 'expected') return c.json({ error: 'forbidden' }, 403);
  await next();
}
