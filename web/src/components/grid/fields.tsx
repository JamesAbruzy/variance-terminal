// The grid editor's inputs: a small uppercase label with its ⓘ, the control, and the field's
// message under it (Phase 3 §11.6). Decimal inputs are text inputs that keep exactly what was
// typed in the draft; the grid maths' validateDraft says what is wrong with it.

import { useId, type ReactNode } from "react";
import { decimalFromText, intFromText } from "../../lib/gridUi";
import { InfoTip } from "../ui/InfoTip";

const LABEL = "text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted uppercase";
const INPUT =
  "num h-6 w-full rounded border border-input-border bg-bg px-1.5 text-[12px] text-text aria-invalid:border-danger disabled:cursor-not-allowed disabled:opacity-60 read-only:bg-panel";

/** The ⓘ's accessible name: "About take profit" (lower case, so it is not spelled out). */
function tipLabelOf(label: string): string {
  return `About ${label.toLowerCase()}`;
}

interface ShellProps {
  id: string;
  label: string;
  tip: string;
  /** Overrides the ⓘ's name when two settings on the page share a label. */
  tipLabel?: string;
  error?: string | null;
  /** Shown right after the label's ⓘ (a slider's readout, a derived value). */
  readout?: ReactNode;
  className?: string;
  children: ReactNode;
}

/** Label + ⓘ + readout, then the control, then the field's message. */
export function FieldShell({
  id,
  label,
  tip,
  tipLabel,
  error,
  readout,
  className = "",
  children,
}: ShellProps) {
  return (
    <div className={`flex min-w-0 flex-col gap-0.5 ${className}`}>
      <div className="flex items-center gap-1">
        <label htmlFor={id} className={LABEL}>
          {label}
        </label>
        <InfoTip text={tip} label={tipLabel ?? tipLabelOf(label)} />
        {readout !== undefined ? (
          <span className="num ml-1 text-[11px] text-text">{readout}</span>
        ) : null}
      </div>
      {children}
      {error ? (
        <p id={`${id}-error`} className="m-0 text-[11px] text-danger">
          {error}
        </p>
      ) : null}
    </div>
  );
}

interface TextFieldProps {
  label: string;
  tip: string;
  tipLabel?: string;
  value: string;
  onChange: (text: string) => void;
  /** "bps", "USD", "x": shown inside the input's right edge. */
  unit?: string;
  placeholder?: string;
  error?: string | null;
  inputMode?: "decimal" | "numeric";
  readOnly?: boolean;
  disabled?: boolean;
  className?: string;
}

function TextField({
  label,
  tip,
  tipLabel,
  value,
  onChange,
  unit,
  placeholder,
  error,
  inputMode = "decimal",
  readOnly = false,
  disabled = false,
  className,
}: TextFieldProps) {
  const id = useId();
  return (
    <FieldShell
      id={id}
      label={label}
      tip={tip}
      tipLabel={tipLabel}
      error={error}
      className={className}
    >
      <div className="relative">
        <input
          id={id}
          type="text"
          inputMode={inputMode}
          autoComplete="off"
          spellCheck={false}
          value={value}
          placeholder={placeholder}
          readOnly={readOnly}
          disabled={disabled}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? `${id}-error` : undefined}
          onChange={(e) => onChange(e.target.value)}
          className={`${INPUT} ${unit ? "pr-9" : ""}`}
        />
        {unit ? (
          <span
            aria-hidden="true"
            className="pointer-events-none absolute top-1/2 right-1.5 -translate-y-1/2 text-[10px] text-muted"
          >
            {unit}
          </span>
        ) : null}
      </div>
    </FieldShell>
  );
}

type FieldBase = Omit<TextFieldProps, "value" | "onChange" | "inputMode">;

