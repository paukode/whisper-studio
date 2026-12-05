import { afterEach, describe, expect, it } from 'vitest';
import { Editor, type JSONContent } from '@tiptap/core';
import { composerExtensions } from './composerExtensions';
import { docToMarkdown as serialize, markdownToHtml, PARSE_OPTIONS, quoteMarkdown } from './composerMarkdown';
import type { SkillLike } from '../composerMenus';

/*
 * The composer's markdown, both ways. docToMarkdown is checked on documents
 * built by hand (exact node and mark shapes) and on documents the editor's
 * own schema parsed; markdownToHtml is checked through the editor, the way
 * the composer loads a draft: md -> HTML -> editor document -> md.
 */

const editors: Editor[] = [];
afterEach(() => {
  while (editors.length) editors.pop()!.destroy();
});

function editorFor(html: string): Editor {
  const editor = new Editor({ extensions: composerExtensions(() => ''), content: html, parseOptions: PARSE_OPTIONS });
  editors.push(editor);
  return editor;
}

const toMd = (d: JSONContent, _skills: SkillLike[] = []) => serialize(d);
const docOf = (html: string) => editorFor(html).getJSON() as JSONContent;
const roundTrip = (md: string, skills: SkillLike[] = []) => toMd(docOf(markdownToHtml(md, skills)), skills);

type Mark = NonNullable<JSONContent['marks']>[number];
const text = (t: string, ...marks: Mark[][]): JSONContent => ({
  type: 'text',
  text: t,
  ...(marks.length ? { marks: marks.flat() } : {}),
});
const mark = (type: string, attrs?: Record<string, unknown>): Mark[] => [{ type, ...(attrs ? { attrs } : {}) }];
const para = (...content: JSONContent[]): JSONContent => ({ type: 'paragraph', content });
const doc = (...content: JSONContent[]): JSONContent => ({ type: 'doc', content });
const item = (...content: JSONContent[]): JSONContent => ({ type: 'listItem', content });

/** All nodes of a type anywhere in the document. */
function nodesOfType(node: JSONContent, type: string): JSONContent[] {
  const own = node.type === type ? [node] : [];
  return own.concat(...(node.content ?? []).map((c) => nodesOfType(c, type)));
}

/** The text a markdown string shows when the sent bubble renders it. */
function shownText(md: string): string {
  const el = document.createElement('div');
  el.innerHTML = markdownToHtml(md, []);
  return (el.textContent ?? '').trim();
}

describe('docToMarkdown: plain text', () => {
  it.each(['my_var', 'a < b & c', '[x]', 'a > b', 'snake_case_name', 'C# and F#', 'a/b and /path/to'])(
    'sends %j as typed: markdown reads it back as the same text',
    (raw) => {
      expect(toMd(doc(para(text(raw))))).toBe(raw);
      const escaped = raw.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      expect(toMd(docOf(`<p>${escaped}</p>`))).toBe(raw);
    },
  );

  it.each([
    ['2*3*4', '2\\*3\\*4'],
    ['call __init__ first', 'call \\_\\_init\\_\\_ first'],
    ['`tick`', '\\`tick\\`'],
    ['~~no~~', '\\~\\~no\\~\\~'],
    ['# not a heading', '\\# not a heading'],
    ['- not a list', '\\- not a list'],
    ['1. not a list', '1\\. not a list'],
  ])('escapes %j, which markdown would read as formatting', (raw, sent) => {
    expect(toMd(doc(para(text(raw))))).toBe(sent);
    // The sent bubble and a reload show the literal text.
    expect(shownText(sent)).toBe(raw);
    expect(docOf(markdownToHtml(sent, [])).content?.[0]?.content?.[0]?.text).toBe(raw);
  });

  it('escapes a setext underline after a line break', () => {
    const md = toMd(doc(para(text('title'), { type: 'hardBreak' }, text('---'))));
    expect(md).toBe('title\n\\---');
    expect(shownText(md)).toBe('title---');
  });

  it('leaves formatting the user made unescaped next to escaped text', () => {
    const md = toMd(doc(para(text('bold', mark('bold')), text(' and 2*3*4'))));
    expect(md).toBe('**bold** and 2\\*3\\*4');
  });

  it('closes a mark before a line break, so the next line is plain', () => {
    const md = toMd(doc(para(text('Title', mark('bold')), { type: 'hardBreak' }, text('body'))));
    expect(md).toBe('**Title**\nbody');
    const code = toMd(doc(para(text('run '), text('npm test', mark('code')), { type: 'hardBreak' }, text('then x'))));
    expect(code).toBe('run `npm test`\nthen x');
  });

  it('makes a hard break one newline', () => {
    expect(toMd(doc(para(text('one'), { type: 'hardBreak' }, text('two'))))).toBe('one\ntwo');
    expect(toMd(docOf('<p>one<br>two<br>three</p>'))).toBe('one\ntwo\nthree');
  });

  it('parts two paragraphs with one blank line', () => {
    expect(toMd(doc(para(text('first')), para(text('second'))))).toBe('first\n\nsecond');
    expect(toMd(docOf('<p>first</p><p>second</p>'))).toBe('first\n\nsecond');
  });

  it('gives an empty string for an empty document', () => {
    expect(toMd({ type: 'doc' })).toBe('');
    expect(toMd(doc({ type: 'paragraph' }))).toBe('');
    expect(toMd(docOf(''))).toBe('');
  });

  it('drops empty paragraphs between blocks instead of stacking blank lines', () => {
    expect(toMd(doc(para(text('a')), { type: 'paragraph' }, para(text('b'))))).toBe('a\n\nb');
  });
});

