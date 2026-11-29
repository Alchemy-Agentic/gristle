import { Hono } from 'hono';
import { describeRoom, roomService } from '../../services/room';

export const chat = new Hono();

chat.post('/stream', async (c) => {
  // JSON.parse, Array.join and c.req.param are not the repo's parse / join.
  const body = JSON.parse(await c.req.text());
  const names = [body.first, body.second].join(',');
  const room = await roomService.join(body.id, names);
  return c.json({ room, id: c.req.param('id') });
});

chat.get('/:id', (c) => c.json(describeRoom(c.req.param('id'))));
