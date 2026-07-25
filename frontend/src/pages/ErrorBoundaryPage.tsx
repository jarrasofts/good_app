import { isRouteErrorResponse, useRouteError } from 'react-router-dom';

/**
 * Route-level error boundary.
 *
 * Shown when a component in the route subtree throws during render. Two rules:
 *
 * 1. Never render the raw error message to the user. It leaks internals and is
 *   meaningless to them. It goes to the console (and, in a real deployment, to
 *   an error tracker) instead.
 * 2. Always offer a way out. A dead end with no action is how a transient bug
 *   becomes a support ticket.
 */
export function ErrorBoundaryPage() {
  const error = useRouteError();

  // Developers get the detail; users get a calm message. `console.error` (not
  // `console.log`) so it survives the ESLint `no-console` rule and lands in an
  // error tracker's console breadcrumbs.
  console.error('Route error:', error);

  const status = isRouteErrorResponse(error) ? error.status : null;

  return (
    <div className="mx-auto max-w-md py-16 text-center">
      <h1 className="text-2xl font-bold tracking-tight">Something went wrong</h1>
      <p className="mt-2 text-slate-600 dark:text-slate-400">
        {status === 404
          ? 'That page does not exist.'
          : 'The page failed to load. Reloading usually fixes it.'}
      </p>
      <button
        type="button"
        className="btn-primary mt-6"
        onClick={() => window.location.assign('/')}
      >
        Back to safety
      </button>
    </div>
  );
}
