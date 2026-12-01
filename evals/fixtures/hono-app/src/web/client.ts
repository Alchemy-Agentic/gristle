// The browser's API client. Its methods share their names with a router's, and it
// is called `api`, but nothing here registers a route.
type Json = Record<string, unknown>;

async function send<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(path, { method, body: body === undefined ? undefined : JSON.stringify(body) });
  return (await res.json()) as T;
}

export const api = {
  get: <T>(path: string) => send<T>('GET', path),
  post: <T>(path: string, body?: unknown) => send<T>('POST', path, body),
  patch: <T>(path: string, body?: Json) => send<T>('PATCH', path, body),
  delete: (path: string) => send<void>('DELETE', path),
};

export type Api = typeof api;

export function useQuery<T>(run: (a: Api) => Promise<T>): Promise<T> {
  return run(api);
}

export function useMutation<A extends unknown[], T>(run: (a: Api, ...args: A) => Promise<T>) {
  return (...args: A) => run(api, ...args);
}

export function useForm<T>(initial: T): [T, (next: T) => void] {
  let value = initial;
  return [value, (next) => (value = next)];
}
