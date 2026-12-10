import { describe, expect, it } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { CSVViewer } from './CSVViewer';

/** The cells of each table row, the row number column left out. */
function tableRows(): string[][] {
  return screen
    .getAllByRole('row')
    .map((row) => within(row).queryAllByRole('cell').slice(1).map((cell) => cell.textContent ?? ''))
    .filter((cells) => cells.length > 0);
}

const headers = () => screen.getAllByRole('columnheader').slice(1).map((h) => h.textContent);

describe('CSVViewer', () => {
  it('keeps a quoted field with a line break in one row, with the columns after it', () => {
    const content = [
      'name,address,postcode,city',
      'Ada Field,"12 Mill Lane',
      'Flat 3",AB1 2CD,Northtown',
      'Ben Hale,7 Quay Road,EF3 4GH,Southport',
      '',
    ].join('\n');
    render(<CSVViewer filePath="people.csv" content={content} />);

    expect(headers()).toEqual(['name', 'address', 'postcode', 'city']);
    expect(tableRows()).toEqual([
      ['Ada Field', '12 Mill Lane\nFlat 3', 'AB1 2CD', 'Northtown'],
      ['Ben Hale', '7 Quay Road', 'EF3 4GH', 'Southport'],
    ]);
    // One header and two records, not one row for each line of the file.
    expect(screen.getByText('3 rows')).toBeTruthy();
  });

  it('reads escaped quotes, separators in quotes, CRLF line ends and blank lines', () => {
    const content = 'item,note\r\n"bolt, M6","said ""tight"""\r\n\r\n   \r\nnut,""\r\n';
    render(<CSVViewer filePath="parts.csv" content={content} />);

    expect(tableRows()).toEqual([
      ['bolt, M6', 'said "tight"'],
      ['nut', ''],
    ]);
  });

  it('splits a TSV file on tabs and leaves its commas alone', () => {
    render(<CSVViewer filePath="cities.tsv" content={'city\tnote\nNorthtown\t"hills,\nriver"\n'} />);

    expect(headers()).toEqual(['city', 'note']);
    expect(tableRows()).toEqual([['Northtown', 'hills,\nriver']]);
  });

  it('shows the last record of a file that ends inside a quoted field', () => {
    render(<CSVViewer filePath="cut.csv" content={'a,b\n1,"open\nand cut off'} />);

    expect(tableRows()).toEqual([['1', 'open\nand cut off']]);
  });

  it('reads a quote in the middle of a field as text and keeps the rows after it', () => {
    const content = 'item,size,qty\nscrew,5" long,10\nnail,3,20\nbolt,8" x 2",30\n';
    render(<CSVViewer filePath="stock.csv" content={content} />);

    expect(tableRows()).toEqual([
      ['screw', '5" long', '10'],
      ['nail', '3', '20'],
      ['bolt', '8" x 2"', '30'],
    ]);
    expect(screen.getByText('4 rows')).toBeTruthy();
  });
});
