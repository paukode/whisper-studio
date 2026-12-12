/**
 * The memory file header: the dialog edits name, description and type and
 * must write every other header line back unchanged.
 */
import { describe, expect, it } from 'vitest';
import { parseMemoryFile, serializeMemoryFile } from './memoryFrontmatter';

const FILE = '---\nname: User role\ndescription: payments engineer\ntype: user\n---\nWorks on the ledger.\n';

describe('memoryFrontmatter', () => {
  it('reads the three fields and the body', () => {
    const parsed = parseMemoryFile(FILE);
    expect(parsed.hasHeader).toBe(true);
    expect(parsed.header).toEqual({ name: 'User role', description: 'payments engineer', type: 'user' });
    expect(parsed.extra).toEqual([]);
    expect(parsed.body).toBe('Works on the ledger.\n');
  });

  it('writes back the same text when nothing changed', () => {
    const parsed = parseMemoryFile(FILE);
    expect(serializeMemoryFile(parsed, parsed.header, parsed.body)).toBe(FILE);
  });

  it('keeps the other header lines unchanged and in order', () => {
    const text = [
      '---',
      'name: Deploys',
      'metadata:',
      '  name: nested, not the field',
      'description: how we ship',
      'originSessionId: abc-123',
      'type: project',
      '---',
      'Body.',
    ].join('\n');
    const parsed = parseMemoryFile(text);
    expect(parsed.header.name).toBe('Deploys');
    expect(parsed.extra).toEqual(['metadata:', '  name: nested, not the field', 'originSessionId: abc-123']);
    const out = serializeMemoryFile(parsed, { ...parsed.header, name: 'Releases' }, 'New body.');
    expect(out).toBe(
      [
        '---',
        'name: Releases',
        'description: how we ship',
        'type: project',
        'metadata:',
        '  name: nested, not the field',
        'originSessionId: abc-123',
        '---',
        'New body.',
        '',
      ].join('\n'),
    );
    expect(parseMemoryFile(out).extra).toEqual(parsed.extra);
  });

  it('keeps a colon inside a value', () => {
    const parsed = parseMemoryFile('---\nname: Ports\ndescription: dev server: 5173, api: 8000\n---\nx');
    expect(parsed.header.description).toBe('dev server: 5173, api: 8000');
    const out = serializeMemoryFile(parsed, parsed.header, parsed.body);
    expect(parseMemoryFile(out).header.description).toBe('dev server: 5173, api: 8000');
  });

  it('treats a file with no header as all body', () => {
    const parsed = parseMemoryFile('Just a note.\n');
    expect(parsed.hasHeader).toBe(false);
    expect(parsed.header).toEqual({ name: '', description: '', type: '' });
    expect(parsed.body).toBe('Just a note.\n');
  });

  it('adds a header to a file with none only when a field is filled', () => {
    const parsed = parseMemoryFile('Just a note.');
    expect(serializeMemoryFile(parsed, parsed.header, 'Just a note.')).toBe('Just a note.\n');
    expect(serializeMemoryFile(parsed, { ...parsed.header, name: 'Note', type: 'user' }, 'Just a note.')).toBe(
      '---\nname: Note\ntype: user\n---\nJust a note.\n',
    );
  });

  it('treats an unclosed header as body', () => {
    const parsed = parseMemoryFile('---\nname: half\nno end');
    expect(parsed.hasHeader).toBe(false);
    expect(parsed.body).toBe('---\nname: half\nno end');
  });

  it('keeps an empty field the header named and writes a value on one line', () => {
    const parsed = parseMemoryFile('---\nname: A\ndescription:\n---\nb');
    expect(parsed.present).toEqual(['name', 'description']);
    expect(serializeMemoryFile(parsed, parsed.header, 'b')).toBe('---\nname: A\ndescription:\n---\nb\n');
    expect(serializeMemoryFile(parsed, { ...parsed.header, description: 'two\nlines' }, 'b')).toBe(
      '---\nname: A\ndescription: two lines\n---\nb\n',
    );
  });
});
