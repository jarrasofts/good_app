import axios, {
  type AxiosError,
  type AxiosInstance,
  type InternalAxiosRequestConfig,
} from 'axios';
import type { ApiErrorBody, NormalisedApiError } from '@/types';

/**
 * The single axios instance used by the whole app.
 *
 * Everything that must be true of *every* request lives here rather than being
 * repeated at call sites:
 *
 * - base URL from the environment,
 * - a client-generated `X-Request-Id` so a user-reported problem can be traced
 *   through the backend logs,
 * - a timeout (axios has none by default -- a hung request would spin forever),
 * - one error-normalisation step, so components never touch `AxiosError`.
 */

/**
 * `VITE_API_BASE_URL` is empty by default: nginx (production) and the Vite dev
 * proxy both serve the API from the same origin, so relative URLs are correct
 * and we avoid CORS entirely. Set it only when the API lives on another host.
 */
export const API_BASE_URL: string = import.meta.env.VITE_API_BASE_URL ?? '';

/** Where the admin key lives. `sessionStorage`, not `localStorage`: it is
 *  cleared when the tab closes, which bounds the exposure window on a shared
 *  machine. It is still readable by any script on the origin, which is exactly
 *  why the CSP in nginx.conf forbids third-party scripts. */
export const API_KEY_STORAGE_KEY = 'urlshortener.adminApiKey';

const REQUEST_TIMEOUT_MS = 15_000;

function generateRequestId(): string {
  // `crypto.randomUUID` is unavailable on insecure origins and in older jsdom,
  // so fall back rather than throwing inside an interceptor.
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `web-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export const apiClient: AxiosInstance = axios.create({
  baseURL: API_BASE_URL,
  timeout: REQUEST_TIMEOUT_MS,
  headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
  // No cookies are used; the admin key travels in a header. This keeps the API
  // immune to CSRF by construction.
  withCredentials: false,
});

// --------------------------------------------------------------------------
// Request interceptor
// --------------------------------------------------------------------------
apiClient.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  config.headers.set('X-Request-Id', generateRequestId());
  return config;
});

// --------------------------------------------------------------------------
// Response interceptor -- normalise every failure into one shape
// --------------------------------------------------------------------------
apiClient.interceptors.response.use(
  (response) => response,
  (error: unknown) => Promise.reject(normaliseError(error)),
);

/**
 * Convert anything axios can throw into a `NormalisedApiError`.
 *
 * Exported for direct unit testing: this function is where a bad refactor would
 * silently turn a helpful message into "Request failed with status code 422".
 */
export function normaliseError(error: unknown): NormalisedApiError {
  if (!axios.isAxiosError(error)) {
    return {
      message: error instanceof Error ? error.message : 'An unexpected error occurred.',
      code: 'unknown_error',
      status: null,
      requestId: null,
    };
  }

  const axiosError = error as AxiosError<ApiErrorBody>;

  // No response at all: DNS failure, offline, CORS rejection, or timeout.
  if (!axiosError.response) {
    const isTimeout = axiosError.code === 'ECONNABORTED';
    return {
      message: isTimeout
        ? 'The request timed out. Please try again.'
        : 'Could not reach the server. Check your connection and try again.',
      code: isTimeout ? 'timeout' : 'network_error',
      status: null,
      requestId: null,
    };
  }

  const { status, data, headers } = axiosError.response;
  const requestId =
    data?.request_id ?? (headers?.['x-request-id'] as string | undefined) ?? null;

  // Field-level validation errors, flattened for direct form binding.
  const fieldErrors = data?.errors?.reduce<Record<string, string>>((accumulator, item) => {
    accumulator[item.field] = item.message;
    return accumulator;
  }, {});

  const retryAfterHeader = headers?.['retry-after'] as string | undefined;
  const retryAfterSeconds = retryAfterHeader ? Number(retryAfterHeader) : undefined;

  return {
    message: data?.detail ?? defaultMessageForStatus(status),
    code: data?.code ?? `http_${status}`,
    status,
    requestId,
    ...(fieldErrors && Object.keys(fieldErrors).length > 0 ? { fieldErrors } : {}),
    ...(retryAfterSeconds !== undefined && Number.isFinite(retryAfterSeconds)
      ? { retryAfterSeconds }
      : {}),
  };
}

function defaultMessageForStatus(status: number): string {
  switch (status) {
    case 401:
      return 'Your API key was rejected. Please enter it again.';
    case 403:
      return 'You do not have permission to do that.';
    case 404:
      return 'Not found.';
    case 409:
      return 'That alias is already taken. Try another one.';
    case 429:
      return 'Too many requests. Please slow down and try again shortly.';
    case 503:
      return 'The service is temporarily unavailable. Please try again.';
    default:
      return status >= 500
        ? 'Something went wrong on our side. Please try again.'
        : 'The request could not be completed.';
  }
}

// --------------------------------------------------------------------------
// Admin key helpers
// --------------------------------------------------------------------------

/** Read the stored admin key, tolerating a `sessionStorage` that throws
 *  (Safari private mode, or a hardened browser profile). */
export function getStoredApiKey(): string | null {
  try {
    return window.sessionStorage.getItem(API_KEY_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function storeApiKey(key: string): void {
  try {
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, key);
  } catch {
    // Storage unavailable: the key still works for this page's lifetime, the
    // user is simply prompted again after a reload. Not worth failing over.
  }
}

export function clearStoredApiKey(): void {
  try {
    window.sessionStorage.removeItem(API_KEY_STORAGE_KEY);
  } catch {
    // Nothing to do.
  }
}
