import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { RouterProvider, createMemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { routes } from '@/router';

/**
 * Routing and app-shell tests.
 *
 * The route table is the one piece of the frontend whose failure is total: a
 * wrong path here is not a degraded feature, it is a blank page. It is also
 * exactly what breaks silently during a refactor, so it gets real assertions.
 *
 * `createMemoryRouter` mounts the *same* `routes` array the production
 * `createBrowserRouter` uses, so these tests cannot drift from what ships.
 *
 * NOTE ON WHAT IS NOT TESTED HERE
 * -------------------------------
 * There is deliberately no "click a NavLink and assert the page changed" test.
 * Under jsdom, `user-event`'s synthetic click does not drive a React Router
 * *data* router (`RouterProvider`) -- the router's location stays put and the
 * assertion fails for reasons that have nothing to do with this application.
 * Rather than paper over that with an arbitrary timeout, each route is mounted
 * directly (which proves the table) and the navigation links are asserted by
 * `href` (which proves the wiring). Real click-through belongs in an end-to-end
 * test against a browser, not here.
 */

// The analytics page fetches on mount once a key is present. Stubbed so these
// tests are about routing, not about the network.
vi.mock('@/api/analytics', () => ({ fetchAnalytics: vi.fn().mockResolvedValue(null) }));

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  return render(<RouterProvider router={router} />);
}

describe('route table', () => {
  it('renders the create-link page at /', () => {
    renderAt('/');

    expect(screen.getByRole('heading', { name: /shorten any link/i })).toBeInTheDocument();
    expect(screen.getByLabelText(/destination url/i)).toBeInTheDocument();
  });

  it('renders the analytics page at /analytics', () => {
    renderAt('/analytics');

    // No key stored, so the page shows its prompt rather than the table.
    expect(screen.getByRole('heading', { name: /admin access required/i })).toBeInTheDocument();
  });

  it('renders a 404 for an unknown client route', () => {
    renderAt('/no-such-page');

    expect(screen.getByRole('heading', { name: /page not found/i })).toBeInTheDocument();
    expect(screen.getByText('404')).toBeInTheDocument();
  });

  it('renders a 404 for a nested unknown route', () => {
    renderAt('/deeply/nested/nonsense');
    expect(screen.getByRole('heading', { name: /page not found/i })).toBeInTheDocument();
  });

  it('offers a way back from the 404 page', () => {
    renderAt('/broken');

    expect(screen.getByRole('link', { name: /create a short link/i })).toHaveAttribute(
      'href',
      '/',
    );
  });

  it('does not define a client route that could shadow a short code', () => {
    // `/abc123` must reach the backend, not React. nginx proxies short-code
    // shapes before the SPA loads; this asserts the client side agrees by
    // treating such a path as "not one of mine".
    renderAt('/aB3xY7z');
    expect(screen.getByRole('heading', { name: /page not found/i })).toBeInTheDocument();
  });
});

describe('Layout', () => {
  it('exposes the standard landmark regions', () => {
    renderAt('/');

    expect(screen.getByRole('banner')).toBeInTheDocument();
    expect(screen.getByRole('main')).toBeInTheDocument();
    expect(screen.getByRole('contentinfo')).toBeInTheDocument();
    expect(screen.getByRole('navigation', { name: /main/i })).toBeInTheDocument();
  });

  it('wires the navigation links to the right paths', () => {
    renderAt('/');

    expect(screen.getByRole('link', { name: /^create$/i })).toHaveAttribute('href', '/');
    expect(screen.getByRole('link', { name: /^analytics$/i })).toHaveAttribute(
      'href',
      '/analytics',
    );
  });

  it('marks the current page for assistive technology', () => {
    renderAt('/');
    expect(screen.getByRole('link', { name: /^create$/i })).toHaveAttribute(
      'aria-current',
      'page',
    );
    // `end` on the index link means it is only current on the exact path.
    expect(screen.getByRole('link', { name: /^analytics$/i })).not.toHaveAttribute(
      'aria-current',
    );
  });

  it('marks the analytics link current on /analytics', () => {
    renderAt('/analytics');

    expect(screen.getByRole('link', { name: /^analytics$/i })).toHaveAttribute(
      'aria-current',
      'page',
    );
    expect(screen.getByRole('link', { name: /^create$/i })).not.toHaveAttribute('aria-current');
  });

  it('provides a skip link as the first focusable element', async () => {
    const user = userEvent.setup();
    renderAt('/');

    // Without this, a keyboard user tabs through the whole nav on every page.
    await user.tab();
    expect(screen.getByRole('link', { name: /skip to main content/i })).toHaveFocus();
  });

  it('points the skip link at the main landmark', () => {
    renderAt('/');

    expect(screen.getByRole('link', { name: /skip to main content/i })).toHaveAttribute(
      'href',
      '#main',
    );
    expect(screen.getByRole('main')).toHaveAttribute('id', 'main');
  });

  it('warns that links are public', () => {
    renderAt('/');
    expect(screen.getByText(/do not shorten anything sensitive/i)).toBeInTheDocument();
  });
});
