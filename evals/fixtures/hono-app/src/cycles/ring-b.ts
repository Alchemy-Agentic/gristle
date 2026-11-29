import { ringA } from './ring-a';

export function ringB(n: number): number {
  return n <= 0 ? 1 : ringA(n - 1);
}
