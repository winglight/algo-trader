import {
  ChangeEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent
} from 'react';

import clsx from 'clsx';

import type { ScannerFilterDefinition } from '@features/dashboard/types';

import styles from './FilterDefinitionSelector.module.css';

const COMBOBOX_THRESHOLD = 30;
const MAX_SUGGESTIONS = 100;
const MIN_QUERY_LENGTH = 2;

const displayLabel = (definition: ScannerFilterDefinition): string => {
  const label = typeof definition.label === 'string' ? definition.label.trim() : '';
  return label || definition.key;
};

const normalise = (value: string): string => value.trim();

const toLower = (value: string): string => normalise(value).toLowerCase();

const formatDefinitionMeta = (definition: ScannerFilterDefinition): string | null => {
  const parts: string[] = [];
  const typeLabel = typeof definition.type === 'string' ? definition.type.trim() : '';
  if (typeLabel) {
    parts.push(typeLabel.toUpperCase());
  }
  const hasMin = typeof definition.min === 'number';
  const hasMax = typeof definition.max === 'number';
  if (hasMin || hasMax) {
    const min = hasMin ? definition.min : '—';
    const max = hasMax ? definition.max : '—';
    parts.push(`范围 ${min} ~ ${max}`);
  }
  if (definition.required) {
    parts.push('必填');
  }
  return parts.length ? parts.join(' · ') : null;
};

const matchesDefinition = (definition: ScannerFilterDefinition, query: string): boolean => {
  if (!query) {
    return false;
  }
  const key = normalise(definition.key).toLowerCase();
  const label = displayLabel(definition).toLowerCase();
  return key.includes(query) || label.includes(query);
};

export interface FilterDefinitionSelectorProps {
  id: string;
  className?: string;
  definitions: ScannerFilterDefinition[];
  value: string;
  placeholder?: string;
  disabled?: boolean;
  'aria-label'?: string;
  'aria-describedby'?: string;
  onChange: (nextKey: string) => void;
  forceCombobox?: boolean;
}

export const FILTER_COMBOBOX_THRESHOLD = COMBOBOX_THRESHOLD;

