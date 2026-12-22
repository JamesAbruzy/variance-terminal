import { PagePlaceholder } from "../components/PagePlaceholder";

export function ArbitragePage() {
  return (
    <PagePlaceholder
      title="Arbitrage"
      tip="Cross-venue arbitrage: trade the price or funding-rate gap of one asset between two venues."
      description="Watch the same asset on several venues and trade the spread net of fees and slippage."
      phase={7}
      details="Venue-pair spread chart, live opportunities table and strategy settings."
    />
  );
}
