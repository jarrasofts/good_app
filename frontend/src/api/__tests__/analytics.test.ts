import { describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/api/client';
import { fetchAnalytics } from '@/api/analytics';
import type { AnalyticsResponse } from '@/types';

/**
 * Analytics client tests.
 *
 * The security-relevant assertion here is *where the key travels*: in a header,
 * never in the query string. A key in a URL ends up in the browser history, in
 * nginx access logs, and in the `Referer` header of any outbound link — three
 * places nobody audits.
 */

const RESPONSE: AnalyticsResponse = {
  window_hours: 24,
  generated_at: '2026-07-25T12:00:00Z',
  total_clicks: 5,
  items: [],
};

describe('fetchAnalytics', () => {
  it('sends the key in the X-API-Key header, never in the URL', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: RESPONSE });

    await fetchAnalytics('secret-key');

    const [url, config] = get.mock.calls[0]!;
    expect(url).toBe('/api/analytics');
    expect(url).not.toContain('secret-key');
    expect(config?.headers).toMatchObject({ 'X-API-Key': 'secret-key' });
    expect(JSON.stringify(config?.params)).not.toContain('secret-key');
  });

  it('applies the documented defaults', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: RESPONSE });

    await fetchAnalytics('key');

    // Top 10 over 24 hours -- the product spec's defaults.
    expect(get.mock.calls[0]![1]?.params).toEqual({ limit: 10, window_hours: 24 });
  });

  it('passes through overrides', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: RESPONSE });

    await fetchAnalytics('key', { limit: 50, windowHours: 1 });

    expect(get.mock.calls[0]![1]?.params).toEqual({ limit: 50, window_hours: 1 });
  });

  it('forwards an abort signal so a component can cancel on unmount', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: RESPONSE });
    const controller = new AbortController();

    await fetchAnalytics('key', { signal: controller.signal });

    expect(get.mock.calls[0]![1]?.signal).toBe(controller.signal);
  });

  it('omits the signal key entirely when none is given', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: RESPONSE });

    await fetchAnalytics('key');

    // `exactOptionalPropertyTypes` distinguishes "absent" from "explicitly
    // undefined"; axios treats an explicit `signal: undefined` differently.
    expect('signal' in (get.mock.calls[0]![1] ?? {})).toBe(false);
  });

  it('returns the response body unwrapped', async () => {
    vi.spyOn(apiClient, 'get').mockResolvedValue({ data: RESPONSE });

    await expect(fetchAnalytics('key')).resolves.toEqual(RESPONSE);
  });

  it('propagates the normalised error from the interceptor', async () => {
    vi.spyOn(apiClient, 'get').mockRejectedValue({
      message: 'Invalid or missing API key.',
      code: 'unauthorized',
      status: 401,
      requestId: 'req-1',
    });

    await expect(fetchAnalytics('bad')).rejects.toMatchObject({
      code: 'unauthorized',
      status: 401,
    });
  });
});
