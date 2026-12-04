import { api } from '../lib/api';

type Task = { id: string; title: string; fields: { done: boolean } };
type TaskInput = { title: string };

function useState<T>(initial: T): [T, (next: T) => void] {
  let state = initial;
  return [state, (next) => (state = next)];
}

function makePayload(title: string) {
  return { title };
}

export function createTask(body: TaskInput) {
  return api.post<Task>('/v1/tasks', body);
}

export function updateTaskFields(task: Task) {
  return api.patch<Task>(`/v1/tasks/${task.id}`, task.fields);
}

export function TaskEditor({ payload, id }: { payload: TaskInput; id: string }) {
  const [draft] = useState({ title: '' });
  const submitDraft = () => api.post<Task>('/v1/tasks', draft);
  const submitProp = () => api.patch<Task>(`/v1/tasks/${id}`, payload);
  const submitPromised = () => api.post<Task>('/v1/tasks', makePayload('queued')).then((t) => t.id);
  const submitForm = () => api.post('/v1/tasks/upload', new FormData());
  const submitJson = () => api.post('/v1/tasks/raw', JSON.stringify(payload));
  const submitTernary = (isNew: boolean) => api.post('/v1/tasks/mode', isNew ? draft : payload);
  const remove = async () => await api.delete(`/v1/tasks/${id}`);

  return (
    <section>
      <button onClick={submitDraft}>Draft</button>
      <button onClick={submitProp}>Save</button>
      <button onClick={submitPromised}>Queue</button>
      <button onClick={submitForm}>Upload</button>
      <button onClick={submitJson}>Raw</button>
      <button onClick={() => submitTernary(true)}>Mode</button>
      <button onClick={remove}>Delete</button>
    </section>
  );
}

export function batchPatch(updates: Array<{ id: string; body: Partial<TaskInput> }>) {
  for (const { id, body } of updates) {
    void api.patch(`/v1/tasks/${id}`, body);
  }
}
