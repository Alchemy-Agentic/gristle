import { tools, useThing } from '@/lib';
import * as fmt from '../hooks/format';

export function renderThing(id: string) {
  const thing = useThing(id);
  return tools.sharpen(fmt.shout(thing.id));
}
