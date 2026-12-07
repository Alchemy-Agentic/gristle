// Cloudflare Pages Function in the apps/web WorkerConfig scope (no TS Env interface).
export async function onRequest(context: { request: Request; env: Record<string, any> }) {
  const target = new URL(context.request.url);
  if (!context.env.API_BASE_URL) {
    return new Response('missing origin', { status: 500 });
  }
  return context.env.API_WORKER.fetch(
    new Request(`${context.env.API_BASE_URL}${target.pathname}`, context.request),
  );
}
