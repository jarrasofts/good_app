/// <reference types="vite/client" />

/**
 * Typed environment variables.
 *
 * Vite only exposes variables prefixed with `VITE_` to client code -- that
 * prefix is a safety boundary, not a convention: anything exposed here is
 * baked into the bundle and readable by anyone who loads the page. Never put a
 * secret in a `VITE_` variable.
 */
interface ImportMetaEnv {
  /**
   * Base URL for API calls. Empty string means "same origin", which is the
   * production setup (nginx proxies /api to the backend).
   */
  readonly VITE_API_BASE_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
