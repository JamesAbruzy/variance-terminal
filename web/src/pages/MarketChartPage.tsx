// /market/chart?venue=<id>&symbol=<sym>&tf=<tf>: one market's candlestick chart, order book and
// recent trades. Loaded lazily (App.tsx), so the chart library is only downloaded when a chart
// is opened.

import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { useMarkets } from "../api/queries";
import type { MarketListing, MarketTicker, Timeframe, VenueId } from "../api/types";
import { CandleChart } from "../components/chart/CandleChart";
import { ChartToggles, OhlcReadout, TimeframeBar } from "../components/chart/ChartToolbar";
import type { ChartToggleState } from "../components/chart/ChartToolbar";
import { chartPriceFormat, toChartCandles } from "../components/chart/chartData";
import { OrderBookPanel } from "../components/market/OrderBookPanel";
import { RecentTradesPanel } from "../components/market/RecentTradesPanel";
import { PageHeading } from "../components/PagePlaceholder";
import { PageTitle } from "../components/PageTitle";
import { Button } from "../components/ui/Button";
import { SectionLabel } from "../components/ui/SectionLabel";
import { useChartCandles } from "../hooks/useChartCandles";
import { useTickerStreams } from "../hooks/useMarketStream";
import { readChartPrefs, writeChartPrefs, type ChartPrefs } from "../lib/chartPrefs";
import { DASH } from "../lib/format";
import { formatMarketPrice, marketTypeLabel, sizeDecimals, tickerKey } from "../lib/markets";
import { isTimeframe } from "../lib/timeframes";
import { VENUES, venueName } from "../lib/venues";

const BACK = "← Market overview";

function isVenueId(value: string | null): value is VenueId {
  return value !== null && VENUES.some((v) => v.id === value);
}

/**
 * Missing or unknown parameters, an unknown market, a venue without markets: say so, link back.
 * `onRetry` adds a "Retry now" button (for a venue that is still loading or failed: the page also
 * updates by itself, because the market list is polled while a venue is not ready).
 */
function ChartProblem({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
      <PageHeading
        title="Market chart"
        tip="Candles, order book and recent trades of one market."
        description="Open a chart from the Market overview by clicking a symbol."
      />
      <p role="alert" className="m-0 text-[12px] text-danger">
        {message}
      </p>
      <div className="flex items-center gap-2">
        {onRetry ? <Button onClick={onRetry}>Retry now</Button> : null}
        <Link to="/market" className="text-[12px] text-primary hover:underline">
          {BACK}
        </Link>
      </div>
    </section>
  );
}

/** The candle chart for one market and timeframe: REST history merged with the live stream. */
function ChartPanel({
  market,
  timeframe,
  prefs,
  onTimeframe,
  onToggle,
  ticker,
}: {
  market: MarketListing;
  timeframe: Timeframe;
  prefs: ChartPrefs;
  onTimeframe: (tf: Timeframe) => void;
  onToggle: (key: keyof ChartToggleState, on: boolean) => void;
  ticker: MarketTicker | undefined;
}) {
  const { venue, symbol } = market;
  // History + live stream, with the refetch rules after a reconnect (src/hooks/useChartCandles).
  const {
    candles: merged,
    historyPending,
    historyError,
    streamError,
  } = useChartCandles(venue, symbol, timeframe);
  const chartCandles = useMemo(() => toChartCandles(merged), [merged]);
  const refPrice = merged[merged.length - 1]?.close ?? ticker?.mid ?? null;
  const format = chartPriceFormat(market, refPrice);

  // The bar under the crosshair, remembered with the timeframe it belongs to: after a timeframe
  // change an old index would point at the wrong bar.
  const [hover, setHover] = useState<{ timeframe: Timeframe; index: number | null }>({
    timeframe,
    index: null,
  });
  const hoverIndex = hover.timeframe === timeframe ? hover.index : null;
  const shownBar =
    (hoverIndex !== null ? merged[hoverIndex] : undefined) ?? merged[merged.length - 1];

  return (
    <section
      aria-label="Chart"
      className="flex min-w-0 flex-col gap-1 rounded border border-border bg-bg p-2 lg:basis-[65%]"
    >
      {/* Two rows, like the reference: label and timeframes, then OHLC and the overlay toggles. */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <SectionLabel tip="Candles from the engine: the venue's history plus the live stream. Times are UTC. The EMA 20 / 50 and RSI 14 lines are drawn by your browser, for display only (DECISIONS D-063).">
          Candles
        </SectionLabel>
        <TimeframeBar value={timeframe} onChange={onTimeframe} />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <OhlcReadout
          candle={shownBar}
          priceDecimals={format.pricePrecision}
          volumeDecimals={sizeDecimals(market)}
        />
        <ChartToggles value={prefs} onChange={onToggle} />
      </div>
      <div className="relative">
        <CandleChart
          className="h-[460px] w-full"
          candles={chartCandles}
          pricePrecision={format.pricePrecision}
          minMove={format.minMove}
          showEma={prefs.ema}
          showVolume={prefs.volume}
          showRsi={prefs.rsi}
          logScale={prefs.log}
          onCrosshair={(index) => setHover({ timeframe, index })}
        />
        {historyPending && merged.length === 0 ? (
          <div className="absolute inset-0 flex items-center justify-center text-[12px] text-muted">
            Loading…
          </div>
        ) : null}
      </div>
      {historyError ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          {historyError}
        </p>
      ) : null}
      {streamError ? (
        <p role="alert" className="m-0 text-[12px] text-danger">
          Live candles: {streamError}
        </p>
      ) : null}
    </section>
  );
}

