import type { ReactNode } from "react";

export type PillTone = "paper" | "live" | "neutral" | "ok" | "warn" | "danger";

const TONE_CLASSES: Record<PillTone, string> = {
  // PAPER: amber fill.
  paper: "border-paper-border bg-paper-bg text-paper-fg",
  // LIVE TRADING: full-strength red border on a light red tint, like the reference. The riskier
  // mode must look at least as loud as PAPER's amber fill. The full border keeps it apart from
  // the generic `danger` tone below. Not above 10%: the red text would fail AA in dark mode
  // (checked in theme.test.ts).
  live: "border-danger bg-danger/10 text-danger",
  neutral: "border-border bg-panel text-muted",
  ok: "border-ok/40 bg-ok/10 text-ok",
  warn: "border-warn/40 bg-warn/10 text-warn",
  danger: "border-danger/40 bg-danger/10 text-danger",
};

interface PillProps {
  tone: PillTone;
  children: ReactNode;
  className?: string;
  title?: string;
}

/** Small rounded badge. */
export function Pill({ tone, children, className = "", title }: PillProps) {
  return (
    <span
      title={title}
      className={`inline-flex h-5 items-center rounded-full border px-2 text-[11px] font-semibold tracking-[.04em] whitespace-nowrap uppercase ${TONE_CLASSES[tone]} ${className}`}
    >
      {children}
    </span>
  );
}
