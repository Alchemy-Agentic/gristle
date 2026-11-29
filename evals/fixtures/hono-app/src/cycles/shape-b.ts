// Only a type comes back from shape-a: erased at compile time, so no runtime cycle.
import type { Shape } from './shape-a';

export function describeShape(shape: Shape): string {
  return `${shape.sides} sides`;
}
