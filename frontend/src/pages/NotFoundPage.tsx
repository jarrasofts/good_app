import { Link } from 'react-router-dom';

/**
 * Client-side 404.
 *
 * Only reachable for SPA routes that do not exist. A path that *looks* like a
 * short code (`/abc123`) never reaches React at all: nginx proxies it straight
 * to the backend, which either redirects or returns its own 404. See the
 * location blocks in docker/nginx.conf.
 */
export function NotFoundPage() {
  return (
    <div className="mx-auto max-w-md text-center">
      <p className="text-6xl font-bold text-brand-600">404</p>
      <h1 className="mt-4 text-2xl font-bold tracking-tight">Page not found</h1>
      <p className="mt-2 text-slate-600 dark:text-slate-400">
        That page does not exist. If you followed a short link, it may have been removed or
        never existed.
      </p>
      <Link to="/" className="btn-primary mt-6">
        Create a short link
      </Link>
    </div>
  );
}
