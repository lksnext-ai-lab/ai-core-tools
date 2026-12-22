import { useId, useState, type ReactNode } from 'react';
import { ChevronDown } from 'lucide-react';

export interface ExpansionDetailsProps {
  readonly header: ReactNode;
  readonly headerStart?: ReactNode;
  readonly headerExtra?: ReactNode;
  readonly children: ReactNode;
  readonly defaultOpen?: boolean;
  /** Controlled state: when set, the parent owns it (use with `onOpenChange`). */
  readonly open?: boolean;
  readonly onOpenChange?: (open: boolean) => void;
}

/** Collapsible section used to group related content, e.g. in CrawlPolicyForm. */
export function ExpansionDetails({
  header, headerStart, headerExtra, children, defaultOpen = true, open, onOpenChange,
}: Readonly<ExpansionDetailsProps>) {
  const [innerOpen, setInnerOpen] = useState(defaultOpen);
  const isOpen = open ?? innerOpen;
  const contentId = useId();

  const toggle = () => {
    const next = !isOpen;
    if (open === undefined) setInnerOpen(next);
    onOpenChange?.(next);
  };

  return (
    <div className="overflow-hidden rounded-md border border-line dark:border-line-dark">
      <div className="flex items-center gap-3 bg-tableCab px-4 py-3 dark:bg-tableCab-dark">
        {headerStart}
        <button
          type="button"
          aria-expanded={isOpen}
          aria-controls={contentId}
          onClick={toggle}
          className="min-h-9 min-w-0 flex-1 rounded-md text-left font-medium text-fg focus:outline-none focus-visible:ring-2 focus-visible:ring-focus dark:text-fg-dark dark:focus-visible:ring-focus-dark"
        >
          {header}
        </button>
        {headerExtra}
        <span aria-hidden="true" className="flex h-9 w-9 shrink-0 items-center justify-center text-fg dark:text-fg-dark">
          <ChevronDown
            className={`h-4 w-4 shrink-0 transition-transform motion-reduce:transition-none ${isOpen ? 'rotate-180' : ''}`}
          />
        </span>
      </div>
      <div
        id={contentId}
        hidden={!isOpen}
        className="space-y-4 border-t border-line p-4 dark:border-line-dark"
      >
        {children}
      </div>
    </div>
  );
}

export default ExpansionDetails;
