import { describe, expect, it } from 'vitest';
import { turnDowngradeMessage } from './turnDowngrade';

const BASE = {
  requested_model: 'opus5.5',
  effective_model: 'opus5.5',
  requested_effort: 'high',
  effective_effort: 'high',
  model_changed: false,
  effort_changed: false,
  reason: '',
};

describe('turnDowngradeMessage', () => {
  it('names each change the frame reports, and only those', () => {
    const all = turnDowngradeMessage({
      ...BASE,
      effective_model: 'haiku',
      effective_effort: 'none',
      model_changed: true,
      effort_changed: true,
      ultracode_dropped: true,
      reason: 'model fallback',
    });
    expect(all).toBe('model opus5.5 → haiku, effort high → none, Ultracode off (model fallback).');

    const onlyUltracode = turnDowngradeMessage({ ...BASE, ultracode_dropped: true, reason: 'model fallback' });
    expect(onlyUltracode).toBe('Ultracode off (model fallback).');
  });

  it('stays a sentence when the server gives no reason', () => {
    expect(turnDowngradeMessage({ ...BASE, ultracode_dropped: true })).toBe('Ultracode off.');
  });

  it('says nothing about Ultracode when the flag is false or absent', () => {
    const changed = { ...BASE, effective_effort: 'medium', effort_changed: true, reason: 'r' };
    expect(turnDowngradeMessage(changed)).not.toContain('Ultracode');
    expect(turnDowngradeMessage({ ...changed, ultracode_dropped: false })).not.toContain('Ultracode');
  });
});
