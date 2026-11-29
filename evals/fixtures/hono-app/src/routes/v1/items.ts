import { Hono } from 'hono';
import { createItem, listItems } from '../../services/items';

export function makeItemRoutes() {
  const routes = new Hono();

  routes.get('/items', (c) => c.json(listItems()));
  routes.post('/items', async (c) => c.json(createItem(await c.req.text())));

  return routes;
}
