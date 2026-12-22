import { useState, useCallback, useRef } from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

interface TagInputProps {
  readonly id?: string;
  readonly tags: string[];
  readonly onChange: (tags: string[]) => void;
  readonly maxTags?: number;
  readonly placeholder?: string;
  readonly disabled?: boolean;
  /** Keep the typed case (default lowercases every tag, which suits labels but not case-sensitive values). */
  readonly preserveCase?: boolean;
  /** Accessible name of the text input when there is no visible label tied to `id`. */
  readonly ariaLabel?: string;
  /** Marks the text input as invalid (error shown by the parent). */
  readonly ariaInvalid?: boolean;
  /** Ids of the elements that describe the input (errors, warnings). */
  readonly ariaDescribedBy?: string;
}

/**
 * Tag input component — type text and press Enter to add tags as removable pills.
 */
export function TagInput({
  id,
  tags,
  onChange,
  maxTags = 5,
  placeholder,
  disabled = false,
  preserveCase = false,
  ariaLabel,
  ariaInvalid,
  ariaDescribedBy,
}: TagInputProps) {
  const { t } = useTranslation('common');
  const [inputValue, setInputValue] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);
  /** Screen-reader message, only for the limit being reached and for removals (not on every change). */
  const [announcement, setAnnouncement] = useState('');

  const addTag = useCallback(
    (value: string) => {
      if (disabled) return;
      const trimmed = preserveCase ? value.trim() : value.trim().toLowerCase();
      if (!trimmed) return;
      if (tags.length >= maxTags) return;
      if (tags.includes(trimmed)) return;

      onChange([...tags, trimmed]);
      setInputValue('');
      setAnnouncement(tags.length + 1 >= maxTags ? t('tagInput.maxReached') : '');
    },
    [tags, maxTags, onChange, disabled, preserveCase, t],
  );

  const removeTag = useCallback(
    (index: number) => {
      if (disabled) return;
      setAnnouncement(t('tagInput.removed', { tag: tags[index] }));
      onChange(tags.filter((_, i) => i !== index));
      inputRef.current?.focus();
    },
    [tags, onChange, disabled, t],
  );

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLInputElement>) => {
      if (disabled) return;
      if (e.key === 'Enter') {
        e.preventDefault();
        addTag(inputValue);
      } else if (e.key === 'Backspace' && !inputValue && tags.length > 0) {
        removeTag(tags.length - 1);
      }
    },
    [inputValue, tags, addTag, removeTag, disabled],
  );

  const atLimit = tags.length >= maxTags;

  return (
    <div>
      <div
        className={`flex flex-wrap items-center gap-2 w-full px-3 py-2 text-sm border rounded-lg focus-within:outline-none focus-within:ring-2 focus-within:ring-focus dark:border-line-strong-dark dark:focus-within:ring-focus-dark ${ariaInvalid ? 'border-error dark:border-error-dark' : ''} ${
          disabled ? 'bg-surface-hover text-fg-tertiary cursor-not-allowed dark:bg-surface-hover-dark dark:text-fg-tertiary-dark' : 'bg-surface text-fg dark:bg-surface-dark dark:text-fg-dark'
        }`}
      >
        {tags.map((tag, idx) => (
          <span
            key={tag}
            className={`inline-flex items-center gap-1 text-sm px-2.5 py-0.5 rounded-full ${
              disabled ? 'bg-surface-hover text-fg-tertiary cursor-not-allowed dark:bg-surface-hover-dark dark:text-fg-tertiary-dark' : 'text-bronze dark:text-bronze-dark font-medium bg-bronze-bg-soft dark:bg-bronze-bg-soft-dark'
            }`}
          >
            {tag}
            {!disabled && (
              <button
                type="button"
                onClick={() => removeTag(idx)}
                className="ml-0.5 rounded-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent text-bronze dark:text-bronze-dark font-medium bg-bronze-bg-soft dark:bg-bronze-bg-soft-dark"
                aria-label={t('tagInput.removeTag', { tag })}
              >
                <X className="w-3 h-3" aria-hidden="true" />
              </button>
            )}
          </span>
        ))}
        <input
          id={id}
          ref={inputRef}
          type="text"
          aria-label={ariaLabel}
          aria-invalid={ariaInvalid || undefined}
          aria-describedby={ariaDescribedBy}
          value={inputValue}
          onChange={(e) => setInputValue(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={tags.length === 0 && !atLimit ? (placeholder ?? t('tagInput.placeholder')) : ''}
          disabled={disabled}
          readOnly={!disabled && atLimit}
          className="flex-1 min-w-[120px] border-none outline-none text-sm bg-transparent p-0 text-fg dark:text-fg-dark placeholder:text-fg-faint dark:placeholder:text-fg-faint-dark disabled:cursor-not-allowed disabled:text-fg-tertiary dark:disabled:text-fg-tertiary-dark read-only:cursor-default"
        />
      </div>
      <p role="status" className="sr-only">{announcement}</p>
      <p className="text-xs text-fg-secondary mt-1 dark:text-fg-secondary-dark">
        {t('tagInput.count', { count: tags.length, max: maxTags })}
        {atLimit ? ` (${t('tagInput.maxReached')})` : ` — ${t('tagInput.pressEnter')}`}
      </p>
    </div>
  );
}

export default TagInput;