/** A decimal setting (bps, USD, a price). Empty means null when `nullable`. */
export function DecimalField({
  value,
  onChange,
  nullable = false,
  ...rest
}: FieldBase & {
  value: string | null;
  onChange: (value: string | null) => void;
  nullable?: boolean;
}) {
  return (
    <TextField
      {...rest}
      value={value ?? ""}
      onChange={(text) => onChange(decimalFromText(text, nullable))}
    />
  );
}

/** A whole-number setting. Empty means null when `nullable`. */
export function IntField({
  value,
  onChange,
  nullable = false,
  ...rest
}: FieldBase & {
  value: number | null;
  onChange: (value: number | null) => void;
  nullable?: boolean;
}) {
  return (
    <TextField
      {...rest}
      inputMode="numeric"
      // The draft may hold the raw text of an unfinished number (see intFromText).
      value={value === null ? "" : String(value)}
      onChange={(text) => onChange(intFromText(text, nullable))}
    />
  );
}

/** A slider from `min` to `max` with three end labels ("packed low · even · packed high"). */
export function SliderField({
  label,
  tip,
  value,
  min,
  max,
  onChange,
  readout,
  ends,
  disabled = false,
  note,
}: {
  label: string;
  tip: string;
  value: number;
  min: number;
  max: number;
  onChange: (value: number) => void;
  readout: string;
  /** Labels under the left end, the middle and the right end; none when omitted. */
  ends?: readonly [string, string, string];
  disabled?: boolean;
  /** Why the slider is disabled, or what it does not do yet. */
  note?: string;
}) {
  const id = useId();
  return (
    <FieldShell id={id} label={label} tip={tip} readout={readout}>
      <input
        id={id}
        type="range"
        min={min}
        max={max}
        step={1}
        value={value}
        disabled={disabled}
        aria-valuetext={readout}
        // A slider only produces whole numbers (integers may be JS numbers, rule 4).
        onChange={(e) => onChange(Number(e.target.value))}
        className="w-full accent-primary disabled:cursor-not-allowed disabled:opacity-50"
      />
      {ends ? (
        <div aria-hidden="true" className="flex justify-between text-[10px] text-muted">
          <span>{ends[0]}</span>
          <span>{ends[1]}</span>
          <span>{ends[2]}</span>
        </div>
      ) : null}
      {note ? <p className="m-0 text-[11px] text-muted">{note}</p> : null}
    </FieldShell>
  );
}

export interface SelectOption<T extends string> {
  value: T;
  label: string;
}

export function SelectField<T extends string>({
  label,
  tip,
  tipLabel,
  value,
  options,
  onChange,
  disabled = false,
  className,
}: {
  label: string;
  tip: string;
  tipLabel?: string;
  value: T;
  options: readonly SelectOption<T>[];
  onChange: (value: T) => void;
  disabled?: boolean;
  className?: string;
}) {
  const id = useId();
  return (
    <FieldShell id={id} label={label} tip={tip} tipLabel={tipLabel} className={className}>
      <select
        id={id}
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value as T)}
        className="h-6 w-full rounded border border-input-border bg-bg px-1 text-[12px] text-text disabled:opacity-60"
      >
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    </FieldShell>
  );
}

/** A checkbox with its label and ⓘ on one line. */
export function CheckboxField({
  label,
  tip,
  checked,
  onChange,
  hint,
}: {
  label: string;
  tip: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  hint?: string;
}) {
  const id = useId();
  return (
    <div className="flex flex-col gap-0.5">
      <div className="flex items-center gap-1.5">
        <input
          id={id}
          type="checkbox"
          checked={checked}
          onChange={(e) => onChange(e.target.checked)}
          className="h-3.5 w-3.5 accent-primary"
        />
        <label htmlFor={id} className="text-[12px] font-medium">
          {label}
        </label>
        <InfoTip text={tip} label={tipLabelOf(label)} />
      </div>
      {hint ? <p className="m-0 pl-5 text-[11px] text-muted">{hint}</p> : null}
    </div>
  );
}
