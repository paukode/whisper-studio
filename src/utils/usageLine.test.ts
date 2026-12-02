/**
 * The token line shows new and cached input apart. One "in" number summed the
 * whole prompt over every model call of a turn, the cached part included, and
 * read as if all of it was billed at the full input rate.
 */
import { describe, expect, it } from 'vitest';
import { sumUsage, usageHint, usageLine, usageParts } from './usageLine';

describe('usageLine', () => {
  it('shows new input, cached input and output apart', () => {
    const usage = { input_tokens: 118_400, output_tokens: 2012, cache_read_tokens: 118_000, cache_write_tokens: 396 };
    expect(usageLine(usage)).toBe('400 new in / 118,000 cached in / 2,012 out');
  });

  it('new and cached input add up to the whole prompt', () => {
    const usage = { input_tokens: 7_838_873, output_tokens: 95_657, cache_read_tokens: 6_812_004 };
    const [fresh, cached] = usageParts(usage, String).map((part) => parseInt(part, 10));
    expect(fresh + cached).toBe(usage.input_tokens);
  });

  it('shows a known cached part of zero as zero', () => {
    expect(usageLine({ input_tokens: 900, output_tokens: 40, cache_read_tokens: 0 }))
      .toBe('900 new in / 0 cached in / 40 out');
  });

  it('keeps the whole prompt as one number when the cached part was not recorded', () => {
    // A message saved before the split was recorded: no cached count is invented.
    const usage = { input_tokens: 7_838_873, output_tokens: 95_657 };
    expect(usageLine(usage)).toBe('7,838,873 in / 95,657 out');
    expect(usageHint(usage)).toContain('the cached part was not recorded');
  });

  it('names the part written to the cache in the hover text only when there is one', () => {
    const usage = { input_tokens: 1000, output_tokens: 10, cache_read_tokens: 600, cache_write_tokens: 300 };
    expect(usageHint(usage)).toContain('300 of them were written to the cache');
    expect(usageHint({ ...usage, cache_write_tokens: 0 })).not.toContain('written to the cache');
  });
});

describe('sumUsage', () => {
  const known = { input_tokens: 1000, output_tokens: 10, cache_read_tokens: 600, cache_write_tokens: 50 };

  it('adds the rows of a turn', () => {
    expect(sumUsage([{ _usage: known }, {}, { _usage: known }])).toEqual({
      input_tokens: 2000, output_tokens: 20, cache_read_tokens: 1200, cache_write_tokens: 100,
    });
  });

  it('drops the split when one row does not have it', () => {
    const total = sumUsage([{ _usage: known }, { _usage: { input_tokens: 500, output_tokens: 5 } }]);
    expect(total).toEqual({ input_tokens: 1500, output_tokens: 15 });
  });

  it('is undefined when no row has usage', () => {
    expect(sumUsage([{}, {}])).toBeUndefined();
  });
});
