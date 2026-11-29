import { describe, expect, it } from 'vitest';
import { describeRoom } from '../services/room';

// Calls describeRoom, which calls formatLabel: this block exercises both.
describe('describeRoom', () => {
  it('labels the room', () => {
    expect(describeRoom(' r ').label).toBe('R');
  });
});
