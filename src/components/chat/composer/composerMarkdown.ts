import { Marked, type Token, type Tokens, type TokensList } from 'marked';
import { createDocument, getSchema, type JSONContent } from '@tiptap/core';
import type { Node as PMNode, Schema } from '@tiptap/pm/model';
import { enabledSkillName, skillCommand, type SkillLike } from '../composerMenus';
import { composerExtensions } from './composerExtensions';

/*
 * The composer's text as markdown, in both directions.
 *
 * Out (docToMarkdown): the editor's document becomes the string the draft
 * store keeps and the server gets. Formatting the user made (a list, bold, a
 * code block) becomes its markdown syntax. A line break (Shift+Enter) is one
 * newline. Each block goes out as typed when that markdown reads back as the
 * same block, so `my_var` and `a < b` reach the model unchanged. A block whose
 * text markdown would read as formatting (`__init__`, `2*3*4`, a line that
 * starts with `#`) goes out with those characters escaped, so the model and
 * the sent bubble see the literal text the composer showed.
 *
 * In (markdownToHtml): a markdown string (a stored draft, dictation, a quote
 * from a transcript, a sent message to edit) becomes HTML that the editor's
 * schema reads. A single newline is a line break (GFM breaks), the rule the
 * sent bubble renders with too. Raw HTML, tables, pictures and deep headings
 * have no node in the composer, so they stay as their markdown text. A block
 * that would not go back out as the same markdown (a message from before the
 * rich composer, `__init__` typed as plain text) loads as its literal text.
 * A `/name` of an enabled skill becomes a skill mention.
 */

type Mark = NonNullable<JSONContent['marks']>[number];

/** Opening order of the marks, outermost first. A link sits inside bold so
 *  `**see [docs](u)**` stays one bold run; code is always innermost. */
const MARK_ORDER = ['bold', 'italic', 'strike', 'link', 'code'];
const DELIMITER: Record<string, string> = { bold: '**', italic: '*', strike: '~~' };

const sameMark = (a: Mark, b: Mark) =>
  a.type === b.type && (a.type !== 'link' || a.attrs?.href === b.attrs?.href);

interface InlineItem {
  text: string;
  marks: Mark[];
  lineBreak: boolean;
  /** A skill mention: its `/name` is never escaped. */
  mention?: boolean;
}

function inlineItems(nodes: JSONContent[] | undefined): InlineItem[] {
  return (nodes ?? []).map((n) => {
    const marks = (n.marks ?? [])
      .filter((m) => MARK_ORDER.includes(m.type))
      .sort((a, b) => MARK_ORDER.indexOf(a.type) - MARK_ORDER.indexOf(b.type));
    if (n.type === 'hardBreak') return { text: '\n', marks: [], lineBreak: true };
    if (n.type === 'skillMention') return { text: `/${String(n.attrs?.name ?? '')}`, marks, lineBreak: false, mention: true };
    return { text: n.text ?? '', marks, lineBreak: false };
  });
}

/** The text of the run of items, from `from`, that all carry `mark`. */
function runText(items: InlineItem[], from: number, mark: Mark): string {
  let text = '';
  for (let i = from; i < items.length && items[i].marks.some((m) => sameMark(m, mark)); i++) text += items[i].text;
  return text;
}

/** A link whose text is its own address goes out as the bare address. */
function isBareLink(text: string, href: string): boolean {
  return text === href || `http://${text}` === href || `https://${text}` === href || `mailto:${text}` === href;
}

/** A web address in plain text, as GFM finds one (without the punctuation
 *  that ends a sentence after it). */
const ADDRESS = /(?:https?:\/\/|www\.)[^\s<]*[^\s<?!.,:;*_~)'"]/g;

/** Backslash before each character markdown would read as syntax where it
 *  stands: `*`, backticks, `~`, an opening `[`, a `_` at the edge of a word
 *  (`my_var` stays), a `<` that starts a tag, an `&` that starts an entity,
 *  and a backslash that would escape the next character. */
