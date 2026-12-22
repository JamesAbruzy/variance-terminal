import type { ButtonHTMLAttributes } from "react";

type Variant = "primary" | "secondary" | "danger" | "ghost";

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  /** "sm" for buttons inside dense table rows (Edit / Cancel / Delete). */
  size?: "md" | "sm";
}

const SIZE_CLASSES = {
  md: "h-6 px-2 text-[12px]",
  sm: "h-5 px-1.5 text-[11px]",
} as const;

// Solid buttons use the *-fill tokens, which are dark enough for white 12px text (WCAG AA 4.5:1)
// in both themes. Hover darkens rather than lightens, so hovering never lowers that contrast.
const VARIANT_CLASSES: Record<Variant, string> = {
  primary: "border-primary-fill bg-primary-fill text-white hover:brightness-90",
  secondary: "border-border bg-bg text-text hover:bg-panel",
  danger: "border-danger-fill bg-danger-fill text-white hover:brightness-90",
  ghost: "border-transparent bg-transparent text-muted hover:text-text",
};

/** Compact button. Primary = solid blue (e.g. "+ Add account"); secondary = thin border. */
export function Button({
  variant = "secondary",
  size = "md",
  className = "",
  type,
  ...rest
}: ButtonProps) {
  return (
    <button
      // Default to type="button" so a button inside a form never submits it by accident.
      type={type ?? "button"}
      className={`inline-flex items-center gap-1 rounded border font-medium whitespace-nowrap disabled:cursor-not-allowed disabled:opacity-50 ${SIZE_CLASSES[size]} ${VARIANT_CLASSES[variant]} ${className}`}
      {...rest}
    />
  );
}
