import { OpenAPIHono, createRoute, z } from '@hono/zod-openapi';

const docs = new OpenAPIHono();

// Names a schema. Not a route.
const Item = z.object({ id: z.string() }).openapi('Item');

const listItemsRoute = createRoute({
  method: 'get',
  path: '/items',
  responses: { 200: { description: 'Items' } },
});

docs.openapi(listItemsRoute, (c) => c.json([]));

docs.openapi(
  createRoute({
    method: 'post',
    path: '/items',
    responses: { 201: { description: 'Created' } },
  }),
  (c) => c.json(Item.parse({ id: 'new' })),
);

docs.get('/reference', (c) => c.text('reference'));

export { docs };
