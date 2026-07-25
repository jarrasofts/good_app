import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CopyButton } from '@/components/CopyButton';

/**
 * Copy-to-clipboard tests.
 *
 * The happy path is trivial; the branches that matter are the ones that only
 * happen on someone else's machine:
 *
 * - `navigator.clipboard` is undefined on insecure origins (plain http over a
 *   LAN), so the legacy `execCommand` fallback is the path a real user on an
 *   internal network actually takes.
 * - Clipboard access can be denied by permission policy, and the button must
 *   not claim success when nothing was copied.
 * - The "Copied" timer must be cleared on unmount, or it leaks one timer per
 *   click and React warns about setting state on an unmounted component.
 *
 * ORDERING NOTE: `userEvent.setup()` installs its own `navigator.clipboard`
 * stub, so every test sets the clipboard *after* calling it. Doing it the other
 * way round silently discards the stub and the assertions fail with a confusing
 * "0 calls".
 */

const originalClipboard = navigator.clipboard;

function setClipboard(value: unknown) {
  Object.defineProperty(navigator, 'clipboard', {
    value,
    configurable: true,
    writable: true,
  });
}

afterEach(() => {
  setClipboard(originalClipboard);
});

describe('CopyButton', () => {
  it('copies the value and confirms', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText });

    render(<CopyButton value="https://sho.rt/abc123" />);
    await user.click(screen.getByRole('button'));

    expect(writeText).toHaveBeenCalledWith('https://sho.rt/abc123');
    expect(await screen.findByText(/copied/i)).toBeInTheDocument();
  });

  it('names itself accessibly in both states', async () => {
    const user = userEvent.setup();
    setClipboard({ writeText: vi.fn().mockResolvedValue(undefined) });

    render(<CopyButton value="https://sho.rt/abc123" />);

    // The accessible name carries the state, so a screen-reader user gets the
    // same confirmation a sighted user does.
    expect(
      screen.getByRole('button', { name: /copy https:\/\/sho\.rt\/abc123 to clipboard/i }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button'));
    expect(
      await screen.findByRole('button', { name: /copied to clipboard/i }),
    ).toBeInTheDocument();
  });

  it('reverts to the idle state after the confirmation timeout', async () => {
    const user = userEvent.setup();
    setClipboard({ writeText: vi.fn().mockResolvedValue(undefined) });

    render(<CopyButton value="x" />);
    await user.click(screen.getByRole('button'));
    expect(await screen.findByText(/copied/i)).toBeInTheDocument();

    // Real timers rather than fake ones: `user-event` drives its own timer
    // patching and combining the two deadlocks. The component's window is 2s,
    // so a 3s ceiling is a genuine assertion rather than a sleep.
    await waitFor(() => expect(screen.queryByText(/copied/i)).not.toBeInTheDocument(), {
      timeout: 3000,
    });
  });

  it('falls back to execCommand on an insecure origin', async () => {
    const user = userEvent.setup();
    // `navigator.clipboard` simply does not exist outside a secure context.
    setClipboard(undefined);
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', {
      value: execCommand,
      configurable: true,
      writable: true,
    });

    render(<CopyButton value="https://sho.rt/fallback" />);
    await user.click(screen.getByRole('button'));

    expect(execCommand).toHaveBeenCalledWith('copy');
    expect(await screen.findByText(/copied/i)).toBeInTheDocument();
    // The temporary textarea must not be left behind in the DOM.
    expect(document.querySelector('textarea')).toBeNull();
  });

  it('does not claim success when the clipboard is denied', async () => {
    const user = userEvent.setup();
    setClipboard({ writeText: vi.fn().mockRejectedValue(new Error('denied by policy')) });

    render(<CopyButton value="x" />);
    await user.click(screen.getByRole('button'));

    // Nothing was copied, so the button must stay honest.
    await waitFor(() => expect(screen.queryByText(/copied/i)).not.toBeInTheDocument());
    expect(screen.getByRole('button', { name: /copy x to clipboard/i })).toBeInTheDocument();
  });

  it('clears its timer on unmount', async () => {
    const user = userEvent.setup();
    setClipboard({ writeText: vi.fn().mockResolvedValue(undefined) });
    const clearTimeoutSpy = vi.spyOn(globalThis, 'clearTimeout');

    const { unmount } = render(<CopyButton value="x" />);
    await user.click(screen.getByRole('button'));
    await screen.findByText(/copied/i);
    unmount();

    expect(clearTimeoutSpy).toHaveBeenCalled();
    clearTimeoutSpy.mockRestore();
  });

  it('accepts extra class names', () => {
    setClipboard({ writeText: vi.fn() });
    render(<CopyButton value="x" className="w-full" />);
    expect(screen.getByRole('button').className).toContain('w-full');
  });
});
