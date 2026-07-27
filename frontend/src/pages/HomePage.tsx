import { LinkForm } from '@/components/LinkForm';

/**
 * `/` -- create a short link.
 *
 * The page is deliberately thin: all behaviour lives in `LinkForm`, which keeps
 * the routing layer free of business logic and makes the form testable without
 * a router.
 */
export function HomePage() {
  return (
    <div className="mx-auto max-w-2xl space-y-8">
      {/* A plain <div>, not a <header>. `Layout` already provides the page's
          one `banner` landmark; a second <header> here creates a second banner
          region, so a screen-reader user navigating by landmark finds two
          "banner"s on one page and cannot tell which is the site header. */}
      <div className="text-center">
        <h1 className="text-3xl font-bold tracking-tight sm:text-4xl">Shorten any link</h1>
        <p className="mt-3 text-slate-600 dark:text-slate-400">
          Paste a URL, optionally pick a memorable alias, and share the result. Every click is
          counted.
        </p>
      </div>

      <LinkForm />

      <section
        aria-labelledby="how-it-works"
        className="rounded-xl bg-slate-100 p-6 text-sm dark:bg-slate-900/60"
      >
        <h2 id="how-it-works" className="font-semibold">
          How it works
        </h2>
        <ol className="mt-3 list-inside list-decimal space-y-1.5 text-slate-600 dark:text-slate-400">
          <li>The destination is validated and stored.</li>
          <li>
            A short code is generated (or your alias reserved) and written to the cache
            immediately, so the first click is already fast.
          </li>
          <li>
            Following the link returns a cached 301 and queues the click event — the redirect
            never waits on the analytics write.
          </li>
          <li>
            A background worker drains that queue and records each click in PostgreSQL. If it
            falls behind, redirects keep working — only the numbers lag.
          </li>
          <li>
            The dashboard aggregates those clicks on demand, behind an API key, and caches the
            result briefly so a refresh does not re-run the query.
          </li>
        </ol>
      </section>
    </div>
  );
}
