import * as path from 'node:path';
import { join } from 'node:path';
import { parse } from './util';

export function listItems(): string[] {
  return parse('a,b').map((part) => join('items', part));
}

export function createItem(name: string): string {
  return path.join('items', name);
}
