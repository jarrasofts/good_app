import { useCallback, useEffect, useRef, useState } from 'react';

interface CopyButtonProps {
  value: string;
  className?: string;
}

/**
 * Copy-to-clipboard with confirmation feedback.
 *
 * Two details that are easy to get wrong:
 *
 * - `navigator.clipboard` only exists on secure origins (https or localhost).
 *   On plain http over a LAN it is `undefined`, so we fall back to the legacy
 *   `execCommand` path rather than throwing.
 * - The "Copied!" state is cleared by a timer that must be cancelled on unmount,
 *   otherwise React warns about a state update on an unmounted component and,
 *   in a fast-navigating app, leaks a timer per click.
 */
export function CopyButton({ value, className = '' }: CopyButtonProps) {
  const [copied, setCopied] = useState(false);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  useEffect(() => {
    return () => {
      if (timeoutRef.current !== undefined) clearTimeout(timeoutRef.current);
    };
  }, []);

  const copy = useCallback(async () => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
      } else {
        legacyCopy(value);
      }
      setCopied(true);
      if (timeoutRef.current !== undefined) clearTimeout(timeoutRef.current);
      timeoutRef.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard access can be denied by policy. Leaving the button in its
      // default state is honest: nothing was copied.
      setCopied(false);
    }
  }, [value]);

  return (
    <button
      type="button"
      onClick={copy}
      // The accessible name changes with the state, so a screen-reader user
      // gets the same confirmation a sighted user does.
      aria-label={copied ? 'Copied to clipboard' : `Copy ${value} to clipboard`}
      className={`btn-secondary shrink-0 ${className}`}
    >
      {copied ? (
        <>
          <svg
            className="h-4 w-4 text-green-600"
            viewBox="0 0 20 20"
            fill="currentColor"
            aria-hidden="true"
          >
            <path
              fillRule="evenodd"
              d="M16.704 4.153a.75.75 0 01.143 1.052l-8 10.5a.75.75 0 01-1.127.075l-4.5-4.5a.75.75 0 011.06-1.06l3.894 3.893 7.48-9.817a.75.75 0 011.05-.143z"
              clipRule="evenodd"
            />
          </svg>
          Copied
        </>
      ) : (
        <>
          <svg className="h-4 w-4" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
            <path d="M7 3.5A1.5 1.5 0 018.5 2h3.879a1.5 1.5 0 011.06.44l3.122 3.12A1.5 1.5 0 0117 6.622V12.5a1.5 1.5 0 01-1.5 1.5h-1v-3.379a3 3 0 00-.879-2.121L10.5 5.379A3 3 0 008.379 4.5H7v-1z" />
            <path d="M4.5 6A1.5 1.5 0 003 7.5v9A1.5 1.5 0 004.5 18h7a1.5 1.5 0 001.5-1.5v-5.879a1.5 1.5 0 00-.44-1.06L9.44 6.439A1.5 1.5 0 008.378 6H4.5z" />
          </svg>
          Copy
        </>
      )}
    </button>
  );
}

/** Fallback for insecure origins where `navigator.clipboard` is unavailable. */
function legacyCopy(value: string): void {
  const textarea = document.createElement('textarea');
  textarea.value = value;
  // Keep it off-screen and non-focusable so the page does not visibly jump.
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  document.body.appendChild(textarea);
  textarea.select();
  try {
    document.execCommand('copy');
  } finally {
    document.body.removeChild(textarea);
  }
}
