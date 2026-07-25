import { apiClient } from '@/api/client';
import type { AnalyticsResponse } from '@/types';

/**
 * Analytics API calls.
 *
 * The admin key is passed explicitly on each call rather than being injected by
 * a global interceptor. That is a deliberate choice: an interceptor would
 * attach the key to *every* request, including the public link-creation call,
 * needlessly widening where the secret travels.
 */

export interface FetchAnalyticsOptions {
  limit?: number;
  windowHours?: number;
  /** Lets a component cancel an in-flight request on unmount. */
  signal?: AbortSignal;
}

/**
 * Fetch the most-visited links.
 *
 * @throws NormalisedApiError -- a 401 means the stored key is wrong or expired
 *         and the caller should clear it and re-prompt.
 */
export async function fetchAnalytics(
  apiKey: string,
  options: FetchAnalyticsOptions = {},
): Promise<AnalyticsResponse> {
  const { limit = 10, windowHours = 24, signal } = options;

  const response = await apiClient.get<AnalyticsResponse>('/api/analytics', {
    headers: { 'X-API-Key': apiKey },
    params: { limit, window_hours: windowHours },
    ...(signal ? { signal } : {}),
  });

  return response.data;
}
