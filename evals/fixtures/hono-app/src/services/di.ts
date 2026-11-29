import type { RoomService } from './room';

export function useRoom(svc: RoomService) {
  return svc.join('lobby', 'guest');
}