/** Symbol, venue and type, with the live mid and spread from the market's ticker stream. */
function ChartHeader({
  market,
  ticker,
}: {
  market: MarketListing;
  ticker: MarketTicker | undefined;
}) {
  return (
    <section className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded border border-border bg-bg p-2">
      <PageTitle title={`${market.symbol} · ${venueName(market.venue)}`} />
      <Link to="/market" className="text-[12px] text-primary hover:underline">
        {BACK}
      </Link>
      <h1 className="num m-0 text-[14px] font-semibold">{market.symbol}</h1>
      <span className="text-[12px]">{venueName(market.venue)}</span>
      <span className="text-[12px] text-muted">
        {marketTypeLabel(market.market_type, market.quote)}
      </span>
      <span className="ml-auto flex items-center gap-3 text-[12px] text-muted">
        <span>
          mid{" "}
          <span data-testid="header-mid" className="num font-semibold text-text">
            {formatMarketPrice(ticker?.mid ?? null, market)}
          </span>
        </span>
        <span>
          spread{" "}
          <span data-testid="header-spread" className="num font-semibold text-text">
            {ticker?.spread_bps ? `${ticker.spread_bps} bps` : DASH}
          </span>
        </span>
      </span>
    </section>
  );
}

/** Everything for one known market. Mounted only once the parameters are valid. */
function ChartView({
  market,
  timeframe,
  prefs,
  onTimeframe,
  onToggle,
}: {
  market: MarketListing;
  timeframe: Timeframe;
  prefs: ChartPrefs;
  onTimeframe: (tf: Timeframe) => void;
  onToggle: (key: keyof ChartToggleState, on: boolean) => void;
}) {
  const tickers = useTickerStreams([{ venue: market.venue, symbol: market.symbol }]);
  const ticker = tickers[tickerKey(market.venue, market.symbol)];
  return (
    <div className="flex flex-col gap-2">
      <ChartHeader market={market} ticker={ticker} />
      <div className="flex flex-col gap-2 lg:flex-row">
        <ChartPanel
          market={market}
          timeframe={timeframe}
          prefs={prefs}
          onTimeframe={onTimeframe}
          onToggle={onToggle}
          ticker={ticker}
        />
        <div className="flex min-w-0 flex-col gap-2 lg:basis-[35%]">
          <OrderBookPanel market={market} ticker={ticker} />
          <RecentTradesPanel market={market} />
        </div>
      </div>
    </div>
  );
}

export function MarketChartPage() {
  const [params, setParams] = useSearchParams();
  const [prefs, setPrefs] = useState<ChartPrefs>(readChartPrefs);
  const markets = useMarkets();

  const venueParam = params.get("venue");
  // Canonical symbols are upper-case; accept a hand-typed "sol-perp" too.
  const symbol = params.get("symbol")?.trim().toUpperCase() ?? "";
  const tfParam = params.get("tf");
  const timeframe: Timeframe | null =
    tfParam === null ? prefs.timeframe : isTimeframe(tfParam) ? tfParam : null;

  const updatePrefs = (next: ChartPrefs) => {
    setPrefs(next);
    writeChartPrefs(next);
  };
  const onTimeframe = (tf: Timeframe) => {
    updatePrefs({ ...prefs, timeframe: tf });
    const next = new URLSearchParams(params);
    next.set("tf", tf);
    setParams(next, { replace: true });
  };
  const onToggle = (key: keyof ChartToggleState, on: boolean) =>
    updatePrefs({ ...prefs, [key]: on });

  if (!isVenueId(venueParam) || symbol === "") {
    return (
      <ChartProblem message="This chart link is missing its venue or symbol, or names a venue this terminal does not know." />
    );
  }
  if (timeframe === null) {
    return <ChartProblem message={`Unknown timeframe '${tfParam ?? ""}'.`} />;
  }
  if (markets.isPending) {
    return <div className="p-2 text-[12px] text-muted">Loading…</div>;
  }
  // A failed refresh keeps the list we already have (React Query keeps `data`), so an open chart
  // is not torn down by a network blip; only a list that never loaded is an error here.
  if (!markets.data) {
    return (
      <ChartProblem
        message={`Could not load markets: ${markets.error?.message ?? "unknown error"}`}
        onRetry={() => void markets.refetch()}
      />
    );
  }

  const market = markets.data.markets.find((m) => m.venue === venueParam && m.symbol === symbol);
  if (!market) {
    const state = markets.data.venues.find((v) => v.id === venueParam);
    const name = venueName(venueParam);
    const retry = () => void markets.refetch();
    if (state?.state === "loading") {
      return (
        <ChartProblem
          message={`${name} is still loading its markets. This page opens the chart by itself once they arrive.`}
          onRetry={retry}
        />
      );
    }
    if (state?.state === "error") {
      return (
        <ChartProblem
          message={`${name} market data is not available right now${state.error ? `: ${state.error}` : ""}. The engine keeps retrying, and this page opens the chart by itself once it succeeds.`}
          onRetry={retry}
        />
      );
    }
    if (state && state.state !== "ready") {
      return (
        <ChartProblem
          message={`${name} market data is not available right now${state.error ? `: ${state.error}` : ""}.`}
        />
      );
    }
    return <ChartProblem message={`Unknown market ${symbol} on ${venueParam}.`} />;
  }

  return (
    // Keyed by market: opening another market starts from a fresh chart, with no state carried over.
    <ChartView
      key={`${market.venue}|${market.symbol}`}
      market={market}
      timeframe={timeframe}
      prefs={prefs}
      onTimeframe={onTimeframe}
      onToggle={onToggle}
    />
  );
}
