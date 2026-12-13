import { describe, expect, it } from 'vitest';
import { formatSessionShortTime, formatSessionTime, newestMessageAt } from './sessionDates';

const NOW = new Date(2026, 11, 12, 15, 0, 0);
const at = (day: number, hour: number, month = 11, year = 2026) => new Date(year, month, day, hour, 0, 0).toISOString();
const time = (iso: string) => new Date(iso).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });

describe('formatSessionTime', () => {
  it('says Today and Yesterday, then the day of this year, then the full date', () => {
    expect(formatSessionTime(at(12, 9), NOW)).toBe(`Today ${time(at(12, 9))}`);
    expect(formatSessionTime(at(11, 9), NOW)).toBe(`Yesterday ${time(at(11, 9))}`);
    const dec9 = new Date(at(9, 9)).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
    expect(formatSessionTime(at(9, 9), NOW)).toBe(`${dec9}, ${time(at(9, 9))}`);
    const old = new Date(at(9, 9, 11, 2024)).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
    expect(formatSessionTime(at(9, 9, 11, 2024), NOW)).toBe(old);
  });

  it('gives nothing for no date', () => {
    expect(formatSessionTime('', NOW)).toBe('');
    expect(formatSessionTime(undefined, NOW)).toBe('');
    expect(formatSessionTime('soon', NOW)).toBe('');
  });
});

describe('formatSessionShortTime', () => {
  it('is the time today, Yesterday, then the day of this year, then the full date', () => {
    expect(formatSessionShortTime(at(12, 9), NOW)).toBe(time(at(12, 9)));
    expect(formatSessionShortTime(at(11, 9), NOW)).toBe('Yesterday');
    const dec9 = new Date(at(9, 9)).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
    expect(formatSessionShortTime(at(9, 9), NOW)).toBe(dec9);
    const old = new Date(at(9, 9, 11, 2024)).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
    expect(formatSessionShortTime(at(9, 9, 11, 2024), NOW)).toBe(old);
  });

  it('gives nothing for no date', () => {
    expect(formatSessionShortTime(undefined, NOW)).toBe('');
    expect(formatSessionShortTime('not a date', NOW)).toBe('');
  });
});

describe('newestMessageAt', () => {
  it('is the newest user or assistant message, by time', () => {
    expect(newestMessageAt([
      { role: 'user', timestamp: at(10, 9) },
      { role: 'assistant', timestamp: at(11, 9) },
      { role: 'user', timestamp: at(9, 9) },
      { role: 'cron_event', timestamp: at(12, 9) },
      { role: 'assistant', timestamp: '' },
    ])).toBe(at(11, 9));
  });

  it('is empty with no message', () => {
    expect(newestMessageAt([])).toBe('');
    expect(newestMessageAt([{ role: 'cron_event', timestamp: at(12, 9) }])).toBe('');
  });
});
