import { describe, expect, it } from 'vitest';
import type { Label } from '../services/util';

// Imports only a type from util.ts, so it never runs formatLabel or parse.
function makeLabel(): Label {
  return { id: 'a' };
}

describe('Label', () => {
  it('has an id', () => {
    expect(makeLabel().id).toBe('a');
  });
});
