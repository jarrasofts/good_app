import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchAnalytics } from '@/api/analytics';
import { clearStoredApiKey, getStoredApiKey, storeApiKey } from '@/api/client';
import { AnalyticsTable } from '@/components/AnalyticsTable';
import { ApiKeyPrompt } from '@/components/ApiKeyPrompt';
import { ErrorBanner } from '@/components/ErrorBanner';
import { Spinner } from '@/components/Spinner';
import type { AnalyticsResponse, AsyncState, NormalisedApiError } from '@/types';

const REFRESH_INTERVAL_MS = 30_000;

/**
 * `/analytics` -- the protected dashboard.
 *
 * Flow:
 *   1. Look for a key in `sessionStorage`. If absent, show the prompt.
 *   2. Fetch. A 401 clears the stored key and returns to the prompt, so a
 *      rotated key cannot leave the user stuck on an error screen.
 *   3. Auto-refresh every 30s, matching the backend's analytics cache TTL --
 *      polling faster would only ever return the same cached payload.
 */
export function AnalyticsPage() {
  const [apiKey, setApiKey] = useState<string | null>(() => getStoredApiKey());
  const [rejected, setRejected] = useState(false);
  const [state, setState] = useState<AsyncState<AnalyticsResponse>>({ status: 'idle' });

  // Holds the in-flight request so a re-render (or unmount) can cancel it.
  // Without this, a slow response can resolve after the component is gone and
  // overwrite fresher state.
  const abortRef = useRef<AbortController | null>(null);

  const load = useCallback(async (key: string) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    setState((current) =>
      // Keep showing the previous table while refreshing: replacing it with a
      // spinner every 30 seconds makes the page feel broken.
      current.status === 'success' ? current : { status: 'loading' },
    );

    try {
      const data = await fetchAnalytics(key, { signal: controller.signal });
      setState({ status: 'success', data });
      setRejected(false);
    } catch (error) {
      const apiError = error as NormalisedApiError;
      // An aborted request is not a failure; it means we superseded it.
      if (apiError.code === 'ERR_CANCELED' || controller.signal.aborted) return;

      if (apiError.status === 401) {
        clearStoredApiKey();
        setApiKey(null);
        setRejected(true);
        setState({ status: 'idle' });
        return;
      }
      setState({ status: 'error', error: apiError });
    }
  }, []);

  useEffect(() => {
    if (!apiKey) return undefined;

    void load(apiKey);
    const timer = setInterval(() => void load(apiKey), REFRESH_INTERVAL_MS);

    return () => {
      clearInterval(timer);
      abortRef.current?.abort();
    };
  }, [apiKey, load]);

  const onKeySubmitted = useCallback((key: string) => {
    storeApiKey(key);
    setRejected(false);
    setApiKey(key);
  }, []);

  const onSignOut = useCallback(() => {
    clearStoredApiKey();
    setApiKey(null);
    setState({ status: 'idle' });
  }, []);

  if (!apiKey) {
    return <ApiKeyPrompt onSubmit={onKeySubmitted} rejected={rejected} />;
  }

  return (
    <div className="space-y-6">
      {/* A plain <div>, not a <header>: `Layout` already owns the page's single
          `banner` landmark, and a second one here would leave a screen-reader
          user with two indistinguishable "banner" regions. */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Analytics</h1>
          <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
            Most visited links in the last 24 hours. Refreshes automatically.
          </p>
        </div>

        <div className="flex items-center gap-2">
          {state.status === 'loading' && <Spinner label="Loading analytics" />}
          <button
            type="button"
            className="btn-secondary"
            onClick={() => void load(apiKey)}
            disabled={state.status === 'loading'}
          >
            Refresh
          </button>
          <button type="button" className="btn-secondary" onClick={onSignOut}>
            Forget key
          </button>
        </div>
      </div>

      {state.status === 'error' && (
        <ErrorBanner error={state.error} onRetry={() => void load(apiKey)} />
      )}

      {state.status === 'loading' && (
        <div className="card flex items-center justify-center gap-3 py-12 text-sm text-slate-500">
          <Spinner className="h-5 w-5" label="Loading analytics" />
          Loading analytics…
        </div>
      )}

      {state.status === 'success' && (
        <AnalyticsTable
          items={state.data.items}
          windowHours={state.data.window_hours}
          totalClicks={state.data.total_clicks}
          generatedAt={state.data.generated_at}
        />
      )}
    </div>
  );
}
