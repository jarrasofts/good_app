/**
 * Formatting helpers.
 *
 * These live outside the component files on purpose. A module that exports both
 * a React component and a plain function breaks Vite's Fast Refresh (the whole
 * module is re-executed instead of the component being hot-swapped), which is
 * exactly what the `react-refresh/only-export-components` lint rule protects.
 */

/**
 * Human-readable relative time: "3 minutes ago", "in 2 hours".
 *
 * `Intl.RelativeTimeFormat` handles pluralisation and localisation for free; a
 * hand-rolled version gets "1 minutes ago" wrong in at least one language, and
 * every language other than English in several.
 *
 * @param isoTimestamp ISO-8601 timestamp. An unparseable value returns an
 *                     em dash rather than "Invalid Date".
 */
export function formatRelative(isoTimestamp: string): string {
  const then = new Date(isoTimestamp).getTime();
  if (Number.isNaN(then)) return '—';

  const deltaSeconds = Math.round((then - Date.now()) / 1000);
  const formatter = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' });

  // Walk up the units, dividing as we go, until the value fits.
  const divisions: Array<[number, Intl.RelativeTimeFormatUnit]> = [
    [60, 'second'],
    [60, 'minute'],
    [24, 'hour'],
    [7, 'day'],
  ];

  let value = deltaSeconds;
  for (const [amount, unit] of divisions) {
    if (Math.abs(value) < amount) return formatter.format(value, unit);
    value = Math.round(value / amount);
  }
  return formatter.format(value, 'week');
}

/**
 * Thousands separators using the viewer's locale.
 *
 * Extracted so every number in the UI is formatted identically — a table where
 * one column says "1,234" and another says "1234" looks broken.
 */
export function formatCount(value: number): string {
  return value.toLocaleString();
}
