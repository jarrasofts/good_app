import { RouterProvider } from 'react-router-dom';
import { router } from '@/router';

/**
 * Application root.
 *
 * Nothing but the router provider lives here. Keeping `App` empty of logic
 * means the router configuration can be imported directly by tests, and any
 * future providers (a query client, a theme context, an error tracker) have one
 * obvious place to go.
 */
export function App() {
  return <RouterProvider router={router} />;
}

export default App;
