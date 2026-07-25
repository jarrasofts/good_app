/**
 * TypeScript mirrors of the backend's Pydantic contracts.
 *
 * These are hand-maintained on purpose rather than generated: the generated
 * output from `openapi-typescript` is far noisier than the four shapes this app
 * actually consumes, and hand-writing them forces a conscious decision when the
 * contract changes. The consumer-driven contract test
 * (`backend/app/tests/test_contract_analytics.py` + `contracts/analytics-v1.json`)
 * is what stops these from silently drifting out of sync with the provider.
 */

/** Response of `POST /api/links`. */
export interface LinkResponse {
  short_code: string;
  short_url: string;
  long_url: string;
  is_custom: boolean;
  /** ISO-8601 timestamp. */
  created_at: string;
  expires_at: string | null;
}

/** Request body of `POST /api/links`. */
export interface CreateLinkRequest {
  long_url: string;
  /**
   * Optional. Must be omitted entirely when empty -- the backend uses
   * `extra="forbid"` semantics for unknown keys and treats `null` as a value,
   * so sending `custom_alias: ""` is a 422.
   */
  custom_alias?: string;
}

/** One row of the analytics table. */
export interface TopLinkItem {
  short_code: string;
  short_url: string;
  long_url: string;
  clicks: number;
  last_click_at: string | null;
  created_at: string;
}

/** Response of `GET /api/analytics`. */
export interface AnalyticsResponse {
  window_hours: number;
  generated_at: string;
  total_clicks: number;
  items: TopLinkItem[];
}

/**
 * The error envelope every backend failure uses.
 * See `app.main._error_response`.
 */
export interface ApiErrorBody {
  detail: string;
  code: string;
  request_id: string | null;
  errors?: Array<{ field: string; message: string; type: string }>;
}

/**
 * A normalised error the UI can render without knowing about axios.
 *
 * Keeping this separate from axios' own error type means a future swap to
 * `fetch` touches exactly one file (`src/api/client.ts`).
 */
export interface NormalisedApiError {
  message: string;
  code: string;
  status: number | null;
  requestId: string | null;
  /** Field-level validation messages, keyed by field name. */
  fieldErrors?: Record<string, string>;
  /** Seconds to wait before retrying, from `Retry-After` on a 429. */
  retryAfterSeconds?: number;
}

/** Discriminated union for async UI state. Exhaustive by construction. */
export type AsyncState<T> =
  | { status: 'idle' }
  | { status: 'loading' }
  | { status: 'success'; data: T }
  | { status: 'error'; error: NormalisedApiError };
