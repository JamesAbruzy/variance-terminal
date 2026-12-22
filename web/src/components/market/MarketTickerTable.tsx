import { Link } from "react-router";
import type { MarketListing, MarketTicker, MarketType, VenueId } from "../../api/types";
import { DASH, formatAgo, formatUsd } from "../../lib/format";
import { chartPath, formatMarketPrice, marketTypeLabel } from "../../lib/markets";
import { venueName } from "../../lib/venues";
import { InfoTip } from "../ui/InfoTip";
import { DifferentCoinTag } from "./DifferentCoinTag";
import { FundingCell, Funding1hCell } from "./FundingCells";

/** One market row: what it is, plus its latest ticker (undefined while none has arrived). */
export interface TickerTableRow {
  venue: VenueId;
  symbol: string;
  marketType: MarketType;
  /** Spot quote asset, or the perp's settle asset. */
  quote: string;
  ticker: MarketTicker | undefined;
  /** The market's listing, for showing the mid at its tick precision; undefined = as given. */
  market?: MarketListing;
  /**
   * The engine's note when this market is NOT the same coin as the same ticker on other venues
   * (`asset_note` of the watchlist entry or the market listing, e.g. Binance's PRL); shown as a
   * "different coin" tag.
   */
  assetNote?: string | null;
}

interface Column {
  label: string;
  /** One sentence for the column's ⓘ; none for self-explaining columns. */
  tip?: string;
  numeric: boolean;
}

const TICKER_COLUMNS: readonly Column[] = [
  { label: "SYMBOL", numeric: false },
  { label: "VENUE", numeric: false },
  {
    label: "TYPE",
    numeric: false,
    tip: "Perp · USDT and Perp · USDC are perpetual futures settled in that coin; Spot is the coin itself.",
  },
  {
    label: "MID",
    numeric: true,
    tip: "Halfway between the best bid and ask, from a fresh order book when the engine has one, otherwise the venue's own figure.",
  },
  {
    label: "SPREAD",
    numeric: true,
    tip: "Best ask minus best bid, in basis points of the mid (1 bps = 0.01%).",
  },
  {
    label: "24H VOL",
    numeric: true,
    tip: "Value traded over the last 24 hours, in the settle or quote coin (USDT or USDC).",
  },
  {
    label: "FUNDING 1H",
    numeric: true,
    tip: "Funding rate per hour, so venues with different funding intervals can be compared; positive means longs pay shorts.",
  },
  {
    label: "FUNDING",
    numeric: true,
    tip: "The venue's own current funding rate for its funding interval (an estimate until the interval ends).",
  },
  {
    label: "UPDATED",
    numeric: true,
    tip: "How long ago the venue produced these values.",
  },
];

const TH = "h-7 px-2 text-[10px] font-semibold tracking-[.06em] whitespace-nowrap text-muted";

interface MarketTickerTableProps {
  rows: readonly TickerTableRow[];
  /** Age of a server timestamp in ms without trusting clock sync (EngineView.ageOf). */
  ageOf: (iso: string | null) => number | null;
  /** Shown in the table body when there are no rows. */
  emptyMessage: string;
}

/** The Market Overview table: one row per market, every value the engine's own string. */
export function MarketTickerTable({ rows, ageOf, emptyMessage }: MarketTickerTableProps) {
  return (
    <table className="w-full border-collapse text-[12px]">
      <thead className="bg-panel">
        <tr>
          {TICKER_COLUMNS.map((col) => (
            <th
              key={col.label}
              scope="col"
              className={`${TH} ${col.numeric ? "text-right" : "text-left"}`}
            >
              <span className="inline-flex items-center gap-1">
                {col.label}
                {col.tip ? (
                  <InfoTip text={col.tip} label={`About the ${col.label.toLowerCase()} column`} />
                ) : null}
              </span>
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.length === 0 ? (
          <tr className="border-t border-border">
            <td colSpan={TICKER_COLUMNS.length} className="h-9 px-2 text-left text-muted">
              <span className="sticky left-2 inline-block">{emptyMessage}</span>
            </td>
          </tr>
        ) : (
          rows.map((row) => {
            const t = row.ticker;
            const age = t ? ageOf(t.ts) : null;
            return (
              <tr key={`${row.venue}|${row.symbol}`} className="h-7 border-t border-border">
                <td className="px-2 whitespace-nowrap">
                  <Link
                    to={chartPath(row.venue, row.symbol)}
                    title={`Open the ${row.symbol} chart on ${venueName(row.venue)}`}
                    className="num font-semibold text-text hover:text-primary hover:underline"
                  >
                    {row.symbol}
                  </Link>
                  {row.assetNote ? (
                    <DifferentCoinTag note={row.assetNote} venue={row.venue} symbol={row.symbol} />
                  ) : null}
                </td>
                <td className="px-2 whitespace-nowrap">{venueName(row.venue)}</td>
                <td className="px-2 whitespace-nowrap text-muted">
                  {marketTypeLabel(row.marketType, row.quote)}
                </td>
                <td className="num px-2 text-right whitespace-nowrap">
                  {formatMarketPrice(t?.mid ?? null, row.market)}
                </td>
                <td className="num px-2 text-right whitespace-nowrap">
                  {t?.spread_bps ? `${t.spread_bps} bps` : DASH}
                </td>
                <td className="num px-2 text-right whitespace-nowrap">
                  {formatUsd(t?.volume_24h_quote ?? null, { compact: true })}
                </td>
                <td className="num px-2 text-right whitespace-nowrap">
                  <Funding1hCell
                    funding={t?.funding ?? null}
                    venue={row.venue}
                    symbol={row.symbol}
                  />
                </td>
                <td className="num px-2 text-right whitespace-nowrap">
                  <FundingCell funding={t?.funding ?? null} />
                </td>
                <td className="num px-2 text-right whitespace-nowrap text-muted">
                  {age === null ? DASH : formatAgo(age)}
                </td>
              </tr>
            );
          })
        )}
      </tbody>
    </table>
  );
}
