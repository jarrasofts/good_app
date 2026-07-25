import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { LinkForm } from '@/components/LinkForm';
import type * as LinksModule from '@/api/links';
import type { LinkResponse, NormalisedApiError } from '@/types';

/**
 * The API module is mocked rather than the network.
 *
 * Mocking at the module boundary keeps these tests about *component behaviour*
 * (validation, loading state, error rendering) and leaves HTTP concerns to
 * `client.test.ts`. It also means a change to the axios setup cannot silently
 * break twenty component tests.
 */
vi.mock('@/api/links', async (importOriginal) => {
  // `importOriginal` rather than an `import()` type annotation: it is inferred,
  // so it satisfies `consistent-type-imports` without a disable comment.
  const actual = await importOriginal<typeof LinksModule>();
  return {
    ...actual, // keep the real validators -- they are part of what we test
    createLink: vi.fn(),
  };
});

const { createLink } = await import('@/api/links');
const createLinkMock = vi.mocked(createLink);

const SAMPLE_LINK: LinkResponse = {
  short_code: 'aB3xY7z',
  short_url: 'http://localhost:8080/aB3xY7z',
  long_url: 'https://example.com/destination',
  is_custom: false,
  created_at: '2026-07-25T10:15:00Z',
  expires_at: null,
};

describe('LinkForm', () => {
  beforeEach(() => {
    createLinkMock.mockReset();
  });

  it('renders the form fields', () => {
    render(<LinkForm />);

    expect(screen.getByLabelText(/destination url/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/custom alias/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /shorten url/i })).toBeEnabled();
  });

  it('creates a link and shows the result with a copy button', async () => {
    const user = userEvent.setup();
    createLinkMock.mockResolvedValue(SAMPLE_LINK);

    render(<LinkForm />);
    await user.type(
      screen.getByLabelText(/destination url/i),
      'https://example.com/destination',
    );
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    expect(await screen.findByTestId('short-url')).toHaveTextContent(SAMPLE_LINK.short_url);
    expect(screen.getByRole('button', { name: /copy/i })).toBeInTheDocument();
    expect(createLinkMock).toHaveBeenCalledWith('https://example.com/destination', '');
  });

  it('passes a custom alias through', async () => {
    const user = userEvent.setup();
    createLinkMock.mockResolvedValue({ ...SAMPLE_LINK, short_code: 'promo', is_custom: true });

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'https://example.com/x');
    await user.type(screen.getByLabelText(/custom alias/i), 'promo-2026');
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    await waitFor(() =>
      expect(createLinkMock).toHaveBeenCalledWith('https://example.com/x', 'promo-2026'),
    );
  });

  it('rejects a malformed URL before calling the API', async () => {
    const user = userEvent.setup();

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'not a url');
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    expect(await screen.findByText(/enter a full url/i)).toBeInTheDocument();
    // The point of client-side validation: no wasted round trip.
    expect(createLinkMock).not.toHaveBeenCalled();
  });

  it('requires a URL', async () => {
    const user = userEvent.setup();

    render(<LinkForm />);
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    expect(await screen.findByText(/enter a url to shorten/i)).toBeInTheDocument();
    expect(createLinkMock).not.toHaveBeenCalled();
  });

  it.each([
    ['ab', /at least 3 characters/i],
    ['has space', /letters, digits and hyphens/i],
    ['-leading', /start or end with a hyphen/i],
    ['double--hyphen', /consecutive hyphens/i],
  ])('rejects the invalid alias %s', async (alias, expectedMessage) => {
    const user = userEvent.setup();

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'https://example.com/x');
    await user.type(screen.getByLabelText(/custom alias/i), alias);
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    expect(await screen.findByText(expectedMessage)).toBeInTheDocument();
    expect(createLinkMock).not.toHaveBeenCalled();
  });

  it('marks invalid fields for assistive technology', async () => {
    const user = userEvent.setup();

    render(<LinkForm />);
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    const input = screen.getByLabelText(/destination url/i);
    await waitFor(() => expect(input).toHaveAttribute('aria-invalid', 'true'));
    expect(input).toHaveAccessibleDescription(/enter a url to shorten/i);
  });

  it('shows a loading state and disables the form while submitting', async () => {
    const user = userEvent.setup();
    let resolve: (value: LinkResponse) => void = () => {};
    createLinkMock.mockReturnValue(
      new Promise<LinkResponse>((r) => {
        resolve = r;
      }),
    );

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'https://example.com/slow');
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    expect(await screen.findByRole('button', { name: /shortening/i })).toBeDisabled();
    expect(screen.getByLabelText(/destination url/i)).toBeDisabled();

    resolve(SAMPLE_LINK);
    expect(await screen.findByTestId('short-url')).toBeInTheDocument();
  });

  it('renders a server error, including the request id', async () => {
    const user = userEvent.setup();
    const apiError: NormalisedApiError = {
      message: "Alias 'promo' is already taken.",
      code: 'alias_taken',
      status: 409,
      requestId: 'req-abc-123',
    };
    createLinkMock.mockRejectedValue(apiError);

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'https://example.com/x');
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/already taken/i);
    // The correlation id is what makes a bug report actionable.
    expect(alert).toHaveTextContent('req-abc-123');
  });

  it('surfaces the Retry-After hint on a rate-limit error', async () => {
    const user = userEvent.setup();
    createLinkMock.mockRejectedValue({
      message: 'Rate limit exceeded. Please retry later.',
      code: 'rate_limit_exceeded',
      status: 429,
      requestId: null,
      retryAfterSeconds: 42,
    } satisfies NormalisedApiError);

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'https://example.com/x');
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    expect(await screen.findByText(/try again in 42 seconds/i)).toBeInTheDocument();
  });

  it('dismisses an error banner', async () => {
    const user = userEvent.setup();
    createLinkMock.mockRejectedValue({
      message: 'Boom',
      code: 'internal_error',
      status: 500,
      requestId: null,
    } satisfies NormalisedApiError);

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'https://example.com/x');
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    await screen.findByRole('alert');
    await user.click(screen.getByRole('button', { name: /dismiss error/i }));

    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
  });

  it('opens the short link safely in a new tab', async () => {
    const user = userEvent.setup();
    createLinkMock.mockResolvedValue(SAMPLE_LINK);

    render(<LinkForm />);
    await user.type(screen.getByLabelText(/destination url/i), 'https://example.com/x');
    await user.click(screen.getByRole('button', { name: /shorten url/i }));

    const link = await screen.findByTestId('short-url');
    // `noopener` prevents the opened page from controlling this tab.
    expect(link).toHaveAttribute('rel', expect.stringContaining('noopener'));
    expect(link).toHaveAttribute('target', '_blank');
  });
});
