import { apiClient } from '@/api/client';
import type { CreateLinkRequest, LinkResponse } from '@/types';

/**
 * Link API calls.
 *
 * Thin by design: no state, no caching, no React. That makes each function
 * trivially mockable in component tests and reusable outside a component.
 */

/**
 * Create a short link.
 *
 * @param longUrl      Destination URL. Validated server-side; we do a cheap
 *                     client-side check first purely for responsiveness.
 * @param customAlias  Optional vanity alias. Omitted from the payload entirely
 *                     when blank -- the backend rejects an empty string.
 * @throws NormalisedApiError (see `src/api/client.ts`)
 */
export async function createLink(longUrl: string, customAlias?: string): Promise<LinkResponse> {
  const trimmedAlias = customAlias?.trim();

  const payload: CreateLinkRequest = {
    long_url: longUrl.trim(),
    ...(trimmedAlias ? { custom_alias: trimmedAlias } : {}),
  };

  const response = await apiClient.post<LinkResponse>('/api/links', payload);
  return response.data;
}

/**
 * Client-side URL sanity check.
 *
 * Deliberately permissive: the server is the authority, and a strict regex here
 * would reject valid URLs (IDN, unusual TLDs) and frustrate users. Its only job
 * is to catch obvious typos before a round trip.
 */
export function looksLikeValidUrl(value: string): boolean {
  const trimmed = value.trim();
  if (!trimmed) return false;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

/**
 * Mirrors the backend's alias rules so the user gets immediate feedback instead
 * of a 422. The server re-validates -- this is UX, never a security control.
 */
export function validateAlias(alias: string): string | null {
  const trimmed = alias.trim();
  if (!trimmed) return null;
  if (trimmed.length < 3) return 'Alias must be at least 3 characters.';
  if (trimmed.length >= 20) return 'Alias must be shorter than 20 characters.';
  if (!/^[a-zA-Z0-9-]+$/.test(trimmed)) {
    return 'Alias may only contain letters, digits and hyphens.';
  }
  if (trimmed.startsWith('-') || trimmed.endsWith('-')) {
    return 'Alias must not start or end with a hyphen.';
  }
  if (trimmed.includes('--')) return 'Alias must not contain consecutive hyphens.';
  return null;
}
