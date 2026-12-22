export type DotTone = "green" | "amber" | "red" | "grey";

const TONE_CLASSES: Record<DotTone, string> = {
  green: "bg-ok",
  amber: "bg-warn",
  red: "bg-danger",
  grey: "bg-idle",
};

interface StatusDotProps {
  tone: DotTone;
  /** Spoken by screen readers; colour alone must not carry the meaning. */
  label?: string;
}

/** A small coloured status dot. */
export function StatusDot({ tone, label }: StatusDotProps) {
  return (
    <span
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
      data-tone={tone}
      className={`inline-block h-2 w-2 shrink-0 rounded-full ${TONE_CLASSES[tone]}`}
    />
  );
}
