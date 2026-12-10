import React, { useMemo } from 'react';

export interface CSVViewerProps {
  filePath: string;
  content: string;
  /** Called when "Edit Raw" is clicked — parent switches to Monaco. */
  onEditRaw?: () => void;
}

/**
 * Parse CSV text into records. A quoted field can hold the separator, a
 * doubled quote and line breaks, so a record ends at a line break outside
 * quotes, not at each line of the file. A quote after the start of a field
 * is text. A line with no text is not a record.
 */
function parseCSV(content: string, sep: string): string[][] {
  const rows: string[][] = [];
  let fields: string[] = [];
  let current = '';
  let inQuotes = false;
  let hasText = false;
  const endRecord = () => {
    fields.push(current.trim());
    if (hasText) rows.push(fields);
    fields = [];
    current = '';
    hasText = false;
  };
  for (let i = 0; i < content.length; i++) {
    const ch = content[i];
    if (inQuotes) {
      if (ch === '"' && content[i + 1] === '"') {
        current += '"';
        i++;
      } else if (ch === '"') {
        inQuotes = false;
      } else {
        current += ch;
      }
      continue;
    }
    if (ch === '\n') {
      endRecord();
      continue;
    }
    if (ch.trim() !== '') hasText = true;
    if (ch === '"' && current.trim() === '') {
      // A quote opens a quoted section only at the start of a field. Later
      // in a field it is text (an inch mark, for example).
      inQuotes = true;
    } else if (ch === sep) {
      fields.push(current.trim());
      current = '';
    } else {
      current += ch;
    }
  }
  // The last record of a file with no final line break (or one cut off
  // inside a quoted field).
  if (hasText) endRecord();
  return rows;
}

/**
 * CSV/TSV table viewer (ws-spreadsheet-viewer). Parses content into a table
 * with row numbers; offers "Edit Raw" when the caller can switch to the editor.
 */
export const CSVViewer: React.FC<CSVViewerProps> = ({ filePath, content, onEditRaw }) => {
  const fileName = filePath.split('/').pop() ?? filePath;
  const isTSV = fileName.toLowerCase().endsWith('.tsv');
  const sep = isTSV ? '\t' : ',';

  const rows = useMemo(() => parseCSV(content, sep), [content, sep]);

  const header = rows[0] ?? [];
  const body = rows.slice(1);

  return (
    <div className="ws-spreadsheet-viewer" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <div className="ws-csv-info" style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '4px 8px', borderBottom: '1px solid var(--border)', flexShrink: 0 }}>
        <span style={{ fontSize: '0.85em', color: 'var(--text-muted)' }}>{rows.length} rows</span>
        {onEditRaw && (
          <button className="btn btn-sm" onClick={onEditRaw} type="button" style={{ marginLeft: 'auto' }}>
            Edit Raw
          </button>
        )}
      </div>
      <div className="ws-spreadsheet-table-wrap" style={{ flex: 1, overflow: 'auto' }}>
        <table className="ws-spreadsheet-table" style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.85em' }}>
          <thead>
            <tr>
              <th style={{ padding: '4px 8px', borderBottom: '2px solid var(--border)', textAlign: 'left', position: 'sticky', top: 0, background: 'var(--bg-secondary)', color: 'var(--text-muted)', minWidth: 40 }}>#</th>
              {header.map((h, i) => (
                <th key={i} style={{ padding: '4px 8px', borderBottom: '2px solid var(--border)', textAlign: 'left', position: 'sticky', top: 0, background: 'var(--bg-secondary)', whiteSpace: 'nowrap' }}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {body.map((row, ri) => (
              <tr key={ri}>
                <td className="ws-spreadsheet-rownum" style={{ padding: '2px 8px', borderBottom: '1px solid var(--border)', color: 'var(--text-muted)', fontSize: '0.9em' }}>{ri + 2}</td>
                {row.map((cell, ci) => (
                  <td key={ci} style={{ padding: '2px 8px', borderBottom: '1px solid var(--border)', whiteSpace: 'nowrap' }}>{cell}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
};
