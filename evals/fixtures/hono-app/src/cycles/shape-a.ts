import { describeShape } from './shape-b';

export interface Shape {
  sides: number;
}

export function square(): string {
  return describeShape({ sides: 4 });
}
