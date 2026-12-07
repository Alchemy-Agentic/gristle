export interface Env {
  ASSETS: Fetcher;
  DB: D1Database;
  FILES: R2Bucket;
  CACHE: KVNamespace;
  ROOMS: DurableObjectNamespace;
  JOBS: Queue;
  API_LIMITER: RateLimit;
  APP_ENV: string;
  PUBLIC_API_ORIGIN: string;
  // Runtime secret configured via `wrangler secret put` (in Env + .dev.vars.example, referenced in code).
  AUTH_SIGNING_SECRET: string;
  // Declared in Env only (absent from .dev.vars.example and never referenced in code).
  STALE_API_KEY: string;
  // Resource binding declared in Env but intentionally absent from wrangler.toml.
  ARCHIVE_BUCKET: R2Bucket;
  // Note: AI, EMPTY_OPTION, and WEBHOOK_SECRET are declared in wrangler.toml
  // but intentionally omitted from Env to exercise Env-interface mismatch detection.
}

export type AppEnv = {
  Bindings: Env;
  Variables: {
    userId: string;
  };
};
