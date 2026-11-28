/**
 * The Speakers dropdown must show the hint the recording actually uses.
 * Hiding the transcript unmounts the panel, while the recording controller
 * keeps sending the chosen count to the server, so a remounted panel that
 * fell back to "auto" showed a value the server was not using.
 */
import { afterEach, describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

import { TranscriptionPanel } from './TranscriptionPanel';
import { useRecordingStore } from '@/stores/recordingStore';

const SET_SPEAKERS_EVENT = 'whisper-set-speakers';

const speakersSelect = () => screen.getByLabelText('Number of speakers') as HTMLSelectElement;

afterEach(() => {
  useRecordingStore.setState({ speakerCount: 0 });
});

describe('transcript Speakers dropdown', () => {
  it('keeps the chosen count when the panel is hidden and shown again', () => {
    const first = render(<TranscriptionPanel />);
    fireEvent.change(speakersSelect(), { target: { value: '3' } });
    expect(speakersSelect().value).toBe('3');

    first.unmount();
    render(<TranscriptionPanel />);

    expect(speakersSelect().value).toBe('3');
  });

  it('shows the count the recording controller reads', () => {
    render(<TranscriptionPanel />);
    fireEvent.change(speakersSelect(), { target: { value: '4' } });
    expect(useRecordingStore.getState().speakerCount).toBe(4);
  });

  it('relays each change for a live recording socket', () => {
    const relayed: number[] = [];
    const onSet = (e: Event) => relayed.push((e as CustomEvent<{ count: number }>).detail.count);
    window.addEventListener(SET_SPEAKERS_EVENT, onSet);
    try {
      render(<TranscriptionPanel />);
      fireEvent.change(speakersSelect(), { target: { value: '2' } });
      fireEvent.change(speakersSelect(), { target: { value: '0' } });
    } finally {
      window.removeEventListener(SET_SPEAKERS_EVENT, onSet);
    }
    expect(relayed).toEqual([2, 0]);
  });
});
