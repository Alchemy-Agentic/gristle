import { formatLabel } from './util';

type Handler = (name: string) => string;

function onCreate(name: string): string {
  return formatLabel(name);
}

function onDelete(name: string): string {
  return name;
}

const handlers: Record<string, Handler> = { create: onCreate, delete: onDelete };

export function dispatch(kind: string, name: string): string {
  return handlers[kind](name);
}
