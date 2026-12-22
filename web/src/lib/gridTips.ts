// The one-sentence ⓘ explanation of every grid editor setting and statistic (Phase 3 contract
// §11.6). Kept in one place so the texts are easy to review and the tests can check that every
// setting shows its own.

export const GRID_TIPS = {
  leverage:
    "Leverage for this perp grid, at most the market's maximum: higher leverage needs less margin but is liquidated sooner.",
  account: "Grids use the engine's main account until per-grid sub-accounts arrive in Phase 5.",
  subAccount:
    "Each grid gets its own venue sub-account in Phase 5, so its positions never mix with arbitrage.",
  save: "Saves the settings. A grid that is switched on reloads with them at once; a switched-off grid uses them when you switch it on.",
  range:
    "The price band the grid trades in: its rungs are spread from the minimum to the maximum price.",
  capitalSplit:
    "Resting now is the capital that would be on the book at this moment; waiting is capital on rungs that rest later, when price reaches them.",
  currentPrice:
    "The reference price: the order book's mid, or the venue's ticker when there is no book.",
  presets: "Set the range this many percent below and above the current price.",
  minPrice: "The lowest rung's price, rounded down to the market's price step.",
  maxPrice: "The highest rung's price, rounded down to the market's price step.",
  binStep: "The distance between neighbouring bins, in bps of price, like a Meteora DLMM bin step.",
  shift: "Move every bin up or down by this many bins; each bin keeps its price.",
  addRemoveBin: "Add or remove one bin at the top or the bottom edge.",
  anchor: "The price of bin 0: every bin's price is set from it, so bins never move when shifted.",
  avgCost: "The average price you would pay if every rung filled.",
  avgToCurrent:
    "The average price of the rungs below the current price: the ones a fall to here would fill.",
  committedNow: "The order value of every rung below the current price.",
  rungsStat: "How many price levels the grid has.",
  gap: "The distance between neighbouring rungs, in bps.",
  canRestNow:
    "How many bids could be on the book right now, after the activation band, the post-only cushion, the order cap and max position.",
  perRung: "The smallest and the largest order value of a single rung.",
  exitSlippage:
    "How far below the current price you would sell, on average, if you sold the whole filled position into today's bids at once.",
  engineAssumes: "The exit slippage the engine budgets for when it must close a position quickly.",
  exitPrice:
    "The average price that selling the whole filled position into today's bids would get.",
  avgEntry: "The average entry price of the position if every rung filled.",
  positionIfFilled: "The position you would hold if every rung filled, in the base asset.",
  bookCanAbsorb: "How much of that position the visible bids could take before running out.",
  feesPerCycle:
    "The maker fees of one completed buy and sell, in bps of the buy price (rounded up): your account's fee on both sides. 'unknown' when the venue shows it only to API keys.",
  netTakeProfit:
    "What the take-profit keeps after both maker fees, rounded down. A grid whose take-profit does not cover the fees cannot be saved.",
  source:
    "Which venue's order book these numbers use and how many bid levels it shows (Hyperliquid shows 20 and updates about every 5 s).",
  gridType:
    "Static keeps a fixed range; Dynamic moves its range when price leaves it; Bin uses fixed price bins you can shift, like Meteora DLMM.",
  rungsInput: "How many bids the ladder has between the minimum and the maximum price.",
  takeProfit: "How far above its fill price each rung sells, in bps.",
  totalSize: "The order value of all rungs together, in USD.",
  dynamicMode:
    "Trailing follows price; rebalance on exit re-centres after price has left the range for a while; schedule re-centres at fixed times.",
  trailingTrigger: "How far beyond the range price must go before a trailing grid follows it.",
  exitGrace: "How long price must stay outside the range before the grid re-centres.",
  schedule: "How often a scheduled grid re-centres.",
  minMove:
    "A scheduled re-centre is skipped unless price has moved at least this far from the range's centre.",
  cooldown: "The shortest time between two rebalances.",
  maxRebalances: "A safety cap on how often the range may move in one day.",
  advanced:
    "Settings most grids leave at their defaults; the number shows how many you have changed.",
  rungSpacing:
    "Auto spreads the rungs evenly, in percent, across the range; set lets you choose the gap in bps, and the rung count follows.",
  rungPlacement:
    "Packs more rungs near the bottom or the top of the range; even spaces them equally.",
  shape:
    "Spot gives every rung the same capital; Curve puts more in the middle of the range; Bid Ask puts more at its edges.",
  capitalWeighting: "Tilts capital toward the bottom or the top of the range.",
  concentration:
    "How sharply Curve or Bid Ask concentrates capital: wide is gentle, tight is steep. It has no effect on Spot.",
  signals: "Trend and momentum filters that can pause buying; saved now, acted on from Phase 9.",
  whenNotBullish:
    "Pause buys stops new bids while the indicators disagree with buying; ignore keeps buying.",
  defaultTimeframe: "The candle timeframe the indicators use unless they set their own.",
  agreement: "How many indicators must be bullish for the panel to count as bullish.",
  followRegime: "Let the engine choose the indicator panel to suit the market regime.",
  indicators:
    "Add EMA, RSI, ATR or a trend-regime indicator; with none, the grid buys every rung it reaches.",
  adaptation:
    "Let volatility and the market regime reshape the grid; all off by default, acted on from Phase 9.",
  adaptationEnabled: "The master switch for every adaptation below it.",
  spacingFromVolatility: "Widen the gap between rungs when volatility (ATR) rises.",
  spacingFromRegime: "Change the gap between rungs with the trend regime.",
  capitalFromRegime: "Use less capital in a falling regime.",
  weightingFromMomentum: "Tilt capital toward where momentum points.",
  takeProfitFromRegime: "Take profit further away in a strong uptrend.",
  stopLoss:
    "If price falls this far below the lowest rung, the grid cancels its bids and closes the position; empty means no stop.",
  maxPosition: "The most the grid may hold at once, in USD; buying pauses when it is reached.",
  maxOpenOrders:
    "The most orders, bids and take-profits together, the grid keeps on the book at once.",
  activationBand:
    "Only rungs within this many bps below the price rest on the book; the others wait until price comes closer.",
  postOnlyCushion:
    "Bids stay at least this many bps below the best ask, so a post-only order is not rejected for crossing.",
  parkFarExits:
    "Take-profits further than this from the price give up their order slot when the order cap is full and come back when price returns; empty means the engine default.",
  advisor: "Suggests a range and rung count from recent volatility; it arrives in Phase 9.",
  ladder: "How the rungs are spaced and placed across the range.",
  capital: "How the total size is shared between the rungs.",
  risk: "Limits that keep one grid from holding or resting more than you intend.",
  theGrid: "The grid's type, its number of rungs, its take profit and its total size.",
  issues: "Everything the preview found: errors block Save, warnings do not.",
  engineCheck:
    "The engine computes the same preview from the same order book; a tick means its numbers match your browser's to the last digit.",
} as const;

export type GridTipKey = keyof typeof GRID_TIPS;
