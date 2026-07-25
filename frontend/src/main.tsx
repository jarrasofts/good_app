import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from '@/App';
import '@/index.css';

/**
 * Browser entry point.
 *
 * `StrictMode` is on in development only by virtue of what it does: it
 * double-invokes render and effects to surface impure components and missing
 * effect cleanups. It is a no-op in production builds, so there is no reason
 * ever to turn it off.
 */
const container = document.getElementById('root');

if (!container) {
  // A hard failure with a clear message beats React's opaque null error. This
  // only happens if index.html and this file disagree about the mount node.
  throw new Error('Root element #root not found in index.html');
}

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
