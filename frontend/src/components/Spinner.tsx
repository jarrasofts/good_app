interface SpinnerProps {
  /** Tailwind size classes. Defaults to a 16px inline spinner. */
  className?: string;
  /** Announced to screen readers while busy. */
  label?: string;
}

/**
 * An inline loading indicator.
 *
 * `role="status"` plus a visually-hidden label is what makes a spinner
 * meaningful to a screen reader; a bare spinning `<div>` announces nothing at
 * all, so the user just experiences an unexplained pause.
 */
export function Spinner({ className = 'h-4 w-4', label = 'Loading' }: SpinnerProps) {
  return (
    <span role="status" aria-live="polite" className="inline-flex items-center">
      <svg
        className={`animate-spin ${className}`}
        // The SVG is decorative; the text below carries the meaning.
        aria-hidden="true"
        viewBox="0 0 24 24"
        fill="none"
      >
        <circle
          className="opacity-25"
          cx="12"
          cy="12"
          r="10"
          stroke="currentColor"
          strokeWidth="4"
        />
        <path
          className="opacity-75"
          fill="currentColor"
          d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"
        />
      </svg>
      <span className="sr-only">{label}</span>
    </span>
  );
}
