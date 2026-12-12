import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { LspStatusIndicator } from './LspStatusIndicator';

const REASON = 'Node.js was not found, and the TypeScript language server runs on it.';

describe('LspStatusIndicator', () => {
  it('names the reason a language server is not running', () => {
    render(<LspStatusIndicator status="error" language="typescript" failure={REASON} />);
    const pill = screen.getByRole('status', { name: /typescript language server: unavailable/ });
    expect(pill).toHaveAccessibleName(expect.stringContaining(REASON));
    expect(pill.getAttribute('title')).toContain(REASON);
  });

  it('stays a plain status while the server runs', () => {
    render(<LspStatusIndicator status="connected" language="python" failure={null} />);
    expect(screen.getByRole('status')).toHaveAccessibleName('python language server: connected');
  });
});
