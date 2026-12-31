import { describe, expect, it } from 'vitest';

import { findRenamedFiles } from '../../src/utils/storedNames';

const renamed = (original: string, stored: string) => ({ original, stored });

describe('findRenamedFiles', () => {
  it('reports nothing when every file kept its name', () => {
    expect(findRenamedFiles(['a.pdf', 'b.txt'], ['a.pdf', 'b.txt'])).toEqual([]);
  });

  it('pairs the same name sent twice', () => {
    expect(findRenamedFiles(['a.pdf', 'a.pdf'], ['a.pdf', 'a-2.pdf'])).toEqual([renamed('a.pdf', 'a-2.pdf')]);
  });

  it('does not pair a failed file with the stored name of another', () => {
    expect(findRenamedFiles(['a.pdf', 'a-2.pdf'], ['a-2.pdf'], ['a.pdf'])).toEqual([]);
  });

  it('skips failed files between renamed ones', () => {
    expect(findRenamedFiles(['a.pdf', 'x.png', 'b.pdf'], ['a-2.pdf', 'b-3.pdf'], ['x.png'])).toEqual([
      renamed('a.pdf', 'a-2.pdf'),
      renamed('b.pdf', 'b-3.pdf'),
    ]);
  });

  it('handles one of two equal names failing', () => {
    expect(findRenamedFiles(['a.pdf', 'x.pdf', 'a.pdf'], ['x.pdf', 'a-2.pdf'], ['a.pdf'])).toEqual([
      renamed('a.pdf', 'a-2.pdf'),
    ]);
  });

  it('skips a file deleted while it was indexed, which is reported by its stored name', () => {
    expect(findRenamedFiles(['a.pdf', 'b.pdf'], ['b-2.pdf'], ['a-2.pdf'])).toEqual([renamed('b.pdf', 'b-2.pdf')]);
  });

  it('recognises a long name the server shortened', () => {
    const long = `${'a'.repeat(250)}.pdf`;
    const stored = `${'a'.repeat(196)}.pdf`;
    expect(findRenamedFiles([long], [stored])).toEqual([renamed(long, stored)]);
  });
});
