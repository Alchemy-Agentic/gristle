import { DurableObject } from 'cloudflare:workers';
import type { Env } from '../env.js';

export class TaskRoom extends DurableObject<Env> {
  async fetch(): Promise<Response> {
    return new Response('room');
  }
}

export class PresenceRoom extends DurableObject<Env> {
  async fetch(): Promise<Response> {
    return new Response('presence');
  }
}
