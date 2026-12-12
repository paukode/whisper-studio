import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/api/client', () => ({ get: vi.fn(), put: vi.fn(() => Promise.resolve({})) }));

import { pausedTurnSettings, turnModelSettings } from './turnSettings';
import { useSettingsStore } from '@/stores/settingsStore';
import type { ChatMessage, TurnModelSettings } from '@/types/chat';

/** A question card and a folder prompt as a saved session holds them: the
 *  row carries the settings of the turn that paused on it. */
function savedCards(question: TurnModelSettings, folder: TurnModelSettings): ChatMessage[] {
  return [
    { role: 'user', content: 'set it up', timestamp: 't0' },
    {
      role: 'assistant', content: 'Which DB?', timestamp: 't1',
      userQuestions: [{ question: 'Which DB?', options: ['sqlite', 'pg'], toolUseId: 'tu_q' }],
      turnSettings: question,
    },
    {
      role: 'assistant', content: '', timestamp: 't2',
      toolUse: [{ toolId: 'tu_f', toolName: 'ws_workspace_prompt', input: {}, status: 'complete' }],
      turnSettings: folder,
    },
  ];
}

describe('pausedTurnSettings', () => {
  beforeEach(() => {
    useSettingsStore.setState({
      models: [{ key: 'opus', name: 'Opus', effort_levels: ['low', 'max'], supports_ultracode: true }],
      selectedModel: 'opus',
      effortLevel: 'low',
      ultracode: false,
    });
  });

  it('returns the recorded Ultracode switch of the answered card, not the one the picker shows', () => {
    const withUltracode: TurnModelSettings = { model: 'opus', effort_level: 'max', ultracode: true };
    const without: TurnModelSettings = { model: 'opus', effort_level: 'max', ultracode: false };
    const messages = savedCards(withUltracode, without);

    // Picker: off. The question card's turn started with it on.
    expect(turnModelSettings(null).ultracode).toBe(false);
    expect(pausedTurnSettings(messages, ['tu_q'])).toEqual(withUltracode);

    // Picker: on. The folder prompt's turn started with it off.
    useSettingsStore.setState({ ultracode: true });
    expect(turnModelSettings(null).ultracode).toBe(true);
    expect(pausedTurnSettings(messages, ['tu_f'])).toEqual(without);
  });

  it('has no record for an id that belongs to no card', () => {
    const settings: TurnModelSettings = { model: 'opus', effort_level: 'max', ultracode: true };
    expect(pausedTurnSettings(savedCards(settings, settings), ['tu_other'])).toBeNull();
  });

  // A singular `userQuestion` row (a hand-built or foreign import keeps its
  // turnSettings): the card resumes on its saved settings, like the list form.
  it('finds the settings of a row with the singular question card', () => {
    const saved: TurnModelSettings = { model: 'opus', effort_level: 'max', ultracode: false };
    const messages: ChatMessage[] = [
      { role: 'user', content: 'set it up', timestamp: 't0' },
      {
        role: 'assistant', content: 'Which DB?', timestamp: 't1',
        userQuestion: { question: 'Which DB?', options: ['sqlite', 'pg'], toolUseId: 'tu_single' },
        turnSettings: saved,
      },
    ];
    expect(pausedTurnSettings(messages, ['tu_single'])).toEqual(saved);
  });
});
