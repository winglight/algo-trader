import { ChangeEvent, useEffect, useMemo, useState } from 'react';

import type { ScannerFilterDefinition } from '@features/dashboard/types';

const COMBOBOX_THRESHOLD = 30;
const MAX_SUGGESTIONS = 100;

const displayLabel = (definition: ScannerFilterDefinition): string => {
  const label = typeof definition.label === 'string' ? definition.label.trim() : '';
  return label || definition.key;
};

const normalise = (value: string): string => value.trim();

const toLower = (value: string): string => normalise(value).toLowerCase();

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

  const [inputValue, setInputValue] = useState('');
  const [searchTerm, setSearchTerm] = useState('');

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
    const definition = definitionIndex.get(trimmed);
    if (definition) {
      const label = displayLabel(definition);
      setInputValue(label);
      setSearchTerm(label);
      return;
    }
    setInputValue(trimmed);
    setSearchTerm(trimmed);
  }, [useCombobox, value, definitionIndex]);

  const filteredDefinitions = useMemo(() => {
    if (!useCombobox) {
      return definitions;
    }
    const query = toLower(searchTerm);
    if (query.length < 3) {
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

  const handleSelectChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const nextValue = normalise(event.target.value);
    onChange(nextValue);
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
      return;
    }
    const definition = definitionIndex.get(trimmed);
    if (definition) {
      const label = displayLabel(definition);
      setInputValue(label);
      setSearchTerm(label);
      onChange(definition.key);
      return;
    }
    for (const candidate of definitionIndex.values()) {
      if (displayLabel(candidate).toLowerCase() === trimmed.toLowerCase()) {
        const label = displayLabel(candidate);
        setInputValue(label);
        setSearchTerm(label);
        onChange(candidate.key);
        return;
      }
    }
    onChange(trimmed);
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

  return (
    <>
      <input
        id={id}
        className={className}
        value={inputValue}
        onChange={handleInputChange}
        disabled={disabled}
        placeholder={placeholder}
        list={listId}
        autoComplete="off"
        aria-label={ariaLabel}
        aria-describedby={ariaDescribedBy}
      />
      <datalist id={listId}>
        {optionsToRender.map((definition) => {
          const label = displayLabel(definition);
          return <option key={`filter-${definition.key}`} value={definition.key} label={label} />;
        })}
      </datalist>
    </>
  );
}
