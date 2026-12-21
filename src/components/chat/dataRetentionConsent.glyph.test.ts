import { describe, expect, it } from 'vitest';
import { modelGlyph } from './dataRetentionConsent';

describe('modelGlyph', () => {
  it('builds the glyph from the label of the model that asks for consent', () => {
    expect(modelGlyph('Fable 5.2')).toBe('F5');
    expect(modelGlyph('Opus 5.6')).toBe('O5');
  });

  it('keeps the first letter when the label has no version', () => {
    expect(modelGlyph('mymodel')).toBe('M');
  });
});
