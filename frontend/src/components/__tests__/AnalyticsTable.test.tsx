import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { AnalyticsTable } from '@/components/AnalyticsTable';
import { formatRelative } from '@/utils/format';
import type { TopLinkItem } from '@/types';

function item(overrides: Partial<TopLinkItem> = {}): TopLinkItem {
  return {
    short_code: 'aB3xY7z',
    short_url: 'http://localhost:8080/aB3xY7z',
    long_url: 'https://example.com/destination',
    clicks: 42,
    last_click_at: new Date(Date.now() - 60_000).toISOString(),
    created_at: '2026-07-20T08:00:00Z',
    ...overrides,
  };
}

describe('AnalyticsTable', () => {
  it('renders an explanatory empty state', () => {
    render(
      <AnalyticsTable
        items={[]}
        windowHours={24}
        totalClicks={0}
        generatedAt={new Date().toISOString()}
      />,
    );

    expect(screen.getByText(/no clicks recorded in the last 24 hours/i)).toBeInTheDocument();
    // An empty state must say what to do next, not just that there is nothing.
    expect(screen.getByText(/create a link and follow it/i)).toBeInTheDocument();
  });

  it('renders one row per link, in the order given', () => {
    render(
      <AnalyticsTable
        items={[
          item({ short_code: 'first', clicks: 100 }),
          item({ short_code: 'second', clicks: 50 }),
          item({ short_code: 'third', clicks: 1 }),
        ]}
        windowHours={24}
        totalClicks={151}
        generatedAt={new Date().toISOString()}
      />,
    );

    const rows = screen.getAllByRole('row');
    // 1 header row + 3 data rows
    expect(rows).toHaveLength(4);
    expect(within(rows[1]!).getByText('/first')).toBeInTheDocument();
    expect(within(rows[3]!).getByText('/third')).toBeInTheDocument();
  });

  it('is a semantic table with column headers and a caption', () => {
    render(
      <AnalyticsTable
        items={[item()]}
        windowHours={24}
        totalClicks={42}
        generatedAt={new Date().toISOString()}
      />,
    );

    // Real table semantics are what let a screen reader announce
    // "row 2, Clicks, 42" instead of an undifferentiated blob.
    expect(screen.getByRole('table')).toHaveAccessibleName(/most visited short links/i);
    expect(screen.getByRole('columnheader', { name: /clicks/i })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: /destination/i })).toBeInTheDocument();
  });

  it('formats the click count with locale separators', () => {
    render(
      <AnalyticsTable
        items={[item({ clicks: 1234567 })]}
        windowHours={24}
        totalClicks={1234567}
        generatedAt={new Date().toISOString()}
      />,
    );

    expect(screen.getAllByText((1234567).toLocaleString()).length).toBeGreaterThan(0);
  });

  it('shows a dash when a link has never been clicked in the window', () => {
    render(
      <AnalyticsTable
        items={[item({ last_click_at: null })]}
        windowHours={24}
        totalClicks={0}
        generatedAt={new Date().toISOString()}
      />,
    );

    expect(screen.getByText('—')).toBeInTheDocument();
  });

  it('exposes the full destination URL via a title attribute', () => {
    const longUrl = `https://example.com/${'x'.repeat(300)}`;
    render(
      <AnalyticsTable
        items={[item({ long_url: longUrl })]}
        windowHours={24}
        totalClicks={1}
        generatedAt={new Date().toISOString()}
      />,
    );

    // Truncated visually, complete on hover -- the column stays readable
    // without hiding information.
    expect(screen.getByTitle(longUrl)).toBeInTheDocument();
  });

  it('links to the short URL safely', () => {
    render(
      <AnalyticsTable
        items={[item()]}
        windowHours={24}
        totalClicks={42}
        generatedAt={new Date().toISOString()}
      />,
    );

    const link = screen.getByRole('link', { name: '/aB3xY7z' });
    expect(link).toHaveAttribute('href', 'http://localhost:8080/aB3xY7z');
    expect(link).toHaveAttribute('rel', expect.stringContaining('noopener'));
  });
});

describe('formatRelative', () => {
  it('formats recent timestamps in seconds', () => {
    const result = formatRelative(new Date(Date.now() - 5_000).toISOString());
    expect(result).toMatch(/second/i);
  });

  it('formats older timestamps in minutes and hours', () => {
    expect(formatRelative(new Date(Date.now() - 5 * 60_000).toISOString())).toMatch(/minute/i);
    expect(formatRelative(new Date(Date.now() - 3 * 3_600_000).toISOString())).toMatch(/hour/i);
  });

  it('returns a dash for an unparseable timestamp', () => {
    expect(formatRelative('not-a-date')).toBe('—');
  });
});
