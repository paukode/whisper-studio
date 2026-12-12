import { fireEvent, render, screen } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { Toast } from './Toast';

describe('Toast', () => {
  it('shows its title and message, and repeats as a count', () => {
    render(
      <Toast id="t1" type="info" title="Build" message="plain toast" count={3} onClose={vi.fn()} />
    );
    const toast = screen.getByRole('alert');
    expect(toast).toHaveTextContent('Build');
    expect(toast).toHaveTextContent('plain toast');
    expect(toast).toHaveTextContent('\u00d73');
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('runs its action and closes', () => {
    const run = vi.fn();
    const onClose = vi.fn();
    render(
      <Toast id="t2" type="error" message="busy" count={1} action={{ label: 'Reset session', run }} onClose={onClose} />
    );
    fireEvent.click(screen.getByRole('button', { name: 'Reset session' }));
    expect(run).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledWith('t2');
  });
});
