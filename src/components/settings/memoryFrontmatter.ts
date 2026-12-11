/**
 * The header of a memory file, as server/memory/memdir.py asks the assistant
 * to write it and server/memory/scan.py reads it:
 *
 *   ---
 *   name: <short name>
 *   description: <one line>
 *   type: user | feedback | project | reference
 *   ---
 *   <body markdown>
 *
 * The Memory dialog edits name, description and type as fields and the body
 * in the rich editor. Every other header line is kept as it was, in order.
 */

export const MEMORY_TYPES = ['user', 'feedback', 'project', 'reference'] as const;

export interface MemoryHeader {
  name: string;
  description: string;
  type: string;
}

type Field = keyof MemoryHeader;
const FIELDS: readonly Field[] = ['name', 'description', 'type'];

export interface ParsedMemoryFile {
  /** True when the file starts with a closed `---` block. */
  hasHeader: boolean;
  header: MemoryHeader;
  /** The fields the file's header names, so an absent empty field stays absent. */
  present: Field[];
  /** The other header lines, unchanged and in order. */
  extra: string[];
  /** Everything after the closing `---` line (the whole file when there is no header). */
  body: string;
}

const EMPTY: MemoryHeader = { name: '', description: '', type: '' };

/** A top-level `key: value` line for one of the three fields. Indented lines belong to another key. */
const FIELD_LINE = /^(name|description|type)\s*:(.*)$/;

export function parseMemoryFile(content: string): ParsedMemoryFile {
  const noHeader: ParsedMemoryFile = { hasHeader: false, header: { ...EMPTY }, present: [], extra: [], body: content };
  const lines = content.split('\n');
  if (lines[0]?.replace(/\r$/, '').trim() !== '---') return noHeader;
  const end = lines.findIndex((l, i) => i > 0 && l.replace(/\r$/, '').trim() === '---');
  if (end < 0) return noHeader;

  const header: MemoryHeader = { ...EMPTY };
  const present: Field[] = [];
  const extra: string[] = [];
  for (const raw of lines.slice(1, end)) {
    const line = raw.replace(/\r$/, '');
    const m = FIELD_LINE.exec(line);
    if (!m) {
      extra.push(line);
      continue;
    }
    const key = m[1] as Field;
    header[key] = m[2].trim();
    if (!present.includes(key)) present.push(key);
  }
  return { hasHeader: true, header, present, extra, body: lines.slice(end + 1).join('\n') };
}

/** One line, as the server reads it: a value never spans lines. */
const oneLine = (value: string): string => value.replace(/\s*[\r\n]+\s*/g, ' ').trim();

/**
 * The file text for a header and a body. A field is written when it has a
 * value or the original header named it. A file with no header gets one
 * only when a field has a value. The file ends with one newline.
 */
export function serializeMemoryFile(
  original: Pick<ParsedMemoryFile, 'hasHeader' | 'present' | 'extra'>,
  header: MemoryHeader,
  body: string,
): string {
  const fields = FIELDS.map((key) => [key, oneLine(header[key])] as const).filter(
    ([key, value]) => value !== '' || original.present.includes(key),
  );
  const text = body === '' || body.endsWith('\n') ? body : `${body}\n`;
  if (!original.hasHeader && fields.length === 0) return text;
  const lines = [
    '---',
    ...fields.map(([key, value]) => (value ? `${key}: ${value}` : `${key}:`)),
    ...original.extra,
    '---',
  ];
  return `${lines.join('\n')}\n${text}`;
}