describe('docToMarkdown: blocks', () => {
  it('writes a bullet list with "- " per item', () => {
    const md = toMd(doc({ type: 'bulletList', content: [item(para(text('one'))), item(para(text('two')))] }));
    expect(md).toBe('- one\n- two');
  });

  it('numbers an ordered list from its start attribute', () => {
    const list = (start?: number): JSONContent => ({
      type: 'orderedList',
      ...(start ? { attrs: { start } } : {}),
      content: [item(para(text('a'))), item(para(text('b'))), item(para(text('c')))],
    });
    expect(toMd(doc(list()))).toBe('1. a\n2. b\n3. c');
    expect(toMd(doc(list(4)))).toBe('4. a\n5. b\n6. c');
    expect(toMd(docOf('<ol start="7"><li><p>x</p></li><li><p>y</p></li></ol>'))).toBe('7. x\n8. y');
  });

  it('indents a nested list under its item by the marker width', () => {
    const nested = doc({
      type: 'bulletList',
      content: [
        item(para(text('outer')), { type: 'orderedList', content: [item(para(text('inner one'))), item(para(text('inner two')))] }),
        item(para(text('next'))),
      ],
    });
    expect(toMd(nested)).toBe('- outer\n  1. inner one\n  2. inner two\n- next');

    const underNumber = docOf('<ol><li><p>top</p><ul><li><p>sub</p></li></ul></li></ol>');
    expect(toMd(underNumber)).toBe('1. top\n   - sub');
  });

  it('parts a second paragraph in a list item with a blank line, indented', () => {
    const md = toMd(doc({ type: 'bulletList', content: [item(para(text('first')), para(text('second')))] }));
    expect(md).toBe('- first\n\n  second');
  });

  it('fences a code block, with its language, and keeps the code raw', () => {
    const block = (code: string, language?: string): JSONContent => ({
      type: 'codeBlock',
      attrs: { language: language ?? null },
      content: [text(code)],
    });
    expect(toMd(doc(block('x = 1\ny = 2')))).toBe('```\nx = 1\ny = 2\n```');
    expect(toMd(doc(block('print(1)', 'python')))).toBe('```python\nprint(1)\n```');
    expect(toMd(doc(block('a **b** <c> my_var')))).toBe('```\na **b** <c> my_var\n```');
  });

  it('makes the fence longer than any backtick run in the code', () => {
    const md = toMd(doc({ type: 'codeBlock', content: [text('before\n```\ninside\n```\nafter')] }));
    const fence = /^(`+)/.exec(md)![1];
    expect(fence.length).toBeGreaterThan(3);
    expect(md).toBe(`${fence}\nbefore\n\`\`\`\ninside\n\`\`\`\nafter\n${fence}`);
  });

  it('prefixes every line of a quote with "> " and keeps blank lines quoted', () => {
    expect(toMd(doc({ type: 'blockquote', content: [para(text('one'), { type: 'hardBreak' }, text('two'))] })))
      .toBe('> one\n> two');
    expect(toMd(doc({ type: 'blockquote', content: [para(text('a')), para(text('b'))] }))).toBe('> a\n>\n> b');
  });

  it('writes headings 1 to 3 with their number of "#"', () => {
    for (const level of [1, 2, 3]) {
      const md = toMd(doc({ type: 'heading', attrs: { level }, content: [text('Title')] }));
      expect(md).toBe(`${'#'.repeat(level)} Title`);
    }
    expect(toMd(docOf('<h2>Plan</h2><p>body</p>'))).toBe('## Plan\n\nbody');
  });
});

