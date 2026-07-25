import { type FormEvent, useCallback, useId, useState } from 'react';
import { createLink, looksLikeValidUrl, validateAlias } from '@/api/links';
import { CopyButton } from '@/components/CopyButton';
import { ErrorBanner } from '@/components/ErrorBanner';
import { Spinner } from '@/components/Spinner';
import type { AsyncState, LinkResponse, NormalisedApiError } from '@/types';

/**
 * The link-creation form.
 *
 * State is modelled as a discriminated union (`AsyncState`) rather than three
 * independent booleans. With `loading`/`error`/`data` as separate flags it is
 * possible to represent "loading and error at the same time"; with a union that
 * state simply does not exist, and TypeScript checks every branch.
 */
export function LinkForm() {
  const [longUrl, setLongUrl] = useState('');
  const [alias, setAlias] = useState('');
  const [state, setState] = useState<AsyncState<LinkResponse>>({ status: 'idle' });
  const [clientErrors, setClientErrors] = useState<{ url?: string; alias?: string }>({});

  // `useId` gives stable, collision-free ids for label/input/aria-describedby
  // wiring even if the component is rendered more than once on a page.
  const urlId = useId();
  const aliasId = useId();
  const urlErrorId = `${urlId}-error`;
  const aliasErrorId = `${aliasId}-error`;

  const validate = useCallback((): boolean => {
    const errors: { url?: string; alias?: string } = {};

    if (!longUrl.trim()) {
      errors.url = 'Enter a URL to shorten.';
    } else if (!looksLikeValidUrl(longUrl)) {
      errors.url = 'Enter a full URL including http:// or https://';
    }

    const aliasError = validateAlias(alias);
    if (aliasError) errors.alias = aliasError;

    setClientErrors(errors);
    return Object.keys(errors).length === 0;
  }, [longUrl, alias]);

  const onSubmit = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      if (!validate()) return;

      setState({ status: 'loading' });
      try {
        const link = await createLink(longUrl, alias);
        setState({ status: 'success', data: link });
        // Clear the alias but keep the URL: the common next action is
        // "shorten that again with a different alias".
        setAlias('');
      } catch (error) {
        setState({ status: 'error', error: error as NormalisedApiError });
      }
    },
    [longUrl, alias, validate],
  );

  const isLoading = state.status === 'loading';

  return (
    <div className="space-y-6">
      <form onSubmit={onSubmit} className="card space-y-5" noValidate>
        <div>
          <label htmlFor={urlId} className="label">
            Destination URL
          </label>
          <input
            id={urlId}
            name="long_url"
            type="url"
            inputMode="url"
            autoComplete="url"
            placeholder="https://example.com/a/very/long/url"
            className={`input ${clientErrors.url ? 'input-error' : ''}`}
            value={longUrl}
            onChange={(event) => setLongUrl(event.target.value)}
            disabled={isLoading}
            required
            // These two attributes are what make the error announced rather
            // than merely displayed.
            aria-invalid={Boolean(clientErrors.url)}
            aria-describedby={clientErrors.url ? urlErrorId : undefined}
          />
          {clientErrors.url && (
            <p id={urlErrorId} className="mt-1.5 text-sm text-red-600 dark:text-red-400">
              {clientErrors.url}
            </p>
          )}
        </div>

        <div>
          <label htmlFor={aliasId} className="label">
            Custom alias <span className="font-normal text-slate-500">(optional)</span>
          </label>
          <input
            id={aliasId}
            name="custom_alias"
            type="text"
            placeholder="summer-sale"
            maxLength={19}
            autoComplete="off"
            spellCheck={false}
            className={`input ${clientErrors.alias ? 'input-error' : ''}`}
            value={alias}
            onChange={(event) => setAlias(event.target.value)}
            disabled={isLoading}
            aria-invalid={Boolean(clientErrors.alias)}
            aria-describedby={clientErrors.alias ? aliasErrorId : `${aliasId}-hint`}
          />
          {clientErrors.alias ? (
            <p id={aliasErrorId} className="mt-1.5 text-sm text-red-600 dark:text-red-400">
              {clientErrors.alias}
            </p>
          ) : (
            <p
              id={`${aliasId}-hint`}
              className="mt-1.5 text-xs text-slate-500 dark:text-slate-400"
            >
              Letters, digits and hyphens. 3–19 characters.
            </p>
          )}
        </div>

        <button type="submit" className="btn-primary w-full sm:w-auto" disabled={isLoading}>
          {isLoading ? (
            <>
              <Spinner label="Creating short link" />
              Shortening…
            </>
          ) : (
            'Shorten URL'
          )}
        </button>
      </form>

      {state.status === 'error' && (
        <ErrorBanner error={state.error} onDismiss={() => setState({ status: 'idle' })} />
      )}

      {state.status === 'success' && <Result link={state.data} />}
    </div>
  );
}

function Result({ link }: { link: LinkResponse }) {
  return (
    <div
      className="animate-fade-in card border-green-300 bg-green-50 dark:border-green-900 dark:bg-green-950/40"
      // `polite` rather than `assertive`: the result is good news, not an
      // emergency, so it should not interrupt whatever is being read.
      aria-live="polite"
    >
      <h2 className="text-sm font-semibold text-green-800 dark:text-green-200">
        Your short link is ready
      </h2>

      <div className="mt-3 flex flex-col gap-3 sm:flex-row sm:items-center">
        <a
          href={link.short_url}
          target="_blank"
          // `noopener` is a security requirement, not a nicety: without it the
          // opened page can navigate this tab via `window.opener`.
          rel="noopener noreferrer"
          className="flex-1 truncate rounded-lg border border-green-300 bg-white px-3.5 py-2.5
                     font-mono text-sm text-brand-700 hover:underline
                     dark:border-green-900 dark:bg-slate-900 dark:text-brand-300"
          data-testid="short-url"
        >
          {link.short_url}
        </a>
        <CopyButton value={link.short_url} />
      </div>

      <dl className="mt-4 space-y-1 text-xs text-slate-600 dark:text-slate-400">
        <div className="flex gap-2">
          <dt className="font-medium">Destination:</dt>
          <dd className="truncate-url" title={link.long_url}>
            {link.long_url}
          </dd>
        </div>
        <div className="flex gap-2">
          <dt className="font-medium">Created:</dt>
          <dd>{new Date(link.created_at).toLocaleString()}</dd>
        </div>
      </dl>
    </div>
  );
}
