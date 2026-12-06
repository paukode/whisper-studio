/**
 * The summary row in the chat: a /compact run reads "Conversation
 * compacted"; the summary the app made after a long turn reads "Compacted in
 * the background" and shows how large that turn's prompt was.
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { CompactSummaryCard } from './CompactSummaryCard';

const SUMMARY = '[Context summary of earlier conversation]\nShort.';

describe('CompactSummaryCard', () => {
  it('names a background summary and the prompt size it came from', () => {
    render(
      <CompactSummaryCard
        summary={SUMMARY}
        info={{
          note: '',
          messages: 42,
          before_chars: 1_250_000,
          after_chars: 9_800,
          background: true,
          before_tokens: 312_000,
        }}
      />,
    );
    const line = screen.getByRole('button');
    expect(line.textContent).toContain('Compacted in the background');
    expect(line.textContent).toContain('312.0K tokens');
    expect(line.textContent).toContain('42 messages');
    expect(line.getAttribute('title')).toContain('summarized the conversation in the background');
  });

  it('keeps the /compact label, with no prompt size', () => {
    render(
      <CompactSummaryCard
        summary={SUMMARY}
        info={{ note: 'the MCP steps', messages: 12, before_chars: 48_200, after_chars: 900 }}
      />,
    );
    const line = screen.getByRole('button');
    expect(line.textContent).toContain('Conversation compacted');
    expect(line.textContent).toContain('Kept: the MCP steps');
    expect(line.textContent).toContain('48.2K to 900 chars');
    expect(line.textContent).not.toContain('tokens');
    expect(line.getAttribute('title')).toBeNull();
  });
});