describe('docToMarkdown: inline marks', () => {
  it('wraps each mark in its delimiter', () => {
    expect(toMd(doc(para(text('b', mark('bold')))))).toBe('**b**');
    expect(toMd(doc(para(text('i', mark('italic')))))).toBe('*i*');
    expect(toMd(doc(para(text('s', mark('strike')))))).toBe('~~s~~');
    expect(toMd(doc(para(text('c', mark('code')))))).toBe('`c`');
  });

  it('nests marks that share a run and closes them in reverse order', () => {
    const md = toMd(doc(para(text('plain '), text('both', mark('italic'), mark('bold')), text(' end'))));
    expect(md).toBe('plain ***both*** end');
  });

  it('keeps one bold run open across a change of inner marks', () => {
    const md = toMd(doc(para(text('a ', mark('bold')), text('b', mark('bold'), mark('italic')), text(' c', mark('bold')))));
    expect(md).toBe('**a *b* c**');
  });

  it('moves whitespace at the edge of a formatted run outside the delimiters', () => {
    expect(toMd(doc(para(text('say'), text(' bold ', mark('bold')), text('now'))))).toBe('say **bold** now');
    expect(toMd(doc(para(text('end '), text('it ', mark('italic')))))).toBe('end *it* ');
  });

  it('keeps whitespace inside inline code, which markdown reads as is', () => {
    expect(toMd(doc(para(text('run '), text(' ls ', mark('code')), text(' now'))))).toBe('run ` ls ` now');
  });

  it('uses a longer code fence, padded, when the code has backticks', () => {
    expect(toMd(doc(para(text('a`b', mark('code')))))).toBe('``a`b``');
    expect(toMd(doc(para(text('`x`', mark('code')))))).toBe('`` `x` ``');
  });

  it('writes a link as [text](href), inside the marks around it', () => {
    const link = mark('link', { href: 'https://example.com/docs' });
    expect(toMd(doc(para(text('see '), text('docs', link))))).toBe('see [docs](https://example.com/docs)');
    expect(toMd(doc(para(text('see ', mark('bold')), text('docs', mark('bold'), link)))))
      .toBe('**see [docs](https://example.com/docs)**');
  });

  it('writes a link whose text is its address as the bare address when markdown links it back', () => {
    const url = 'https://example.com/a';
    expect(toMd(doc(para(text('go '), text(url, mark('link', { href: url })))))).toBe(`go ${url}`);
    // Markdown does not link a bare domain, so that link keeps its brackets.
    expect(toMd(doc(para(text('example.com', mark('link', { href: 'https://example.com' })))))).toBe('[example.com](https://example.com)');
    expect(toMd(doc(para(text('me@x.io', mark('link', { href: 'mailto:me@x.io' })))))).toBe('me@x.io');
  });

  it('splits two adjacent links with different addresses', () => {
    const md = toMd(doc(para(text('a', mark('link', { href: 'https://a.io/x' })), text('b', mark('link', { href: 'https://b.io/y' })))));
    expect(md).toBe('[a](https://a.io/x)[b](https://b.io/y)');
  });

  it('writes a skill mention as /name', () => {
    const mention: JSONContent = { type: 'skillMention', attrs: { name: 'tidy-notes' } };
    expect(toMd(doc(para(text('use '), mention, text(' on this'))))).toBe('use /tidy-notes on this');
    expect(toMd(doc(para(mention)))).toBe('/tidy-notes');
  });
});

