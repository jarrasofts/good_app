import { AxiosError, AxiosHeaders } from 'axios';
import { describe, expect, it } from 'vitest';
import { normaliseError } from '@/api/client';
import { looksLikeValidUrl, validateAlias } from '@/api/links';

/**
 * These tests pin the error-normalisation contract.
 *
 * It is the layer that turns axios' internals ("Request failed with status code
 * 422") into something a user can act on, and it is very easy to break in a
 * refactor without any component test noticing.
 */

function axiosErrorWith(
  status: number,
  data: unknown,
  headers: Record<string, string> = {},
): AxiosError {
  const error = new AxiosError('Request failed');
  // `NonNullable<...>`, not `AxiosError['response']`: the latter includes
  // `undefined`, which `exactOptionalPropertyTypes` refuses to assign to an
  // optional property.
  error.response = {
    status,
    statusText: '',
    data,
    headers: new AxiosHeaders(headers),
    config: { headers: new AxiosHeaders() },
  } as NonNullable<AxiosError['response']>;
  return error;
}

describe('normaliseError', () => {
  it('extracts detail, code and request id from the API error envelope', () => {
    const result = normaliseError(
      axiosErrorWith(409, {
        detail: "Alias 'promo' is already taken.",
        code: 'alias_taken',
        request_id: 'req-123',
      }),
    );

    expect(result).toEqual({
      message: "Alias 'promo' is already taken.",
      code: 'alias_taken',
      status: 409,
      requestId: 'req-123',
    });
  });

  it('flattens field errors for direct form binding', () => {
    const result = normaliseError(
      axiosErrorWith(422, {
        detail: 'Request validation failed.',
        code: 'validation_error',
        request_id: 'req-1',
        errors: [
          { field: 'long_url', message: 'Input should be a valid URL', type: 'url_parsing' },
        ],
      }),
    );

    expect(result.fieldErrors).toEqual({ long_url: 'Input should be a valid URL' });
  });

  it('reads Retry-After from a 429', () => {
    const result = normaliseError(
      axiosErrorWith(
        429,
        { detail: 'Rate limit exceeded.', code: 'rate_limit_exceeded', request_id: null },
        { 'retry-after': '30' },
      ),
    );

    expect(result.retryAfterSeconds).toBe(30);
  });

  it('falls back to the response header for the request id', () => {
    const result = normaliseError(
      axiosErrorWith(500, undefined, { 'x-request-id': 'header-req-id' }),
    );

    expect(result.requestId).toBe('header-req-id');
  });

  it('produces a helpful message when the server sends no body', () => {
    expect(normaliseError(axiosErrorWith(401, undefined)).message).toMatch(/api key/i);
    expect(normaliseError(axiosErrorWith(503, undefined)).message).toMatch(/unavailable/i);
    expect(normaliseError(axiosErrorWith(500, undefined)).message).toMatch(/our side/i);
  });

  it('distinguishes a timeout from a network failure', () => {
    const timeout = new AxiosError('timeout of 15000ms exceeded', 'ECONNABORTED');
    expect(normaliseError(timeout)).toMatchObject({ code: 'timeout', status: null });

    const offline = new AxiosError('Network Error', 'ERR_NETWORK');
    expect(normaliseError(offline)).toMatchObject({ code: 'network_error', status: null });
  });

  it('handles a non-axios throwable', () => {
    expect(normaliseError(new Error('boom'))).toMatchObject({
      message: 'boom',
      code: 'unknown_error',
    });
    expect(normaliseError('a string')).toMatchObject({ code: 'unknown_error' });
  });
});

describe('looksLikeValidUrl', () => {
  it.each([
    'https://example.com',
    'http://example.com/path?query=1#hash',
    'https://sub.domain.example.co.uk/a/b',
    'https://xn--bcher-kva.example', // punycode / IDN
  ])('accepts %s', (url) => {
    expect(looksLikeValidUrl(url)).toBe(true);
  });

  it.each([
    '',
    '   ',
    'example.com', // no scheme
    'ftp://example.com',
    // The client-side check is UX only, but it should still not wave through
    // the schemes the server will reject.
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
  ])('rejects %s', (url) => {
    expect(looksLikeValidUrl(url)).toBe(false);
  });
});

describe('validateAlias', () => {
  it('accepts an empty alias (the field is optional)', () => {
    expect(validateAlias('')).toBeNull();
    expect(validateAlias('   ')).toBeNull();
  });

  it.each(['abc', 'summer-sale', 'Promo2026', 'a-b-c'])('accepts %s', (alias) => {
    expect(validateAlias(alias)).toBeNull();
  });

  it.each([
    ['ab', /at least 3/i],
    ['a'.repeat(20), /shorter than 20/i],
    ['has space', /letters, digits and hyphens/i],
    ['has_underscore', /letters, digits and hyphens/i],
    ['<script>', /letters, digits and hyphens/i],
    ['-leading', /start or end with a hyphen/i],
    ['trailing-', /start or end with a hyphen/i],
    ['double--hyphen', /consecutive hyphens/i],
  ])('rejects %s', (alias, expected) => {
    expect(validateAlias(alias)).toMatch(expected);
  });

  it('mirrors the backend rules, which remain authoritative', () => {
    // This test exists to document intent: client-side validation is a UX
    // affordance. The server re-validates every field with the same rules
    // (app/core/security.py::sanitize_alias), so a bypass here changes nothing.
    expect(validateAlias('api')).toBeNull(); // reserved words are a server concern
  });
});
