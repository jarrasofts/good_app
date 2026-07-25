import { createBrowserRouter, type RouteObject } from 'react-router-dom';
import { Layout } from '@/components/Layout';
import { HomePage } from '@/pages/HomePage';
import { AnalyticsPage } from '@/pages/AnalyticsPage';
import { NotFoundPage } from '@/pages/NotFoundPage';
import { ErrorBoundaryPage } from '@/pages/ErrorBoundaryPage';

/**
 * Route table.
 *
 * `Layout` is a *layout route* (no path of its own), so the header and footer
 * are mounted once and persist across navigations -- no flicker, and scroll
 * position and focus behave sensibly.
 *
 * `errorElement` catches render-time exceptions anywhere in the subtree. Without
 * it, a single component throwing produces a blank white page with the reason
 * visible only in the console.
 *
 * Only two real routes exist here on purpose. Anything matching a short code is
 * proxied to the backend by nginx before React ever loads, so `/abc123` is a
 * server-side 301 rather than a client-side route.
 *
 * Exported separately from `router` so tests can mount the same table with
 * `createMemoryRouter` and assert on real navigation. A `createBrowserRouter`
 * instance is bound to the live history and cannot be driven from a test.
 */
export const routes: RouteObject[] = [
  {
    path: '/',
    element: <Layout />,
    errorElement: <ErrorBoundaryPage />,
    children: [
      { index: true, element: <HomePage /> },
      { path: 'analytics', element: <AnalyticsPage /> },
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];

export const router = createBrowserRouter(routes);
