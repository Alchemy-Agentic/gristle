// Every call shape a React screen uses to reach the Worker's API. None is a route.
import { api, useForm, useMutation, useQuery } from './client';

type Person = { id: string; name: string };

export function peopleScreen(id: string) {
  const list = useQuery((api) => api.get<Person[]>('/v1/people'));
  const one = useQuery((api) => api.get<Person>(`/v1/people/${id}`));
  const [form] = useForm({ name: '' });
  const create = useMutation((api) => api.post<Person>('/v1/people', form));
  const rename = useMutation((api, body: Partial<Person>) => api.patch<Person>(`/v1/people/${id}`, body));
  const remove = useMutation((api) => api.delete(`/v1/people/${id}`));
  return { list, one, create, rename, remove };
}

export async function importPeople(rows: Person[]) {
  for (const row of rows) {
    await api.post('/v1/people', row);
  }
  const summary = { imported: rows.length };
  return api.post('/v1/people/imports', summary);
}

export function tag(id: string) {
  return api.post(`/v1/people/${id}/tags`, ['vip', 'met']);
}

export function restore(id: string) {
  return api.post(`/v1/people/${id}/restore`, { reason: 'undo' });
}
