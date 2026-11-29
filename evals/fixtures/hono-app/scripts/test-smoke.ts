import { describe, expect, it } from 'vitest';
import { formatLabel } from '../src/services/util';

// A real test whose file name starts with "test-".
describe('smoke', () => {
  it('formats', () => {
    expect(formatLabel('a')).toBe('A');
  });
});
