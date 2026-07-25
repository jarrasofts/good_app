import type { ReactNode } from 'react';
import { NavLink, Outlet } from 'react-router-dom';

/**
 * Application shell: header, navigation, footer.
 *
 * Rendered as a react-router layout route, so `<Outlet />` is where the active
 * page goes. Doing it this way (rather than wrapping each page) means the
 * header is never unmounted on navigation -- no flicker, and focus is preserved.
 */
export function Layout({ children }: { children?: ReactNode }) {
  return (
    <div className="flex min-h-full flex-col">
      {/* Skip link: the first thing a keyboard user hits. Without it they must
          tab through the whole nav on every page. Visible only when focused. */}
      <a
        href="#main"
        className="sr-only focus:not-sr-only focus:absolute focus:left-4 focus:top-4 focus:z-50
                   focus:rounded-lg focus:bg-brand-600 focus:px-4 focus:py-2 focus:text-white"
      >
        Skip to main content
      </a>

      <header className="border-b border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
        <div className="mx-auto flex max-w-5xl items-center justify-between gap-4 px-4 py-4 sm:px-6">
          <NavLink to="/" className="flex items-center gap-2 text-lg font-bold">
            <span aria-hidden="true">🔗</span>
            <span>Shortlink</span>
          </NavLink>

          <nav aria-label="Main" className="flex items-center gap-1">
            <NavItem to="/" label="Create" />
            <NavItem to="/analytics" label="Analytics" />
          </nav>
        </div>
      </header>

      <main id="main" className="mx-auto w-full max-w-5xl flex-1 px-4 py-8 sm:px-6">
        {children ?? <Outlet />}
      </main>

      <footer className="border-t border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
        <div className="mx-auto max-w-5xl px-4 py-4 text-xs text-slate-500 sm:px-6 dark:text-slate-400">
          Shortlink — a reference URL shortener. Links are public; do not shorten anything
          sensitive.
        </div>
      </footer>
    </div>
  );
}

function NavItem({ to, label }: { to: string; label: string }) {
  return (
    <NavLink
      to={to}
      // `end` so "/" is only active on the exact path, not on every route.
      end={to === '/'}
      className={({ isActive }) =>
        [
          'rounded-lg px-3 py-2 text-sm font-medium transition-colors',
          isActive
            ? 'bg-brand-50 text-brand-700 dark:bg-brand-900/40 dark:text-brand-200'
            : 'text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800',
        ].join(' ')
      }
      // NavLink sets aria-current="page" on the active link automatically,
      // which is what announces "current page" to assistive technology.
    >
      {label}
    </NavLink>
  );
}
