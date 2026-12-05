import { describe, expect, it } from 'vitest';
import { buildDisplayQuestion } from './useChatStream';
import { SKILL_COMMAND_PLACEHOLDER } from '@/components/chat/composerMenus';

// Regression: a bare `/skill` send carries a synthetic anchor sentence as its
// payload (so the API message is non-empty and the model's call of the
// requested skill has something to anchor on), but the bubble must show only
// what the user typed.
describe('buildDisplayQuestion', () => {
  it('shows what the user typed and hides the placeholder payload of a bare skill command', () => {
    expect(buildDisplayQuestion(SKILL_COMMAND_PLACEHOLDER, { displayText: '/summarize' })).toBe('/summarize');
  });

  it('shows a skill named inside a sentence as it was typed', () => {
    expect(
      buildDisplayQuestion('use /meeting-notes on this', { displayText: 'use /meeting-notes on this' }),
    ).toBe('use /meeting-notes on this');
  });

  it('leaves plain messages untouched', () => {
    expect(buildDisplayQuestion('hello')).toBe('hello');
  });
});