const escapePlain = (text: string) =>
  text.replace(
    /\\(?=[!-/:-@[-`{-~])|[*`~[]|_(?![A-Za-z0-9])|(?<![A-Za-z0-9])_|<(?=[A-Za-z/!?])|&(?=#?\w+;)/g,
    '\\$&',
  );

/** Escape a run of plain text. A web address goes out as it is: a
 *  backslash inside one would break it. */
function escapeInline(text: string): string {
  let out = '';
  let at = 0;
  for (const m of text.matchAll(ADDRESS)) {
    out += escapePlain(text.slice(at, m.index)) + m[0];
    at = m.index + m[0].length;
  }
  return out + escapePlain(text.slice(at));
}

/** Backslash before what would start a block at the start of a line: a
 *  heading, a list item, a setext underline. */
const escapeLineStarts = (text: string) =>
  text
    .split('\n')
    .map((line) => line.replace(/^(\s*)(#|[-+=](?=\s|$|[-=])|\d+(?=[.)](?:\s|$)))/, (_m, sp: string, mark: string) =>
      /^\d/.test(mark) ? `${sp}${mark}\\` : `${sp}\\${mark}`))
    .join('\n');

/** Plain text (a transcript selection) as a markdown quote: each line
 *  quoted, and its characters kept literal. A bold `label:` leads it. */
export function quoteMarkdown(text: string, label: string | null): string {
  const body = escapeLineStarts(escapeInline(text.replace(/\r\n?/g, '\n').trim()));
  const lead = label ? `**${escapeInline(label)}:** ` : '';
  return `${(lead + body).split('\n').map((line) => `> ${line}`).join('\n')}\n\n`;
}

function inlineMarkdown(nodes: JSONContent[] | undefined, escape = false): string {
  const items = inlineItems(nodes);
  const stack: Array<{ mark: Mark; close: string }> = [];
  let out = '';
  // Whitespace at the end of a formatted run goes after its closing
  // delimiter: `**bold **` is not bold in markdown, `**bold** ` is.
  let heldSpace = '';

  items.forEach((item, i) => {
    const allSpace = !item.lineBreak && item.text.trim() === '' && !item.marks.some((m) => m.type === 'code');
    // A line break closes every mark (markdown cannot close one at the start
    // of a line); a whitespace-only run keeps the open marks as they are.
    const wanted = item.lineBreak ? [] : allSpace ? stack.map((s) => s.mark) : item.marks;
    let keep = 0;
    while (keep < stack.length && keep < wanted.length && sameMark(stack[keep].mark, wanted[keep])) keep++;
    while (stack.length > keep) out += stack.pop()!.close;
    out += heldSpace;
    heldSpace = '';

    let text = item.text;
    const inCode = wanted.some((m) => m.type === 'code');
    if (keep < wanted.length && !inCode) {
      const lead = /^\s*/.exec(text)![0];
      out += lead;
      text = text.slice(lead.length);
    }
    for (let j = keep; j < wanted.length; j++) {
      const mark = wanted[j];
      if (mark.type === 'code') {
        const code = runText(items, i, mark);
        const longest = Math.max(0, ...(code.match(/`+/g) ?? []).map((r) => r.length));
        const fence = '`'.repeat(longest + 1);
        const pad = code.startsWith('`') || code.endsWith('`') ? ' ' : '';
        out += fence + pad;
        stack.push({ mark, close: pad + fence });
      } else if (mark.type === 'link') {
        const href = String(mark.attrs?.href ?? '');
        const linkText = runText(items, i, mark);
        // Escaped, a bare address stays bare only where markdown links it
        // by itself (a full URL); `example.com` keeps its brackets.
        const bare = escape ? autolinks(linkText, href) : isBareLink(linkText, href);
        const target = /[\s()<>]/.test(href) ? `<${href.replace(/[<>]/g, encodeURIComponent)}>` : href;
        out += bare ? '' : '[';
        stack.push({ mark, close: bare ? '' : `](${target})` });
      } else {
        out += DELIMITER[mark.type];
        stack.push({ mark, close: DELIMITER[mark.type] });
      }
    }
    if (stack.length > 0 && !inCode && !item.lineBreak) {
      const trail = /\s*$/.exec(text)![0];
      heldSpace = trail;
      text = text.slice(0, text.length - trail.length);
    }
    out += escape && !inCode && !item.mention ? escapeInline(text) : text;
  });
  while (stack.length > 0) out += stack.pop()!.close;
  return out + heldSpace;
}

/** A paragraph with no text (line breaks alone count as none). */
const isEmptyParagraph = (n: JSONContent) =>
  n.type === 'paragraph' &&
  !(n.content ?? []).some((c) => c.type !== 'hardBreak' && (c.type !== 'text' || (c.text ?? '') !== ''));

/** Prefix every line after the first with `indent` (a list item's body). */
const indentRest = (text: string, indent: string) =>
  text.split('\n').map((line, i) => (i === 0 || line === '' ? line : indent + line)).join('\n');

function listItemMarkdown(item: JSONContent, marker: string, escape: boolean): string {
  const parts: string[] = [];
  (item.content ?? []).forEach((child, i) => {
    const body = blockMarkdown(child, escape);
    if (i === 0) parts.push(body);
    // A nested list follows its item's text directly; a second paragraph
    // needs a blank line, as markdown reads it.
    else parts.push((child.type === 'bulletList' || child.type === 'orderedList' ? '\n' : '\n\n') + body);
  });
  return marker + indentRest(parts.join(''), ' '.repeat(marker.length));
}

function blockMarkdown(node: JSONContent, escape: boolean): string {
  switch (node.type) {
    case 'heading': {
      const text = inlineMarkdown(node.content, escape);
      return `${'#'.repeat(Number(node.attrs?.level ?? 1))} ${escape ? text.replace(/(^|[^\\])#/g, '$1\\#') : text}`;
    }
    case 'codeBlock': {
      const code = (node.content ?? []).map((c) => c.text ?? '').join('');
      const longest = Math.max(2, ...(code.match(/`+/g) ?? []).map((r) => r.length));
      const fence = '`'.repeat(longest + 1);
      return `${fence}${String(node.attrs?.language ?? '')}\n${code}\n${fence}`;
    }
    case 'blockquote':
      return (node.content ?? [])
        .filter((n) => !isEmptyParagraph(n))
        .map((n) => blockMarkdown(n, escape))
        .join('\n\n')
        .split('\n')
        .map((line) => (line ? `> ${line}` : '>'))
        .join('\n');
    case 'bulletList':
      return (node.content ?? []).map((item) => listItemMarkdown(item, '- ', escape)).join('\n');
    case 'orderedList': {
      const start = Number(node.attrs?.start ?? 1);
      return (node.content ?? []).map((item, i) => listItemMarkdown(item, `${start + i}. `, escape)).join('\n');
    }
    default: {
      const text = inlineMarkdown(node.content, escape);
      return escape ? escapeLineStarts(text) : text;
    }
  }
}

// The composer's schema, for reading markdown back the way the editor does.
let composerSchema: Schema | null = null;
const schema = () => (composerSchema ??= getSchema(composerExtensions(() => '')));

/** HTML as the composer reads it: runs of spaces and tabs are kept. */
export const PARSE_OPTIONS = { preserveWhitespace: true } as const;

/** A block as reading markdown back can give it: a skill mention is its
 *  `/name` text (markdown has no mention), and a link whose text is its own
 *  address is plain text (markdown links a bare address by itself). */
/** A link markdown makes by itself from its text: a full web address or an
 *  email address. */
const autolinks = (text: string, href: string) =>
  isBareLink(text, href) && (/^(https?:\/\/|www\.)/.test(text) || href.startsWith('mailto:'));

function comparable(node: JSONContent): JSONContent {
  if (node.type === 'skillMention') {
    return { type: 'text', text: `/${String(node.attrs?.name ?? '')}`, ...(node.marks ? { marks: node.marks } : {}) };
  }
  if (node.type === 'text' && node.marks) {
    const marks = node.marks.filter((m) => !(m.type === 'link' && autolinks(node.text ?? '', String(m.attrs?.href ?? ''))));
    return { ...node, marks };
  }
  return node.content ? { ...node, content: node.content.map(comparable) } : node;
}

/** Whether `markdown` reads back as exactly `block`. */
function readsBack(markdown: string, block: PMNode): boolean {
  const doc = createDocument(renderMarkdown(markdown, []), schema(), PARSE_OPTIONS);
  if (doc.childCount !== 1) return false;
  const back = schema().nodeFromJSON(comparable(doc.firstChild!.toJSON() as JSONContent));
  return back.eq(schema().nodeFromJSON(comparable(block.toJSON() as JSONContent)));
}

/** Past this many characters a block goes out escaped without the read-back
 *  check: reading back a long run of `*` and `_` is slow (quadratic in
 *  marked), and a block that long is pasted text, not formatting. */
const CHECK_LIMIT = 4000;

// Each block's markdown, by the block. ProseMirror keeps the blocks an edit
// did not touch, so a keystroke checks only the block it changed.
const blockCache = new WeakMap<PMNode, string>();

function blockOut(block: PMNode): string {
  const cached = blockCache.get(block);
  if (cached !== undefined) return cached;
  const json = block.toJSON() as JSONContent;
  const raw = blockMarkdown(json, false);
  const fits = block.type.name === 'codeBlock' || (block.textContent.length <= CHECK_LIMIT && readsBack(raw, block));
  const out = fits ? raw : blockMarkdown(json, true);
  blockCache.set(block, out);
  return out;
}

/** The editor's document (the editor's own node, or its JSON) as the
 *  markdown the composer sends. */
export function docToMarkdown(doc: PMNode | JSONContent): string {
  const node = 'nodeSize' in doc ? (doc as PMNode) : schema().nodeFromJSON(doc);
  const out: string[] = [];
  node.forEach((block) => {
    if (!isEmptyParagraph(block.toJSON() as JSONContent)) out.push(blockOut(block));
  });
  return out.join('\n\n');
}

/* ── Markdown in ── */

const escapeHtml = (text: string) =>
  text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

/** Markdown the composer has no node for, kept as its own text: one
 *  paragraph whose lines are line breaks, so it goes back out unchanged. */
const literalBlock = (raw: string) => `<p>${escapeHtml(raw.replace(/\n+$/, '')).replace(/\n/g, '<br>')}</p>`;

/** A code block exactly as its text: no trailing newline, which the
 *  editor would keep as an empty last line. */
const codeBlockHtml = (token: Tokens.Code) => {
  const lang = token.lang ? ` class="language-${escapeHtml(token.lang)}"` : '';
  return `<pre><code${lang}>${escapeHtml(token.text)}</code></pre>`;
};

// The skills a parse turns into mentions. Set for the length of one
// synchronous parse (markdownToHtml), read by the tokenizer below.
let parseSkills: SkillLike[] = [];

const parser = new Marked({ gfm: true, breaks: true });
parser.use({
  extensions: [
    {
      name: 'skillMention',
      level: 'inline',
      // Only where a `/` starts a word: `a/b` and `/path/to` are text.
      start(src: string) {
        const m = /(^|\s)\/[\w-]/.exec(src);
        return m ? m.index + m[1].length : undefined;
      },
      tokenizer(src: string, tokens: Tokens.Generic[]) {
        const m = /^\/([\w-]+)(?=$|[\s.,;:!?)])/.exec(src);
        if (!m) return undefined;
        // marked tries this at every inline position: after `**b**` the `/`
        // does not start a word.
        const prev = tokens[tokens.length - 1];
        if (prev && !/\s$/.test(prev.raw)) return undefined;
        const name = enabledSkillName(m[1], parseSkills);
        if (!name) return undefined;
        return { type: 'skillMention', raw: m[0], name: skillCommand(name) };
      },
      renderer(token: Tokens.Generic) {
        const name = escapeHtml(String(token.name));
        return `<span data-skill="${name}">/${name}</span>`;
      },
    },
  ],
  renderer: {
    code: codeBlockHtml,
    // Raw HTML in a message is text the user typed, not markup.
    html(token: Tokens.HTML | Tokens.Tag) {
      return 'block' in token && token.block ? literalBlock(token.text) : escapeHtml(token.text);
    },
    image(token: Tokens.Image) {
      return escapeHtml(token.raw);
    },
    table(token: Tokens.Table) {
      return literalBlock(token.raw);
    },
    hr(token: Tokens.Hr) {
      return literalBlock(token.raw.trim());
    },
    heading(token: Tokens.Heading) {
      return token.depth > 3 ? literalBlock(token.raw.trim()) : false;
    },
  },
});

/** Read markdown with the skills `/name` turns into mentions. */
function lex(markdown: string, skills: SkillLike[]): TokensList {
  parseSkills = skills;
  try {
    return parser.lexer(markdown);
  } finally {
    parseSkills = [];
  }
}

/** Markdown as HTML, read as it is. */
function renderMarkdown(markdown: string, skills: SkillLike[]): string {
  return markdown ? parser.parser(lex(markdown, skills)) : '';
}

/** A markdown string as HTML for the composer's editor. Each block that
 *  would go back out as the same markdown loads formatted; any other loads
 *  as its literal text, so loading never changes what the user wrote. */
export function markdownToHtml(markdown: string, skills: SkillLike[]): string {
  if (!markdown) return '';
  const tokens = lex(markdown, skills);
  return tokens
    .filter((token: Token) => token.type !== 'space')
    .map((token: Token) => {
      const list = Object.assign([token], { links: tokens.links }) as TokensList;
      const html = parser.parser(list);
      // A code block keeps its code whatever its fence looked like.
      if (token.type === 'code') return html;
      const doc = createDocument(html, schema(), PARSE_OPTIONS);
      const back = docToMarkdown(doc);
      return back === token.raw.replace(/\n+$/, '') ? html : literalBlock(token.raw);
    })
    .join('');
}
