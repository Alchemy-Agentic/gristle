import { Hono } from 'hono';

// A production route about test coverage. The file name starts with "test-".
export const testGaps = new Hono();

export function findGaps(): string[] {
  return [];
}

testGaps.get('/', (c) => c.json(findGaps()));
