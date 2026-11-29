import { ringB } from './ring-b';

// ring-a and ring-b import each other at runtime: a real cycle.
export function ringA(n: number): number {
  return n <= 0 ? 0 : ringB(n - 1);
}
