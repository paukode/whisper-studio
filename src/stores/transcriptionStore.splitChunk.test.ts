/**
 * The server sends each sentence before its speaker is known and, when it
 * finds a handover inside one, sends `transcript_split`: that sentence's
 * chunk becomes one chunk per turn, and the segment splits where the
 * speaker changes. Sentences around it keep their text and labels.
 */
import { beforeEach, describe, expect, it } from 'vitest';
import { createTranscriptionStore } from './transcriptionStore';

describe('splitChunk', () => {
  let store: ReturnType<typeof createTranscriptionStore>;
  beforeEach(() => {
    store = createTranscriptionStore();
    const s = store.getState();
    s.addSegment({
      id: 'seg', speaker: 'Speaker 1', text: 'Hello all.', timestamp: 1, edited: false,
      chunks: [{ id: 0, start: 0 }],
    });
    s.appendSegmentText('seg', 'Right, my point. But wait.', 1);
    s.appendSegmentText('seg', 'Okay then.', 2);
  });

  it('cuts the sentence at the handover and splits the segment there', () => {
    store.getState().splitChunk(1, [
      { chunk_id: 1, text: 'Right, my point.', speaker: 'Speaker 1' },
      { chunk_id: 3, text: 'But wait.', speaker: 'Speaker 2' },
    ]);
    const segs = store.getState().segments;
    expect(segs.map((s) => [s.speaker, s.text])).toEqual([
      ['Speaker 1', 'Hello all. Right, my point.'],
      ['Speaker 2', 'But wait.'],
      ['Speaker 1', 'Okay then.'],
    ]);
    // The segment that keeps the original id is the first part.
    expect(segs[0].id).toBe('seg');
    expect(segs[1].chunks).toMatchObject([{ id: 3, start: 0 }]);
  });

  it('keeps one segment when every turn has the same speaker', () => {
    store.getState().splitChunk(1, [
      { chunk_id: 1, text: 'Right, my point.', speaker: 'Speaker 1' },
      { chunk_id: 3, text: 'But wait.', speaker: 'Speaker 1' },
    ]);
    const [seg] = store.getState().segments;
    expect(seg.text).toBe('Hello all. Right, my point. But wait. Okay then.');
    // Later chunks still start where their text starts.
    for (const c of seg.chunks ?? []) {
      const next = seg.chunks!.find((d) => d.start > c.start);
      const piece = seg.text.slice(c.start, next ? next.start - 1 : undefined);
      expect(['Hello all.', 'Right, my point.', 'But wait.', 'Okay then.']).toContain(piece);
    }
  });

  it('ignores a chunk that is no longer on screen', () => {
    const before = store.getState().segments;
    store.getState().splitChunk(99, [{ chunk_id: 99, text: 'x', speaker: 'Speaker 2' }]);
    expect(store.getState().segments).toEqual(before);
  });
});

describe('splitChunk after a manual correction', () => {
  it('a late split never replaces the corrected text of a one-chunk segment', () => {
    const store = createTranscriptionStore();
    const s = store.getState();
    s.addSegment({
      id: 'solo', speaker: 'Speaker 1', text: 'Good morning donna how are you.', timestamp: 1,
      edited: false, chunks: [{ id: 4, start: 0 }],
    });
    s.editSegmentText('solo', 'Good morning, Dana. How are you?');

    // The split the server computed for the sentence as it first heard it.
    store.getState().splitChunk(4, [
      { chunk_id: 4, text: 'Good morning donna', speaker: 'Speaker 1' },
      { chunk_id: 5, text: 'how are you.', speaker: 'Speaker 2' },
    ]);

    const segs = store.getState().segments;
    expect(segs.map((seg) => [seg.speaker, seg.text])).toEqual([
      ['Speaker 1', 'Good morning, Dana. How are you?'],
    ]);
    expect(segs[0].id).toBe('solo');
    expect(segs[0].edited).toBe(true);
  });

  it('a late split leaves every sentence of a corrected segment as written', () => {
    const store = createTranscriptionStore();
    const s = store.getState();
    s.addSegment({
      id: 'seg', speaker: 'Speaker 1', text: 'Hello all.', timestamp: 1, edited: false,
      chunks: [{ id: 0, start: 0 }],
    });
    s.appendSegmentText('seg', 'Right, my pint. But wait.', 1);
    s.appendSegmentText('seg', 'Okay then.', 2);
    const corrected = 'Hello, everybody. Right, that is my point, but wait. Okay then.';
    s.editSegmentText('seg', corrected);

    store.getState().splitChunk(1, [
      { chunk_id: 1, text: 'Right, my pint.', speaker: 'Speaker 1' },
      { chunk_id: 3, text: 'But wait.', speaker: 'Speaker 2' },
    ]);

    const text = store.getState().segments.map((seg) => seg.text).join(' ');
    expect(text).toBe(corrected);
    expect(text).not.toContain('pint');
  });

  it('a sentence that arrives after the correction still splits', () => {
    const store = createTranscriptionStore();
    const s = store.getState();
    s.addSegment({
      id: 'seg', speaker: 'Speaker 1', text: 'Helo all.', timestamp: 1, edited: false,
      chunks: [{ id: 0, start: 0 }],
    });
    s.editSegmentText('seg', 'Hello, all.');
    store.getState().appendSegmentText('seg', 'My point. But wait.', 1);

    store.getState().splitChunk(1, [
      { chunk_id: 1, text: 'My point.', speaker: 'Speaker 1' },
      { chunk_id: 2, text: 'But wait.', speaker: 'Speaker 2' },
    ]);

    expect(store.getState().segments.map((seg) => [seg.speaker, seg.text])).toEqual([
      ['Speaker 1', 'Hello, all. My point.'],
      ['Speaker 2', 'But wait.'],
    ]);
  });
});

