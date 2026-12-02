import type { MessageUsage } from '@/types/chat';

/**
 * The token line of a turn: what was sent to the model and what came back.
 *
 * The prompt is sent again on every model call of a turn, and most of it is
 * read from the prompt cache at a reduced rate. One "in" number mixes the two
 * and reads as if all of it was billed at the full input rate. So the line
 * has three numbers when the cached part is known:
 *
 *   new in     prompt tokens the provider did not read from the cache. They
 *              are billed at the full input rate (the part written to the
 *              cache is billed above it).
 *   cached in  prompt tokens read from the cache.
 *   out        tokens the model wrote.
 *
 * A message saved before the cached part was recorded has only the whole
 * prompt: its line stays "N in / M out". A cached count is never invented.
 */

const exact = (n: number): string => n.toLocaleString();

/** The parts of the line, in order. */
export function usageParts(usage: MessageUsage, format: (n: number) => string = exact): string[] {
  const { input_tokens: prompt, output_tokens: output, cache_read_tokens: cached } = usage;
  if (cached === undefined) {
    return [`${format(prompt)} in`, `${format(output)} out`];
  }
  return [
    `${format(Math.max(0, prompt - cached))} new in`,
    `${format(cached)} cached in`,
    `${format(output)} out`,
  ];
}

/** The line as the exports write it: "1,200 new in / 118,000 cached in / 2,012 out". */
export const usageLine = (usage: MessageUsage): string => usageParts(usage).join(' / ');

/** The same three numbers in words, for a hover text. */
export function usageHint(usage: MessageUsage): string {
  const { input_tokens: prompt, output_tokens: output, cache_read_tokens: cached } = usage;
  if (cached === undefined) {
    return (
      `${exact(prompt)} prompt tokens in (tokens read from the cache included: ` +
      `the cached part was not recorded), ${exact(output)} out`
    );
  }
  const written = usage.cache_write_tokens ?? 0;
  return (
    `New in: ${exact(Math.max(0, prompt - cached))} prompt tokens billed at the full input rate` +
    (written > 0 ? ` (${exact(written)} of them were written to the cache, at a higher rate)` : '') +
    `\nCached in: ${exact(cached)} prompt tokens read from the cache, at a reduced rate` +
    `\nOut: ${exact(output)} tokens the model wrote` +
    '\nEvery model call is counted, also a call that failed'
  );
}

/** The usage of several rows as one. The cached part is known only when every
 *  row has it: one row without it makes the sum a whole-prompt figure. */
export function sumUsage(rows: readonly { _usage?: MessageUsage }[]): MessageUsage | undefined {
  const usages = rows.flatMap((m) => (m._usage ? [m._usage] : []));
  if (usages.length === 0) return undefined;
  const sum = (pick: (u: MessageUsage) => number) => usages.reduce((n, u) => n + pick(u), 0);
  const total: MessageUsage = {
    input_tokens: sum((u) => u.input_tokens),
    output_tokens: sum((u) => u.output_tokens),
  };
  if (usages.every((u) => u.cache_read_tokens !== undefined)) {
    total.cache_read_tokens = sum((u) => u.cache_read_tokens ?? 0);
    total.cache_write_tokens = sum((u) => u.cache_write_tokens ?? 0);
  }
  return total;
}
