import type { Env } from '../env.js';

export async function handleTaskQueue(
  batch: MessageBatch<{ taskId: string }>,
  env: Env,
  ctx: ExecutionContext,
): Promise<void> {
  for (const message of batch.messages) {
    try {
      await env.DB.prepare('UPDATE tasks SET processed = 1 WHERE id = ?')
        .bind(message.body.taskId)
        .run();
      ctx.waitUntil(env.CACHE.delete(`task:${message.body.taskId}`));
      message.ack();
    } catch (err) {
      console.error('queue item failed', err);
      message.retry();
    }
  }
}
