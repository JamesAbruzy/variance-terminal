import type { TradingMode } from "../api/types";
import { Pill } from "./ui/Pill";

/**
 * The always-visible trading mode badge (spec safety rule 4): PAPER is an amber fill, LIVE TRADING
 * a red border on a light red fill. While the mode is unknown (loading, engine unreachable) it
 * shows a grey "MODE …" so it never claims a mode it has not been told.
 */
export function ModeBadge({ mode }: { mode: TradingMode | null | undefined }) {
  if (mode === "paper") {
    return (
      <Pill tone="paper" title="Paper trading: fills are simulated, no real orders">
        PAPER
      </Pill>
    );
  }
  if (mode === "live") {
    return (
      <Pill tone="live" title="Live trading: real orders on real venues">
        LIVE TRADING
      </Pill>
    );
  }
  return (
    <Pill tone="neutral" title="Trading mode not known yet">
      MODE …
    </Pill>
  );
}
