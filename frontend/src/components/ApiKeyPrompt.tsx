import { type FormEvent, useId, useState } from 'react';

interface ApiKeyPromptProps {
  onSubmit: (apiKey: string) => void;
  /** Shown when a previously stored key has just been rejected. */
  rejected?: boolean;
}

/**
 * Collects the admin API key for the analytics dashboard.
 *
 * Handling of the secret:
 *
 * - `type="password"` so it is not shoulder-surfable, with an explicit reveal
 *   toggle (hiding it with no way to check what you typed is a usability trap).
 * - `autoComplete="off"` and `name="admin-api-key"` keep it out of the browser's
 *   saved-passwords flow, which would sync it to a cloud account.
 * - It is stored in `sessionStorage` by the caller, never in a cookie -- a
 *   cookie would be sent automatically on every request, including to the
 *   public endpoints, widening where the secret travels.
 */
export function ApiKeyPrompt({ onSubmit, rejected = false }: ApiKeyPromptProps) {
  const [value, setValue] = useState('');
  const [revealed, setRevealed] = useState(false);
  const inputId = useId();

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = value.trim();
    if (trimmed) onSubmit(trimmed);
  };

  return (
    <form onSubmit={handleSubmit} className="card mx-auto max-w-md space-y-4">
      <div>
        <h1 className="text-lg font-bold">Admin access required</h1>
        <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
          Analytics are protected. Enter the admin API key to continue. It is kept for this
          browser tab only.
        </p>
      </div>

      {rejected && (
        <p
          role="alert"
          className="rounded-lg border border-red-300 bg-red-50 p-3 text-sm text-red-800
                     dark:border-red-900 dark:bg-red-950/50 dark:text-red-200"
        >
          That key was rejected. Check it and try again.
        </p>
      )}

      <div>
        <label htmlFor={inputId} className="label">
          Admin API key
        </label>
        <div className="flex gap-2">
          <input
            id={inputId}
            name="admin-api-key"
            type={revealed ? 'text' : 'password'}
            className="input font-mono"
            value={value}
            onChange={(event) => setValue(event.target.value)}
            autoComplete="off"
            spellCheck={false}
            autoFocus
            required
          />
          <button
            type="button"
            className="btn-secondary shrink-0"
            onClick={() => setRevealed((current) => !current)}
            aria-pressed={revealed}
          >
            {revealed ? 'Hide' : 'Show'}
          </button>
        </div>
      </div>

      <button type="submit" className="btn-primary w-full" disabled={!value.trim()}>
        Unlock analytics
      </button>
    </form>
  );
}
