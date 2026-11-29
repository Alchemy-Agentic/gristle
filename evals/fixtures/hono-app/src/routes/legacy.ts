import { Hono } from 'hono';

// Guarded by app.ts, which applies `operatorKeyOnly` to /legacy and /legacy/* in a loop.
export const legacy = new Hono();

legacy.post('/run', (c) => c.json({ ok: true }));

// Exempted inside operatorKeyOnly: open.
legacy.get('/status', (c) => c.json({ status: 'ok' }));
