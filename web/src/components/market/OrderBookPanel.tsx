import type { BookLevelTuple, MarketListing, MarketTicker } from "../../api/types";
import { useBook } from "../../hooks/useMarketStream";
import { DASH, formatAgo, formatDecimal } from "../../lib/format";
import { priceDecimals, sizeDecimals } from "../../lib/markets";
import { useEngineView } from "../../lib/useEngineView";
import { useNow } from "../../lib/useNow";
import { VENUE_WORD, venueTone } from "../../lib/venues";
import { SectionLabel } from "../ui/SectionLabel";

/**
 * Levels shown per side. The engine sends up to 50 (the browser subscribes at depth 50 for the
 * grid editor's exit-slippage walk, D-086; Hyperliquid sends 20); this panel shows the best 10.
 */
export const BOOK_LEVELS_SHOWN = 10;

const TH = "px-2 py-1 text-[10px] font-semibold tracking-[.06em] text-muted";

/** Decimals for the price and size columns (null = show the value as given). */
interface BookDecimals {
  price: number | null;
  size: number | null;
}

function LevelRow({
  level,
  side,
  decimals,
}: {
  level: BookLevelTuple;
  side: "bid" | "ask";
  decimals: BookDecimals;
}) {
  const [price, size] = level;
  return (
    <tr className="h-5">
      <td className={`num px-2 ${side === "bid" ? "text-ok" : "text-danger"}`}>
        {formatDecimal(price, decimals.price)}
      </td>
      <td className="num px-2 text-right">{formatDecimal(size, decimals.size)}</td>
    </tr>
  );
}

/**
 * The live order book: the 10 best asks above the 10 best bids, best prices meeting in the
 * middle, with the engine's mid and spread between them. Every value is the engine's string,
 * padded to the market's precision (tick and lot decimals) so the columns line up; never rounded.
 */
export function OrderBookPanel({
  market,
  ticker,
}: {
  market: MarketListing;
  /** Source of the mid / spread line (computed by the engine, D-063). */
  ticker: MarketTicker | undefined;
}) {
  const { book, error } = useBook(market.venue, market.symbol);
  const now = useNow(1000);
  const view = useEngineView(now);
  // How long ago the engine received this book, measured without trusting the two clocks to agree
  // (EngineView.ageOf). A quiet market's book can be old and still correct, so age alone never
  // makes it stale (D-071); the venue's own health does (the header chips' rule, venueTone).
  const ageMs = book ? view.ageOf(book.received_at) : null;
  const health = view.venues.find((v) => v.id === market.venue);
  const stale = venueTone(health, health ? view.ageOf(health.last_heard_at) : null) !== "green";
  // Asks arrive best (lowest) first; reversed so the best ask sits just above the mid line.
  const asks = book ? book.asks.slice(0, BOOK_LEVELS_SHOWN).reverse() : [];
  const bids = book ? book.bids.slice(0, BOOK_LEVELS_SHOWN) : [];
  // One precision for the whole ladder, from the best price (Hyperliquid's significant-figure
  // limit makes it depend on the price's size).
  const ref = book?.bids[0]?.[0] ?? book?.asks[0]?.[0] ?? ticker?.mid ?? null;
  const decimals: BookDecimals = { price: priceDecimals(market, ref), size: sizeDecimals(market) };

  return (
    <section
      aria-label="Order book"
      className="flex flex-col gap-1 rounded border border-border bg-bg p-2"
    >
      <div className="flex items-center gap-2">
        <SectionLabel tip="The best asks (sellers, red) above the best bids (buyers, green), streamed live from the engine at most four times a second. 'stale' means the venue's connection is down or silent, so the book may be frozen.">
          Order book
        </SectionLabel>
        {book ? (
          <span data-testid="book-age" className="num ml-auto text-[11px] text-muted">
            updated {formatAgo(ageMs)}
            {stale ? (
              <span className="ml-1 font-sans font-semibold text-warn">{VENUE_WORD.amber}</span>
            ) : null}
          </span>
        ) : null}
      </div>
      {error ? (
        <div role="alert" className="text-[12px] text-danger">
          {error.message}
        </div>
      ) : !book ? (
        <div className="py-2 text-[12px] text-muted">Waiting for the order book…</div>
      ) : (
        <table className="w-full border-collapse text-[12px]">
          <thead>
            <tr>
              <th scope="col" className={`${TH} text-left`}>
                PRICE
              </th>
              <th scope="col" className={`${TH} text-right`}>
                SIZE
              </th>
            </tr>
          </thead>
          <tbody data-testid="book-asks">
            {asks.map((level) => (
              <LevelRow key={`a${level[0]}`} level={level} side="ask" decimals={decimals} />
            ))}
          </tbody>
          <tbody>
            <tr className="h-6 border-y border-border bg-panel">
              <td colSpan={2} className="num px-2 text-[11px] text-muted">
                mid{" "}
                <span className="font-semibold text-text">
                  {formatDecimal(ticker?.mid ?? null, decimals.price)}
                </span>
                {" · "}spread{" "}
                <span className="font-semibold text-text">
                  {ticker?.spread_bps ? `${ticker.spread_bps} bps` : DASH}
                </span>
              </td>
            </tr>
          </tbody>
          <tbody data-testid="book-bids">
            {bids.map((level) => (
              <LevelRow key={`b${level[0]}`} level={level} side="bid" decimals={decimals} />
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
