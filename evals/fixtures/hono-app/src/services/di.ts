import type { RoomService } from './room';
import { getRoomService, untypedRoomService } from './room';

export function useRoom(svc: RoomService) {
  return svc.join('lobby', 'guest');
}

// A call on another call's result, through a declared return type.
export function viaFactory() {
  return getRoomService().join('lobby', 'guest');
}

// The same through an untyped factory: not linked.
export function viaUntypedFactory() {
  return untypedRoomService().join('lobby', 'guest');
}
