import type { NormalisedApiError } from '@/types';

interface ErrorBannerProps {
  error: NormalisedApiError;
  onDismiss?: () => void;
  onRetry?: () => void;
}

/**
 * Renders an API failure.
 *
 * Three things make this more useful than `alert(error.message)`:
 *
 * 1. `role="alert"` -- screen readers announce it immediately, without the user
 *    having to go looking for what changed.
 * 2. The `request_id` is shown. That single string is what lets support find
 *    the exact request in the backend logs; without it, "it didn't work" is
 *    unactionable.
 * 3. Rate-limit responses surface the server's own `Retry-After`, so the advice
 *    is accurate rather than a guess.
 */
export function ErrorBanner({ error, onDismiss, onRetry }: ErrorBannerProps) {
  return (
    <div
      role="alert"
      className="animate-fade-in rounded-lg border border-red-300 bg-red-50 p-4 text-sm
                 dark:border-red-900 dark:bg-red-950/50"
    >
      <div className="flex items-start gap-3">
        <svg
          className="mt-0.5 h-5 w-5 shrink-0 text-red-600 dark:text-red-400"
          viewBox="0 0 20 20"
          fill="currentColor"
          aria-hidden="true"
        >
          <path
            fillRule="evenodd"
            d="M18 10A8 8 0 112 10a8 8 0 0116 0zm-8-4a1 1 0 011 1v3a1 1 0 11-2 0V7a1 1 0 011-1zm0 8a1 1 0 100-2 1 1 0 000 2z"
            clipRule="evenodd"
          />
        </svg>

        <div className="min-w-0 flex-1">
          <p className="font-medium text-red-800 dark:text-red-200">{error.message}</p>

          {error.retryAfterSeconds !== undefined && (
            <p className="mt-1 text-red-700 dark:text-red-300">
              Try again in {error.retryAfterSeconds} second
              {error.retryAfterSeconds === 1 ? '' : 's'}.
            </p>
          )}

          {error.fieldErrors && (
            <ul className="mt-2 list-inside list-disc space-y-0.5 text-red-700 dark:text-red-300">
              {Object.entries(error.fieldErrors).map(([field, message]) => (
                <li key={field}>
                  <span className="font-mono text-xs">{field}</span>: {message}
                </li>
              ))}
            </ul>
          )}

          {error.requestId && (
            <p className="mt-2 text-xs text-red-600 dark:text-red-400">
              Reference:{' '}
              <code className="rounded bg-red-100 px-1 py-0.5 font-mono dark:bg-red-900/60">
                {error.requestId}
              </code>
            </p>
          )}

          {onRetry && (
            <button
              type="button"
              onClick={onRetry}
              className="mt-3 text-sm font-semibold text-red-800 underline hover:no-underline
                         dark:text-red-200"
            >
              Try again
            </button>
          )}
        </div>

        {onDismiss && (
          <button
            type="button"
            onClick={onDismiss}
            aria-label="Dismiss error"
            className="shrink-0 rounded p-1 text-red-600 hover:bg-red-100
                       dark:text-red-400 dark:hover:bg-red-900/60"
          >
            <svg className="h-4 w-4" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
              <path d="M6.28 5.22a.75.75 0 00-1.06 1.06L8.94 10l-3.72 3.72a.75.75 0 101.06 1.06L10 11.06l3.72 3.72a.75.75 0 101.06-1.06L11.06 10l3.72-3.72a.75.75 0 00-1.06-1.06L10 8.94 6.28 5.22z" />
            </svg>
          </button>
        )}
      </div>
    </div>
  );
}
