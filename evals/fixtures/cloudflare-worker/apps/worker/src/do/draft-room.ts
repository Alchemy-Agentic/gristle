import { DurableObject } from 'cloudflare:workers';
import type { Env } from '../env.js';

export class DraftRoom extends DurableObject<Env> {
  async fetch(): Promise<Response> {
    return new Response('draft');
  }
}
