import { pageTitle } from "../lib/pageTitle";
import { useEngineView } from "../lib/useEngineView";
import { useNow } from "../lib/useNow";

/**
 * Sets the browser tab title of a signed-in page, e.g. "Grid trading · Terminal", or
 * "LIVE · Grid trading · Terminal" in live mode. The mode comes from the same engine view as the
 * header's PAPER / LIVE TRADING badge, so the two always agree.
 *
 * React 19 moves a <title> rendered anywhere into <head> (and takes it out again on unmount), so
 * this needs no effect or cleanup code.
 */
export function PageTitle({ title }: { title: string }) {
  const now = useNow(1000);
  const mode = useEngineView(now).tradingMode;
  // One template string: React wants a <title>'s children to be a single string.
  return <title>{pageTitle(title, mode)}</title>;
}
