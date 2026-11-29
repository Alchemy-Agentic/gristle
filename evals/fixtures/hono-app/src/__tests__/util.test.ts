import { describe, expect, it } from 'vitest';
import { formatLabel } from '../services/util';

describe('formatLabel', () => {
  it('trims and upper-cases', () => {
    expect(formatLabel(' a ')).toBe('A');
  });
});
