import { Search } from "lucide-react";

interface SearchBoxProps {
  value: string;
  onChange: (value: string) => void;
  /** Accessible name ("Search symbol"). */
  label: string;
  placeholder: string;
}

/**
 * Search input in a pill. The input has no outline of its own (it would sit awkwardly inside the
 * pill), so the whole pill shows keyboard focus instead, via focus-within. Its border uses
 * input-border (3:1) like every other input, so the field's edge is visible (WCAG 1.4.11).
 */
export function SearchBox({ value, onChange, label, placeholder }: SearchBoxProps) {
  return (
    <label className="flex h-6 items-center gap-1 rounded border border-input-border bg-bg px-1.5 focus-within:border-primary focus-within:ring-1 focus-within:ring-primary">
      <Search size={12} aria-hidden="true" className="text-muted" />
      <span className="sr-only">{label}</span>
      <input
        type="search"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className="num w-40 bg-transparent text-[12px] outline-none placeholder:text-muted"
      />
    </label>
  );
}
