import { formatCount, formatRelative } from '@/utils/format';
import type { TopLinkItem } from '@/types';

interface AnalyticsTableProps {
  items: TopLinkItem[];
  windowHours: number;
  totalClicks: number;
  generatedAt: string;
}

/**
 * The "most visited links" table.
 *
 * Accessibility notes, since data tables are where it is most often got wrong:
 *
 * - A real `<table>` with `<th scope="col">`, not a grid of `<div>`s. Screen
 *   readers can then announce "row 3, Clicks, 512" instead of a wall of text.
 * - A `<caption>` gives the table a name and states the reporting window, which
 *   is the context a sighted user gets from the surrounding page.
 * - Numeric columns are right-aligned and use tabular figures so digits line up.
 */
export function AnalyticsTable({
  items,
  windowHours,
  totalClicks,
  generatedAt,
}: AnalyticsTableProps) {
  if (items.length === 0) {
    return (
      <div className="card text-center">
        <p className="text-sm font-medium text-slate-700 dark:text-slate-300">
          No clicks recorded in the last {windowHours} hours.
        </p>
        <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
          Create a link and follow it — analytics are processed asynchronously and appear within
          a few seconds.
        </p>
      </div>
    );
  }

  return (
    <div className="card overflow-hidden p-0">
      <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-slate-200 px-6 py-4 dark:border-slate-800">
        <h2 className="text-sm font-semibold">Top links</h2>
        <p className="text-xs text-slate-500 dark:text-slate-400">
          {formatCount(totalClicks)} click{totalClicks === 1 ? '' : 's'} in the last{' '}
          {windowHours}h · generated {new Date(generatedAt).toLocaleTimeString()}
        </p>
      </div>

      {/* Horizontal scroll rather than squashing columns on a phone. */}
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <caption className="sr-only">
            Most visited short links in the last {windowHours} hours, ordered by click count.
          </caption>
          <thead className="bg-slate-50 text-xs uppercase tracking-wide text-slate-500 dark:bg-slate-800/60 dark:text-slate-400">
            <tr>
              <th scope="col" className="px-6 py-3 font-medium">
                Short code
              </th>
              <th scope="col" className="px-6 py-3 font-medium">
                Destination
              </th>
              <th scope="col" className="px-6 py-3 text-right font-medium">
                Clicks
              </th>
              <th scope="col" className="px-6 py-3 font-medium">
                Last click
              </th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
            {items.map((item) => (
              <tr
                key={item.short_code}
                className="hover:bg-slate-50 dark:hover:bg-slate-800/40"
              >
                <th scope="row" className="px-6 py-3 font-normal">
                  <a
                    href={item.short_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="font-mono text-brand-700 hover:underline dark:text-brand-300"
                  >
                    /{item.short_code}
                  </a>
                </th>
                <td className="px-6 py-3 text-slate-600 dark:text-slate-400">
                  {/* `title` gives the full URL on hover without widening the
                      column; the visible text is truncated by CSS. */}
                  <span className="truncate-url" title={item.long_url}>
                    {item.long_url}
                  </span>
                </td>
                <td className="px-6 py-3 text-right font-semibold tabular-nums">
                  {formatCount(item.clicks)}
                </td>
                <td className="px-6 py-3 text-slate-600 dark:text-slate-400">
                  {item.last_click_at ? (
                    <time dateTime={item.last_click_at}>
                      {formatRelative(item.last_click_at)}
                    </time>
                  ) : (
                    '—'
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
