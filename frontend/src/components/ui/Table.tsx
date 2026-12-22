import React, { type ReactNode } from 'react';
import { FileText } from 'lucide-react';
import { LoadingState } from './LoadingState';

export interface TableColumn<T = any> {
  readonly header: string;
  readonly headerContent?: ReactNode;
  readonly accessor?: keyof T | ((row: T) => ReactNode);
  readonly className?: string;
  readonly headerClassName?: string;
  readonly sticky?: 'left' | 'right';
  readonly render?: (row: T) => ReactNode;
}

export interface TableProps<T = any> {
  readonly columns: TableColumn<T>[];
  readonly data: T[];
  readonly keyExtractor: (row: T) => string | number;
  readonly emptyMessage?: string;
  readonly emptySubMessage?: string;
  readonly emptyIcon?: ReactNode;
  readonly loading?: boolean;
  readonly stickyEdgeColumns?: boolean;
  readonly onRowClick?: (row: T) => void;
  readonly rowClassName?: string | ((row: T) => string);
  readonly className?: string;
  /** Makes the horizontal scroll area a focusable, labelled region so keyboard users can scroll it. */
  readonly scrollRegionLabel?: string;
}

function Table<T = any>({
  columns,
  data,
  keyExtractor,
  emptyMessage = 'No data found',
  emptySubMessage,
  emptyIcon = <FileText className="w-10 h-10 text-fg-faint2 dark:text-fg-faint2-dark" />,
  loading = false,
  stickyEdgeColumns = false,
  onRowClick,
  rowClassName = 'hover:bg-surface-tint dark:hover:bg-surface-tint-dark',
  className = '',
  scrollRegionLabel,
}: TableProps<T>) {
  const getRowClassName = (row: T): string => {
    if (typeof rowClassName === 'function') {
      return rowClassName(row);
    }
    return rowClassName;
  };

  const getCellValue = (row: T, column: TableColumn<T>): ReactNode => {
    if (column.render) {
      return column.render(row);
    }
    
    if (typeof column.accessor === 'function') {
      return column.accessor(row);
    }
    
    if (column.accessor) {
      return row[column.accessor] as ReactNode;
    }
    
    return null;
  };

  if (loading) {
    return (
      <LoadingState variant="section" message="Loading..." />
    );
  }

  return (
    <div className={`bg-surface border border-line rounded-lg overflow-visible dark:bg-surface-dark dark:border-line-dark ${className}`}>
      <div
        className={`${stickyEdgeColumns ? 'overflow-x-auto' : 'overflow-x-auto overflow-visible'}${scrollRegionLabel ? ' focus:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:focus-visible:ring-focus-dark' : ''}`}
        {...(scrollRegionLabel ? { role: 'region', 'aria-label': scrollRegionLabel, tabIndex: 0 } : {})}
      >
        <table className="min-w-full divide-y divide-line dark:divide-line-dark">
          <thead className="bg-tableCab dark:bg-tableCab-dark">
            <tr>
              {columns.map((column, index) => (
                <th
                  key={column.header}
                  className={`${stickyEdgeColumns && (index === 0 || column.sticky === 'left') ? 'sticky left-0 z-20 bg-tableCab dark:bg-tableCab-dark' : ''} ${stickyEdgeColumns && column.sticky === 'right' ? 'sticky right-0 z-20 bg-tableCab dark:bg-tableCab-dark' : ''} px-6 py-3 ${/\btext-(left|center|right)\b/.test(column.headerClassName ?? '') ? '' : 'text-left'} text-[11px] font-medium text-fg-tertiary uppercase tracking-[0.05em] dark:text-fg-tertiary-dark ${column.headerClassName ?? ''}`}
                >
                  {column.headerContent ?? column.header}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="bg-surface divide-y divide-line text-sm text-fg dark:bg-surface-dark dark:divide-line-dark dark:text-fg-dark">
            {data.length === 0 ? (
              <tr>
                <td colSpan={columns.length} className="px-6 py-8 text-center">
                  <div className="text-fg-tertiary dark:text-fg-tertiary-dark">
                    <div className="text-4xl mb-4 flex justify-center">{emptyIcon}</div>
                    <p className="font-display text-lg font-normal tracking-[-0.02em] text-fg dark:text-fg-dark">{emptyMessage}</p>
                    {emptySubMessage && (
                      <p className="text-sm mt-1">{emptySubMessage}</p>
                    )}
                  </div>
                </td>
              </tr>
            ) : (
              data.map((row) => {
                const rowClasses = getRowClassName(row);
                return (
                  <tr
                    key={keyExtractor(row)}
                    className={`${rowClasses} ${stickyEdgeColumns ? 'group' : ''}`}
                    onClick={onRowClick ? () => onRowClick(row) : undefined}
                    style={onRowClick ? { cursor: 'pointer' } : undefined}
                  >
                    {columns.map((column, index) => (
                      <td
                        key={column.header}
                        className={`${stickyEdgeColumns ? 'group-hover:bg-surface-tint dark:group-hover:bg-surface-tint-dark' : ''} ${stickyEdgeColumns && (index === 0 || column.sticky === 'left') ? 'sticky left-0 z-10 bg-surface dark:bg-surface-dark' : ''} ${stickyEdgeColumns && column.sticky === 'right' ? 'sticky right-0 z-10 bg-surface dark:bg-surface-dark' : ''} ${stickyEdgeColumns && (index === 0 || column.sticky === 'left' || column.sticky === 'right') ? rowClasses : ''} ${column.className || 'px-6 py-4 whitespace-nowrap'}`}
                      >
                        {getCellValue(row, column)}
                      </td>
                    ))}
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default Table;
