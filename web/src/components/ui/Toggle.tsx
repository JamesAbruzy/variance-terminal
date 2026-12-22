interface ToggleProps {
  checked: boolean;
  onChange?: (checked: boolean) => void;
  label: string;
  disabled?: boolean;
}

/**
 * On/off switch, like the ON column of the grid table in the reference. Uses role="switch" so
 * screen readers announce it as on/off rather than as a checkbox.
 *
 * The off state must be as easy to see as the on state (these become the grid ON and arm
 * switches): a 3:1 track border (input-border) and a grey knob, like the reference's dark
 * off-knob. A white knob on the light panel would be almost invisible (about 1.1:1).
 */
export function Toggle({ checked, onChange, label, disabled = false }: ToggleProps) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange?.(!checked)}
      className={`relative inline-flex h-3.5 w-6 shrink-0 items-center rounded-full border transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
        checked ? "border-primary bg-primary" : "border-input-border bg-panel"
      }`}
    >
      <span
        aria-hidden="true"
        className={`inline-block h-2.5 w-2.5 rounded-full transition-transform ${
          checked ? "translate-x-[11px] bg-white shadow" : "translate-x-[1px] bg-muted"
        }`}
      />
    </button>
  );
}
