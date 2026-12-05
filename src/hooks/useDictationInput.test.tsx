/**
 * The dictation socket's empty interim withdraws the live draft: the server
 * sends it when an utterance Parakeet drafted closes without a final (the VAD
 * discarded it). Ignored, the phantom words stayed in the composer.
 * Dictated text and a fresh recording move the composer's caret to the end.
 */
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fakeComposer } from '@/test/composer';

const mic = vi.hoisted(() => ({
  onTranscript: null as ((text: string, isFinal: boolean) => void) | null,
  isRecording: true,
}));
vi.mock('@/hooks/useChatInputMic', () => ({
  useChatInputMic: (opts: { onTranscript: (text: string, isFinal: boolean) => void }) => {
    mic.onTranscript = opts.onTranscript;
    return {
      isRecording: mic.isRecording,
      isConnecting: false,
      error: null,
      start: vi.fn(),
      stop: vi.fn(),
      toggle: vi.fn(),
    };
  },
}));

import { useDictationInput } from './useDictationInput';

function setup(initial: string, opts: { paragraphAtEnd?: boolean } = {}) {
  let text = initial;
  const setText = vi.fn((v: string) => {
    text = v;
  });
  const composer = fakeComposer(initial);
  composer.paragraphAtEnd = opts.paragraphAtEnd ?? true;
  const caretToEnd = vi.spyOn(composer, 'caretToEnd');
  const focusEnd = vi.spyOn(composer, 'focusEnd');
  const hook = renderHook(() => useDictationInput({ text, setText, composerRef: { current: composer }, sessionId: 's1' }));
  hook.result.current.inputTextRef.current = initial;
  return { current: () => text, caretToEnd, focusEnd, hook };
}

beforeEach(() => {
  mic.onTranscript = null;
  mic.isRecording = true;
  // Run the caret move at once, not on the next frame.
  vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb) => {
    cb(0);
    return 0;
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('dictation draft withdrawal', () => {
  it('puts back the text the withdrawn draft was building on', () => {
    const composer = setup('Draft so far');
    act(() => mic.onTranscript!('um', false));
    expect(composer.current()).toContain('um');
    act(() => mic.onTranscript!('', false));
    expect(composer.current()).toBe('Draft so far');
  });

  it('keeps a settled sentence and drafts the next one on top of it', () => {
    const composer = setup('');
    act(() => mic.onTranscript!('hello there', true));
    const settled = composer.current();
    act(() => mic.onTranscript!('um', false));
    act(() => mic.onTranscript!('', false));
    expect(composer.current()).toBe(settled);
    act(() => mic.onTranscript!('and more', false));
    expect(composer.current()).toContain('and more');
  });

  it('ignores an empty interim when no draft is showing', () => {
    const composer = setup('typed');
    act(() => mic.onTranscript!('', false));
    expect(composer.current()).toBe('typed');
    expect(composer.caretToEnd).not.toHaveBeenCalled();
  });
});

describe('dictation and the composer caret', () => {
  it('moves the caret to the end after dictated text lands', () => {
    const composer = setup('');
    act(() => mic.onTranscript!('hello', false));
    expect(composer.caretToEnd).toHaveBeenCalledTimes(1);
    act(() => mic.onTranscript!('hello there', true));
    expect(composer.caretToEnd).toHaveBeenCalledTimes(2);
  });

  it('focuses the composer at its end when a recording starts, not when it stops', () => {
    mic.isRecording = false;
    const starting = setup('typed');
    act(() => starting.hook.result.current.handleMicClick());
    expect(starting.focusEnd).toHaveBeenCalledTimes(1);

    mic.isRecording = true;
    const stopping = setup('typed');
    act(() => stopping.hook.result.current.handleMicClick());
    expect(stopping.focusEnd).not.toHaveBeenCalled();
  });
});

describe('dictation after a block', () => {
  it('starts the spoken sentence in a paragraph of its own after a code block', () => {
    const composer = setup('```\ncode\n```', { paragraphAtEnd: false });
    act(() => mic.onTranscript!('hello world', false));
    expect(composer.current()).toBe('```\ncode\n```\n\nhello world');
    act(() => mic.onTranscript!('hello world.', true));
    expect(composer.current()).toBe('```\ncode\n```\n\nhello world.');
  });

  it('puts back the block alone when the draft is withdrawn', () => {
    const composer = setup('- item', { paragraphAtEnd: false });
    act(() => mic.onTranscript!('um', false));
    act(() => mic.onTranscript!('', false));
    expect(composer.current()).toBe('- item');
  });

  it('continues a plain paragraph on the same line', () => {
    const composer = setup('Draft', { paragraphAtEnd: true });
    act(() => mic.onTranscript!('more', true));
    expect(composer.current()).toBe('Draft more');
  });
});
