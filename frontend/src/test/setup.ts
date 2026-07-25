import '@testing-library/jest-dom/vitest';
import { afterEach, vi } from 'vitest';
import { cleanup } from '@testing-library/react';

/**
 * Global test setup.
 *
 * Loaded by `vite.config.ts` -> `test.setupFiles`.
 */

// Unmount everything between tests. Without this, components from a previous
// test remain in the document and queries like `getByRole('button')` start
// failing with "found multiple elements" for reasons that look like magic.
afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
});

// jsdom implements neither of these, and both are used by the app.
if (!('randomUUID' in crypto)) {
  Object.defineProperty(crypto, 'randomUUID', {
    value: () => '00000000-0000-4000-8000-000000000000',
    configurable: true,
  });
}

// The clipboard API is not implemented in jsdom; CopyButton needs it.
Object.defineProperty(navigator, 'clipboard', {
  value: { writeText: vi.fn().mockResolvedValue(undefined) },
  configurable: true,
  writable: true,
});

// `matchMedia` is used indirectly by Tailwind's dark-mode media queries and by
// any component that checks `prefers-reduced-motion`.
Object.defineProperty(window, 'matchMedia', {
  writable: true,
  value: (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }),
});
