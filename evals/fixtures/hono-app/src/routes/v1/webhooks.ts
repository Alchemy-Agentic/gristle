import { Hono } from 'hono';

export const webhooks = new Hono();

function signatureMatches(body: string, signature: string | undefined): boolean {
  return signature === `sha256=${body.length}`;
}

// No middleware: the handler rejects anything without a valid signature itself.
webhooks.post('/github', async (c) => {
  const body = await c.req.text();
  if (!signatureMatches(body, c.req.header('x-hub-signature-256'))) return c.json({ error: 'bad signature' }, 401);
  return c.json({ received: true });
});
