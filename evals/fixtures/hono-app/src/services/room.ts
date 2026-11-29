import { formatLabel } from '@/lib';

export class RoomService {
  private members = new Map<string, string>();

  async join(id: string, names: string): Promise<string> {
    this.members.set(id, names);
    this.announce(id);
    return id;
  }

  async rejoin(id: string): Promise<string> {
    return this.join(id, '');
  }

  private announce(id: string): void {
    console.warn('joined', id);
  }
}

export const roomService = new RoomService();

export function describeRoom(id: string) {
  return { id, label: formatLabel(id) };
}
