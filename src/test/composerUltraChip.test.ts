/**
 * The Ultracode chip is the only sign in the collapsed composer that the next
 * turn starts a workflow. A narrow composer can make the chip smaller, but no
 * composer container rule can hide it.
 */
import { describe, it, expect } from 'vitest';

const sheets = import.meta.glob<string>(['../../static/style.css', '../../static/modules/*.css'], {
  query: '?raw',
  import: 'default',
  eager: true,
});

/** The body of each `@container composer (...)` block, braces matched. */
function containerBlocks(css: string): string[] {
  const blocks: string[] = [];
  const opener = /@container\s+composer[^{]*\{/g;
  while (opener.exec(css)) {
    let depth = 1;
    let i = opener.lastIndex;
    while (i < css.length && depth > 0) {
      if (css[i] === '{') depth += 1;
      else if (css[i] === '}') depth -= 1;
      i += 1;
    }
    blocks.push(css.slice(opener.lastIndex, i - 1));
  }
  return blocks;
}

describe('the Ultracode chip in a narrow composer', () => {
  const css = Object.values(sheets).join('\n');

  it('has a rule of its own, so the test reads the real stylesheet', () => {
    expect(css).toMatch(/\.cg-ultra\s*\{/);
  });

  it('is not hidden by a composer container rule', () => {
    for (const block of containerBlocks(css)) {
      const rules = block.match(/[^{}]*\.cg-ultra[^{}]*\{[^}]*\}/g) ?? [];
      for (const rule of rules) {
        // Only a rule whose subject is the chip, not one that reads it in :has().
        const selectors = rule.slice(0, rule.indexOf('{')).split(',');
        if (!selectors.some((sel) => /\.cg-ultra[^\s>+~)]*\s*$/.test(sel.trim()))) continue;
        expect(rule).not.toMatch(/display\s*:\s*none|visibility\s*:\s*hidden|width\s*:\s*0[;\s}]/);
      }
    }
  });
});
