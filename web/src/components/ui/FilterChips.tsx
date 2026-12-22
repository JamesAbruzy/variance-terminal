export interface ChipOption<T extends string> {
  id: T;
  label: string;
  /** Optional hover text. */
  title?: string;
}

interface FilterChipsProps<T extends string> {
  /** Accessible name of the group ("Venue filter"). */
  label: string;
  options: readonly ChipOption<T>[];
  selected: T;
  onSelect: (id: T) => void;
}

/**
 * A row of toggle buttons where exactly one is on (venue filter, market type filter). Each button
 * reports its state with aria-pressed, so screen readers say "pressed".
 */
export function FilterChips<T extends string>({
  label,
  options,
  selected,
  onSelect,
}: FilterChipsProps<T>) {
  return (
    <div role="group" aria-label={label} className="flex flex-wrap items-center gap-1">
      {options.map((o) => (
        <button
          key={o.id}
          type="button"
          title={o.title}
          aria-pressed={selected === o.id}
          onClick={() => onSelect(o.id)}
          className={`h-6 rounded border px-2 text-[11px] whitespace-nowrap ${
            selected === o.id
              ? "border-primary bg-primary-soft font-semibold text-text"
              : "border-border bg-bg text-muted hover:text-text"
          }`}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}
