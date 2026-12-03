// Browser HTTP client named `api`. Neither its definition nor its internal calls are routes.
async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(path, {
    method,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return (await res.json()) as T;
}

export const api = {
  get: <T>(path: string) => request<T>('GET', path),
  post: <T>(path: string, body?: unknown) => request<T>('POST', path, body),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, body),
  delete: (path: string) => request<void>('DELETE', path),
};

function buildRefreshPayload() {
  return { refresh: true };
}

export function refreshSession() {
  return api.post('/v1/session/refresh', buildRefreshPayload());
}