describe('late speaker labels after a manual correction', () => {
  /** Two chunks merged into one row, then corrected to "Wednesday". The old
   *  offset of chunk 1 (3) falls inside the corrected word. */
  function mergedAndEdited() {
    const store = createTranscriptionStore();
    const s = store.getState();
    s.addSegment({
      id: 'seg', speaker: 'Speaker 1', text: 'OK', timestamp: 1, edited: false,
      chunks: [{ id: 0, start: 0 }],
    });
    s.appendSegmentText('seg', 'Tuesday then', 1);
    store.getState().editSegmentText('seg', 'Wednesday');
    return store;
  }
  const rows = (store: ReturnType<typeof createTranscriptionStore>) =>
    store.getState().segments.map((seg) => [seg.speaker, seg.text]);

  it('a different opening speaker for the second old chunk keeps the edit in one row', () => {
    const store = mergedAndEdited();
    store.getState().splitChunk(1, [
      { chunk_id: 1, text: 'Tuesday', speaker: 'Speaker 2' },
      { chunk_id: 7, text: 'then', speaker: 'Speaker 1' },
    ]);
    expect(rows(store)).toEqual([['Speaker 1', 'Wednesday']]);
    expect(store.getState().segments[0].id).toBe('seg');
  });

  it('a plain speaker correction for one old chunk does not slice the edit', () => {
    const store = mergedAndEdited();
    store.getState().applySpeakerUpdates([{ chunk_id: 1, speaker: 'Speaker 2' }]);
    expect(rows(store)).toEqual([['Speaker 1', 'Wednesday']]);
  });

  it('relabels the edit when every old chunk moves to the same speaker', () => {
    const store = mergedAndEdited();
    store.getState().applySpeakerUpdates([
      { chunk_id: 0, speaker: 'Speaker 2' },
      { chunk_id: 1, speaker: 'Speaker 2' },
    ]);
    expect(rows(store)).toEqual([['Speaker 2', 'Wednesday']]);
  });

  it('a chunk appended after the edit still splits at its own boundary', () => {
    const store = mergedAndEdited();
    store.getState().appendSegmentText('seg', 'See you there.', 2);
    store.getState().applySpeakerUpdates([
      { chunk_id: 1, speaker: 'Speaker 2' },
      { chunk_id: 2, speaker: 'Speaker 3' },
    ]);
    expect(rows(store)).toEqual([
      ['Speaker 1', 'Wednesday'],
      ['Speaker 3', 'See you there.'],
    ]);
    // The appended chunk splits again on a later turn change.
    store.getState().splitChunk(2, [
      { chunk_id: 2, text: 'See you', speaker: 'Speaker 3' },
      { chunk_id: 8, text: 'there.', speaker: 'Speaker 4' },
    ]);
    expect(rows(store)).toEqual([
      ['Speaker 1', 'Wednesday'],
      ['Speaker 3', 'See you'],
      ['Speaker 4', 'there.'],
    ]);
  });
});
