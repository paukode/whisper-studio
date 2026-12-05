import React from 'react';
import type { BlockedChange } from '@/types/versions';

export interface BlockedChangesListProps {
  /** One sentence above the list: what the operation does to these changes. */
  intro: string;
  items: BlockedChange[];
}

/**
 * The body of the dialog a versions operation shows when some changes
 * cannot be undone or restored (hooks/chatStream/versions): each change,
 * its file when it has one, and why.
 */
export const BlockedChangesList: React.FC<BlockedChangesListProps> = ({ intro, items }) => (
  <div className="blocked-changes">
    <p>{intro}</p>
    <ul className="blocked-changes-list">
      {items.map((item, i) => (
        <li key={`${item.label}-${item.path ?? ''}-${i}`}>
          <span className="blocked-changes-label">{item.label}</span>
          {item.path && <code className="blocked-changes-path">{item.path}</code>}
          <span className="blocked-changes-reason">{item.reason}</span>
        </li>
      ))}
    </ul>
  </div>
);
