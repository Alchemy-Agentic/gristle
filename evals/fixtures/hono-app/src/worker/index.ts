// A Cloudflare Worker shaped like a real one: a Hono app, sub-apps mounted with
// app.route(), one wildcard auth middleware built by a factory, and the ESM
// `.js` import specifiers TypeScript wants for `.ts` files.
import { Hono } from 'hono';
import { requireAuth } from './auth.js';
import people from './people.js';

const app = new Hono();

// Before the auth middleware, and outside /v1: public.
app.get('/status', (c) => c.json({ ok: true }));

app.use('/v1/*', requireAuth());

app.get('/v1/me', (c) => c.json({ me: true }));
app.route('/v1/people', people);

async function scheduled(): Promise<void> {}

export default { fetch: app.fetch, scheduled };