export default function FilterDefinitionSelector({
  id,
  className,
  definitions,
  value,
  placeholder = '选择过滤字段',
  disabled = false,
  onChange,
  'aria-label': ariaLabel,
  'aria-describedby': ariaDescribedBy,
  forceCombobox = false
}: FilterDefinitionSelectorProps) {
  const useCombobox = forceCombobox || definitions.length > COMBOBOX_THRESHOLD;
  const listId = `${id}-options`;

  const containerRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLUListElement | null>(null);

  const definitionIndex = useMemo(() => {
    const entries = new Map<string, ScannerFilterDefinition>();
    for (const definition of definitions) {
      const key = normalise(definition.key);
      if (key && !entries.has(key)) {
        entries.set(key, { ...definition, key });
      }
    }
    return entries;
  }, [definitions]);

  const findDefinition = useCallback((input: string): ScannerFilterDefinition | null => {
    const trimmed = normalise(input);
    if (!trimmed) {
      return null;
    }
    const direct = definitionIndex.get(trimmed);
    if (direct) {
      return direct;
    }
    const lower = trimmed.toLowerCase();
    for (const candidate of definitionIndex.values()) {
      if (candidate.key.toLowerCase() === lower) {
        return candidate;
      }
      if (displayLabel(candidate).toLowerCase() === lower) {
        return candidate;
      }
    }
    return null;
  }, [definitionIndex]);

  const [inputValue, setInputValue] = useState('');
  const [searchTerm, setSearchTerm] = useState('');
  const [open, setOpen] = useState(false);
  const [highlightIndex, setHighlightIndex] = useState(-1);

  useEffect(() => {
    if (!useCombobox) {
      return;
    }
    const trimmed = normalise(value);
    if (!trimmed) {
      setInputValue('');
      setSearchTerm('');
      return;
    }
    const definition = findDefinition(trimmed);
    if (definition) {
      const label = displayLabel(definition);
      setInputValue(label);
      setSearchTerm(label);
      return;
    }
    setInputValue(trimmed);
    setSearchTerm(trimmed);
  }, [useCombobox, value, findDefinition]);

  const filteredDefinitions = useMemo(() => {
    if (!useCombobox) {
      return definitions;
    }
    const query = toLower(searchTerm);
    if (query.length < MIN_QUERY_LENGTH) {
      return [];
    }
    const result: ScannerFilterDefinition[] = [];
    for (const definition of definitions) {
      if (matchesDefinition(definition, query)) {
        result.push(definition);
        if (result.length >= MAX_SUGGESTIONS) {
          break;
        }
      }
    }
    return result;
  }, [useCombobox, definitions, searchTerm]);

  useEffect(() => {
    if (!useCombobox || !open) {
      return;
    }
    const handleClickOutside = (event: MouseEvent) => {
      if (!containerRef.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    window.addEventListener('mousedown', handleClickOutside);
    return () => {
      window.removeEventListener('mousedown', handleClickOutside);
    };
  }, [useCombobox, open]);

  useEffect(() => {
    if (!useCombobox) {
      return;
    }
    if (!open) {
      if (highlightIndex !== -1) {
        setHighlightIndex(-1);
      }
      return;
    }
    if (filteredDefinitions.length === 0) {
      if (highlightIndex !== -1) {
        setHighlightIndex(-1);
      }
      return;
    }
    if (highlightIndex < 0) {
      setHighlightIndex(0);
      return;
    }
    if (highlightIndex >= filteredDefinitions.length) {
      setHighlightIndex(filteredDefinitions.length - 1);
    }
  }, [useCombobox, open, filteredDefinitions, highlightIndex]);

  useEffect(() => {
    if (!useCombobox || !open) {
      return;
    }
    if (highlightIndex < 0) {
      return;
    }
    const list = listRef.current;
    const item = list?.children[highlightIndex] as HTMLElement | undefined;
    if (list && item) {
      const itemTop = item.offsetTop;
      const itemBottom = itemTop + item.offsetHeight;
      if (itemTop < list.scrollTop) {
        list.scrollTop = itemTop;
      } else if (itemBottom > list.scrollTop + list.clientHeight) {
        list.scrollTop = itemBottom - list.clientHeight;
      }
    }
  }, [useCombobox, open, highlightIndex, filteredDefinitions]);

  const handleSelectChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const nextValue = normalise(event.target.value);
    onChange(nextValue);
  };

  const handleOptionSelect = (definition: ScannerFilterDefinition) => {
    const label = displayLabel(definition);
    setInputValue(label);
    setSearchTerm(label);
    setOpen(false);
    setHighlightIndex(-1);
    onChange(definition.key);
  };

  const commitInput = () => {
    if (!useCombobox) {
      return;
    }
    const definition = findDefinition(inputValue);
    if (definition) {
      handleOptionSelect(definition);
      return;
    }
    const trimmed = normalise(inputValue);
    if (!trimmed) {
      onChange('');
      setInputValue('');
      setSearchTerm('');
      setOpen(false);
      setHighlightIndex(-1);
      return;
    }
    const current = findDefinition(value);
    if (current) {
      const label = displayLabel(current);
      setInputValue(label);
      setSearchTerm(label);
    } else {
      setInputValue(trimmed);
      setSearchTerm(trimmed);
    }
    setOpen(false);
    setHighlightIndex(-1);
  };

  const handleInputFocus = () => {
    if (!useCombobox) {
      return;
    }
    if (toLower(searchTerm).length >= MIN_QUERY_LENGTH) {
      setOpen(true);
    }
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (!useCombobox) {
      return;
    }
    const meetsThreshold = toLower(searchTerm).length >= MIN_QUERY_LENGTH;
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      if (!meetsThreshold) {
        return;
      }
      setOpen(true);
      setHighlightIndex((index) => {
        if (filteredDefinitions.length === 0) {
          return -1;
        }
        const next = Math.min(filteredDefinitions.length - 1, index + 1);
        return next < 0 ? 0 : next;
      });
      return;
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault();
      if (!meetsThreshold || filteredDefinitions.length === 0) {
        return;
      }
      setHighlightIndex((index) => {
        if (index <= 0) {
          return 0;
        }
        return index - 1;
      });
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      if (open && highlightIndex >= 0 && highlightIndex < filteredDefinitions.length) {
        handleOptionSelect(filteredDefinitions[highlightIndex]);
        return;
      }
      commitInput();
      return;
    }
    if (event.key === 'Escape') {
      if (open) {
        event.preventDefault();
        setOpen(false);
        setHighlightIndex(-1);
      }
    }
  };

  const handleInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    const raw = event.target.value;
    setInputValue(raw);
    setSearchTerm(raw);
    if (!useCombobox) {
      return;
    }
    const trimmed = normalise(raw);
    if (!trimmed) {
      onChange('');
      setOpen(false);
      setHighlightIndex(-1);
      return;
    }
    const meetsThreshold = toLower(raw).length >= MIN_QUERY_LENGTH;
    if (!meetsThreshold) {
      setOpen(false);
      setHighlightIndex(-1);
      return;
    }
    setOpen(true);
    const definition = findDefinition(trimmed);
    if (definition) {
      const label = displayLabel(definition);
      setInputValue(label);
      setSearchTerm(label);
      onChange(definition.key);
      setOpen(false);
      setHighlightIndex(-1);
    }
  };

  if (!useCombobox) {
    return (
      <select
        id={id}
        className={className}
        value={normalise(value)}
        onChange={handleSelectChange}
        disabled={disabled}
        aria-label={ariaLabel}
        aria-describedby={ariaDescribedBy}
      >
        <option value="">{placeholder}</option>
        {filteredDefinitions.map((definition) => (
          <option key={`filter-${definition.key}`} value={definition.key}>
            {displayLabel(definition)}
          </option>
        ))}
      </select>
    );
  }

  const optionsToRender = filteredDefinitions;
  const meetsThreshold = toLower(searchTerm).length >= MIN_QUERY_LENGTH;

  return (
    <div className={styles.comboboxContainer} ref={containerRef}>
      <input
        id={id}
        className={className}
        value={inputValue}
        onChange={handleInputChange}
        onFocus={handleInputFocus}
        onKeyDown={handleKeyDown}
        disabled={disabled}
        placeholder={placeholder}
        autoComplete="off"
        aria-label={ariaLabel}
        aria-describedby={ariaDescribedBy}
        aria-expanded={open}
        aria-controls={listId}
        aria-activedescendant={
          open && highlightIndex >= 0 ? `${listId}-option-${highlightIndex}` : undefined
        }
        role="combobox"
      />
      <ul
        id={listId}
        ref={listRef}
        className={clsx(styles.optionList, { [styles.optionListHidden]: !open })}
        role="listbox"
      >
        {optionsToRender.map((definition, index) => {
          const label = displayLabel(definition);
          const optionId = `${listId}-option-${index}`;
          const highlighted = index === highlightIndex;
          const meta = formatDefinitionMeta(definition);
          return (
            <li
              id={optionId}
              key={`filter-${definition.key}`}
              role="option"
              aria-selected={highlighted}
              className={clsx(styles.optionItem, { [styles.optionHighlighted]: highlighted })}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => handleOptionSelect(definition)}
            >
              <div className={styles.optionContent}>
                <div className={styles.optionHeader}>
                  <span className={styles.optionLabel}>{label}</span>
                  {definition.key !== label ? (
                    <span className={styles.optionHint}>{definition.key}</span>
                  ) : null}
                </div>
                {meta ? <div className={styles.optionMeta}>{meta}</div> : null}
                {definition.description ? (
                  <div className={styles.optionDescription}>{definition.description}</div>
                ) : null}
              </div>
            </li>
          );
        })}
        {open && optionsToRender.length === 0 ? (
          <li className={styles.emptyState} role="option" aria-disabled>
            {meetsThreshold
              ? '未找到匹配的过滤字段'
              : `输入至少 ${MIN_QUERY_LENGTH} 个字符检索过滤字段`}
          </li>
        ) : null}
      </ul>
    </div>
  );
}