describe('markdownToHtml through the editor', () => {
  const skills: SkillLike[] = [
    { name: 'tidy-notes', enabled: true },
    { name: 'off-skill', enabled: false },
  ];

  it('gives an empty string for empty markdown', () => {
    expect(markdownToHtml('', skills)).toBe('');
  });

  it.each([
    ['plain text', 'hello there'],
    ['raw characters', 'my_var is a < b & c, 2*3*4 and [x]'],
    ['lines', 'line one\nline two\nline three'],
    ['paragraphs', 'first para\n\nsecond para\nwith a break'],
    ['a bullet list', '- one\n- two\n- three'],
    ['an ordered list', '1. one\n2. two'],
    ['an ordered list from 3', '3. three\n4. four'],
    ['a nested list', '- outer\n  - inner\n- next'],
    ['a list after text', 'Steps:\n\n1. open\n2. close'],
    ['inline code', 'run `npm test` now'],
    ['a quote', '> quoted line\n> second line'],
    ['a quote then text', '> quoted\n\nreply'],
    ['headings', '# Title\n\n## Sub\n\n### Small'],
    ['bold, italic, strike', 'a **bold** b *it* c ~~gone~~'],
    ['a link', 'see [the docs](https://example.com/docs) now'],
    ['a bare link', 'see https://example.com/docs now'],
    ['a skill sentence', 'use /tidy-notes on this'],
    ['a skill alone', '/tidy-notes'],
    ['an unknown /name', 'try /nothing-here please'],
    ['a disabled skill', 'try /off-skill please'],
    ['a path', 'open /path/to/file and a/b'],
  ])('keeps %s unchanged', (_label, md) => {
    expect(roundTrip(md, skills)).toBe(md);
  });

  it('makes an enabled skill a mention node, and leaves unknown names as text', () => {
    const d = docOf(markdownToHtml('use /tidy-notes, not /nothing-here or /off-skill', skills));
    expect(nodesOfType(d, 'skillMention').map((n) => n.attrs?.name)).toEqual(['tidy-notes']);
  });

  it('keeps /path/to/file as text, with no mention', () => {
    const d = docOf(markdownToHtml('see /tidy-notes/file', skills));
    expect(nodesOfType(d, 'skillMention')).toEqual([]);
  });

  it('keeps a skill name inside inline code and a code block as code', () => {
    const inline = docOf(markdownToHtml('run `/tidy-notes` here', skills));
    expect(nodesOfType(inline, 'skillMention')).toEqual([]);
    expect(toMd(inline)).toBe('run `/tidy-notes` here');

    const block = docOf(markdownToHtml('```\n/tidy-notes\n```', skills));
    expect(nodesOfType(block, 'skillMention')).toEqual([]);
    expect(nodesOfType(block, 'codeBlock')).toHaveLength(1);
  });

  it('loads a fenced block as a code block with its language and raw code', () => {
    const md = '```ts\nconst a = **b** < c;\n```';
    const d = docOf(markdownToHtml(md, skills));
    const [block] = nodesOfType(d, 'codeBlock');
    expect(block.attrs?.language).toBe('ts');
    expect(block.content?.[0]?.text).toBe('const a = **b** < c;');
    expect(toMd(d)).toBe(md);
  });

  it.each([
    ['dunder names', 'def __init__(self):'],
    ['a regex', '^\\d+\\.\\d+$'],
    ['a Windows path', 'C:\\Users\\me\\_tmp'],
    ['an entity', 'a &amp; b'],
    ['a setext heading', 'line\n---'],
  ])('loads %s from a plain-text message as its literal text', (_label, md) => {
    const d = docOf(markdownToHtml(md, skills));
    expect(nodesOfType(d, 'heading')).toEqual([]);
    expect(nodesOfType(d, 'bold')).toEqual([]);
    // The editor shows the characters as written, line for line.
    const lines = md.split('\n');
    const shown = (d.content ?? []).flatMap((p) => (p.content ?? []).map((c) => (c.type === 'hardBreak' ? '\n' : c.text ?? ''))).join('');
    expect(shown).toBe(lines.join('\n'));
  });

  it('reloads what the composer sent without changing it', () => {
    const typed = doc(
      para(text('call __init__ and 2*3*4')),
      para(text('my_var'), { type: 'hardBreak' }, text('# hash line')),
      { type: 'bulletList', content: [item(para(text('item '), text('bold', mark('bold'))))] },
    );
    const md = toMd(typed);
    expect(roundTrip(md)).toBe(md);
  });

  it.each([
    ['inline raw HTML', 'a <b>tag</b> here'],
    ['a raw HTML block', '<div>\nhello\n</div>'],
    ['a GFM table', '| a | b |\n| - | - |\n| 1 | 2 |'],
    ['an image', 'look ![alt text](https://example.com/p.png) here'],
    ['a level 4 heading', '#### h4'],
    ['a level 6 heading', '###### deep'],
  ])('keeps %s as its literal text', (_label, md) => {
    const d = docOf(markdownToHtml(md, skills));
    expect(toMd(d)).toBe(md);
    // Nothing became markup the composer could format: no heading node.
    expect(nodesOfType(d, 'heading')).toEqual([]);
  });

  it('never lets raw HTML through as markup', () => {
    const html = markdownToHtml('<img src=x onerror=alert(1)> and <script>x()</script>', skills);
    expect(html).not.toMatch(/<img|<script/);
  });
});

