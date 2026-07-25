import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AnalyticsPage } from '@/pages/AnalyticsPage';
import { API_KEY_STORAGE_KEY } from '@/api/client';
import type { AnalyticsResponse, NormalisedApiError } from '@/types';

vi.mock('@/api/analytics', () => ({ fetchAnalytics: vi.fn() }));

const { fetchAnalytics } = await import('@/api/analytics');
const fetchAnalyticsMock = vi.mocked(fetchAnalytics);

const RESPONSE: AnalyticsResponse = {
  window_hours: 24,
  generated_at: '2026-07-25T12:00:00Z',
  total_clicks: 150,
  items: [
    {
      short_code: 'popular',
      short_url: 'http://localhost:8080/popular',
      long_url: 'https://example.com/popular',
      clicks: 100,
      last_click_at: '2026-07-25T11:59:00Z',
      created_at: '2026-07-20T08:00:00Z',
    },
    {
      short_code: 'quiet',
      short_url: 'http://localhost:8080/quiet',
      long_url: 'https://example.com/quiet',
      clicks: 50,
      last_click_at: '2026-07-25T11:00:00Z',
      created_at: '2026-07-21T08:00:00Z',
    },
  ],
};

function unauthorized(): NormalisedApiError {
  return {
    message: 'Invalid or missing API key.',
    code: 'unauthorized',
    status: 401,
    requestId: 'req-1',
  };
}

describe('AnalyticsPage', () => {
  beforeEach(() => {
    fetchAnalyticsMock.mockReset();
    window.sessionStorage.clear();
  });

  it('prompts for the API key when none is stored', () => {
    render(<AnalyticsPage />);

    expect(screen.getByRole('heading', { name: /admin access required/i })).toBeInTheDocument();
    expect(screen.getByLabelText(/admin api key/i)).toBeInTheDocument();
    // Nothing is fetched before we have a key.
    expect(fetchAnalyticsMock).not.toHaveBeenCalled();
  });

  it('masks the key by default and can reveal it', async () => {
    const user = userEvent.setup();
    render(<AnalyticsPage />);

    const input = screen.getByLabelText(/admin api key/i);
    expect(input).toHaveAttribute('type', 'password');

    await user.click(screen.getByRole('button', { name: /show/i }));
    expect(input).toHaveAttribute('type', 'text');
  });

  it('stores the key in sessionStorage and loads the table', async () => {
    const user = userEvent.setup();
    fetchAnalyticsMock.mockResolvedValue(RESPONSE);

    render(<AnalyticsPage />);
    await user.type(screen.getByLabelText(/admin api key/i), 'secret-key');
    await user.click(screen.getByRole('button', { name: /unlock analytics/i }));

    expect(await screen.findByRole('table')).toBeInTheDocument();
    expect(screen.getByText('/popular')).toBeInTheDocument();
    expect(fetchAnalyticsMock).toHaveBeenCalledWith('secret-key', expect.any(Object));
    // sessionStorage (not localStorage): cleared when the tab closes.
    expect(window.sessionStorage.getItem(API_KEY_STORAGE_KEY)).toBe('secret-key');
  });

  it('reuses a key already in sessionStorage', async () => {
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, 'stored-key');
    fetchAnalyticsMock.mockResolvedValue(RESPONSE);

    render(<AnalyticsPage />);

    await waitFor(() =>
      expect(fetchAnalyticsMock).toHaveBeenCalledWith('stored-key', expect.any(Object)),
    );
    expect(await screen.findByRole('table')).toBeInTheDocument();
  });

  it('sends the key in the X-API-Key header, never in the URL', async () => {
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, 'header-key');
    fetchAnalyticsMock.mockResolvedValue(RESPONSE);

    render(<AnalyticsPage />);

    await waitFor(() => expect(fetchAnalyticsMock).toHaveBeenCalled());
    // The API module owns the header; the page must pass the key as an
    // argument, not append it to a query string (query strings end up in
    // access logs and browser history).
    const [key] = fetchAnalyticsMock.mock.calls[0]!;
    expect(key).toBe('header-key');
  });

  it('clears a rejected key and re-prompts', async () => {
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, 'stale-key');
    fetchAnalyticsMock.mockRejectedValue(unauthorized());

    render(<AnalyticsPage />);

    expect(await screen.findByText(/that key was rejected/i)).toBeInTheDocument();
    // A rotated key must not leave the user stuck on an error page.
    expect(window.sessionStorage.getItem(API_KEY_STORAGE_KEY)).toBeNull();
  });

  it('shows a retryable error for a server failure', async () => {
    const user = userEvent.setup();
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, 'good-key');
    fetchAnalyticsMock.mockRejectedValue({
      message: 'Something went wrong on our side.',
      code: 'internal_error',
      status: 500,
      requestId: 'req-500',
    } satisfies NormalisedApiError);

    render(<AnalyticsPage />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/something went wrong/i);
    expect(alert).toHaveTextContent('req-500');

    fetchAnalyticsMock.mockResolvedValue(RESPONSE);
    await user.click(screen.getByRole('button', { name: /try again/i }));

    expect(await screen.findByRole('table')).toBeInTheDocument();
  });

  it('forgets the key on demand', async () => {
    const user = userEvent.setup();
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, 'good-key');
    fetchAnalyticsMock.mockResolvedValue(RESPONSE);

    render(<AnalyticsPage />);
    await screen.findByRole('table');

    await user.click(screen.getByRole('button', { name: /forget key/i }));

    expect(
      await screen.findByRole('heading', { name: /admin access required/i }),
    ).toBeInTheDocument();
    expect(window.sessionStorage.getItem(API_KEY_STORAGE_KEY)).toBeNull();
  });

  it('refreshes on demand', async () => {
    const user = userEvent.setup();
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, 'good-key');
    fetchAnalyticsMock.mockResolvedValue(RESPONSE);

    render(<AnalyticsPage />);
    await screen.findByRole('table');

    await user.click(screen.getByRole('button', { name: /^refresh$/i }));

    await waitFor(() => expect(fetchAnalyticsMock).toHaveBeenCalledTimes(2));
  });

  it('renders the empty state when there is no traffic', async () => {
    window.sessionStorage.setItem(API_KEY_STORAGE_KEY, 'good-key');
    fetchAnalyticsMock.mockResolvedValue({ ...RESPONSE, items: [], total_clicks: 0 });

    render(<AnalyticsPage />);

    expect(await screen.findByText(/no clicks recorded/i)).toBeInTheDocument();
  });
});
