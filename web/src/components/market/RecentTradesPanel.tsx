import type { MarketListing } from "../../api/types";
import { useTrades } from "../../hooks/useMarketStream";
import { formatClockUtc, formatDecimal } from "../../lib/format";
import { priceDecimals, sizeDecimals } from "../../lib/markets";
import { SectionLabel } from "../ui/SectionLabel";

/** Trades listed (the store keeps the newest 100). */
export const TRADES_SHOWN = 30;

const TH = "px-2 py-1 text-[10px] font-semibold tracking-[.06em] text-muted";

/**
 * The newest trades, newest first: time (UTC), price coloured by the taker's side, size. Prices
 * and sizes are padded to the market's tick and lot decimals so the columns line up.
 */
export function RecentTradesPanel({ market }: { market: MarketListing }) {
  const { trades, error } = useTrades(market.venue, market.symbol);
  const newestFirst = trades.slice(-TRADES_SHOWN).reverse();
  const priceDp = priceDecimals(market, newestFirst[0]?.price ?? null);
  const sizeDp = sizeDecimals(market);

  return (
    <section
      aria-label="Recent trades"
      className="flex min-h-0 flex-col gap-1 rounded border border-border bg-bg p-2"
    >
      <SectionLabel tip="The newest trades on this market, newest first. Green: the taker bought (lifted the ask); red: the taker sold (hit the bid). Times are UTC.">
        Recent trades
      </SectionLabel>
      {error ? (
        <div role="alert" className="text-[12px] text-danger">
          {error.message}
        </div>
      ) : newestFirst.length === 0 ? (
        <div className="py-2 text-[12px] text-muted">Waiting for trades…</div>
      ) : (
        <div className="max-h-80 overflow-y-auto">
          <table className="w-full border-collapse text-[12px]">
            <thead className="sticky top-0 bg-bg">
              <tr>
                <th scope="col" className={`${TH} text-left`}>
                  TIME (UTC)
                </th>
                <th scope="col" className={`${TH} text-right`}>
                  PRICE
                </th>
                <th scope="col" className={`${TH} text-right`}>
                  SIZE
                </th>
              </tr>
            </thead>
            <tbody data-testid="trades">
              {newestFirst.map((t, i) => (
                // The venue's trade id keeps rows stable as new trades push in from the top; a
                // trade without one falls back to its position.
                <tr key={t.trade_id !== null ? `id:${t.trade_id}` : `at:${i}`} className="h-5">
                  <td className="num px-2 text-muted">{formatClockUtc(t.ts)}</td>
                  <td
                    className={`num px-2 text-right ${t.side === "buy" ? "text-ok" : "text-danger"}`}
                  >
                    {formatDecimal(t.price, priceDp)}
                    {/* Colour alone must not carry the meaning (WCAG 1.4.1). */}
                    <span className="sr-only"> {t.side}</span>
                  </td>
                  <td className="num px-2 text-right">{formatDecimal(t.size, sizeDp)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