describe('docToMarkdown: what escaping leaves alone', () => {
  it.each([
    'look at https://github.com/org/my_repo/pull/12',
    'see https://x.com/a_b, thanks',
    'https://x.com/search?q=a_b&lang=en',
    'Fixed it.  The my_var name stays',
    'C:\\Users\\me\\app  is the folder',
  ])('sends %j as typed and reloads it unchanged', (raw) => {
    const md = toMd(doc(para(text(raw))));
    expect(md).toBe(raw);
    expect(roundTrip(md)).toBe(md);
  });

  it('keeps command, mention and address text intact in a block that needs escaping', () => {
    const cases: Array<[string, string]> = [
      ['/github:create_issue fix crash in __init__.py', '/github:create_issue fix crash in \\_\\_init\\_\\_.py'],
      ['@agent-code_reviewer look at a*b*c', '@agent-code_reviewer look at a\\*b\\*c'],
      ['see https://x.com/api_v2/ref and 2*3*4', 'see https://x.com/api_v2/ref and 2\\*3\\*4'],
    ];
    for (const [raw, sent] of cases) {
      expect(toMd(doc(para(text(raw))))).toBe(sent);
      expect(shownText(sent)).toBe(raw);
    }
  });

  it('reloads an escaped block as the same literal text, so nothing doubles on the next send', () => {
    const md = toMd(doc(para(text('2*3*4 at https://x.com/a_b'))));
    expect(roundTrip(md)).toBe(md);
    expect(roundTrip(roundTrip(md))).toBe(md);
  });
});

describe('quoteMarkdown', () => {
  it('quotes every line of a multi-line selection, with the label in bold', () => {
    expect(quoteMarkdown('first line\nsecond line', 'Alice')).toBe('> **Alice:** first line\n> second line\n\n');
  });

  it('keeps the quoted words literal and loads as one quote', () => {
    const md = quoteMarkdown('see __init__ and 2*3', null);
    const d = docOf(markdownToHtml(md, []));
    expect(nodesOfType(d, 'blockquote')).toHaveLength(1);
    expect(nodesOfType(d, 'bold')).toEqual([]);
    expect(d.content?.[0]?.content?.[0]?.content?.[0]?.text).toBe('see __init__ and 2*3');
  });
});
