// Chart indicators. These use JavaScript numbers because they only draw lines on the chart: they
// are pictures, never sent back to the engine or used for a decision (DECISIONS D-063). Trading
// signals (Phase 9) are computed in the engine with Decimal.

function checkPeriod(period: number): void {
  if (!Number.isInteger(period) || period < 1) {
    throw new RangeError(`period must be a whole number >= 1, got ${period}`);
  }
}

/**
 * Exponential moving average. The first `period - 1` points are null (not enough data yet); the
 * point at index `period - 1` is the simple average of the first `period` values (the usual seed),
 * and each later point moves toward the new value by k = 2 / (period + 1).
 */
export function ema(values: readonly number[], period: number): (number | null)[] {
  checkPeriod(period);
  const out: (number | null)[] = new Array<number | null>(values.length).fill(null);
  if (values.length < period) return out;

  let sum = 0;
  for (let i = 0; i < period; i++) sum += values[i]!;
  let prev = sum / period;
  out[period - 1] = prev;

  const k = 2 / (period + 1);
  for (let i = period; i < values.length; i++) {
    prev = prev + k * (values[i]! - prev);
    out[i] = prev;
  }
  return out;
}

/**
 * Relative Strength Index with Wilder's smoothing (the standard RSI).
 *
 * - The first `period` points are null: RSI needs `period` price changes, and the first value has
 *   no change before it.
 * - The first average gain / loss is the simple average of the first `period` changes; after that
 *   each average is (previous * (period - 1) + current) / period.
 * - RSI = 100 - 100 / (1 + averageGain / averageLoss), and 100 when the average loss is 0 (which
 *   includes a completely flat series, where both averages are 0).
 */
export function rsi(values: readonly number[], period = 14): (number | null)[] {
  checkPeriod(period);
  const out: (number | null)[] = new Array<number | null>(values.length).fill(null);
  if (values.length <= period) return out;

  let gainSum = 0;
  let lossSum = 0;
  for (let i = 1; i <= period; i++) {
    const change = values[i]! - values[i - 1]!;
    if (change > 0) gainSum += change;
    else lossSum -= change;
  }
  let avgGain = gainSum / period;
  let avgLoss = lossSum / period;
  out[period] = rsiFrom(avgGain, avgLoss);

  for (let i = period + 1; i < values.length; i++) {
    const change = values[i]! - values[i - 1]!;
    const gain = change > 0 ? change : 0;
    const loss = change < 0 ? -change : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
    out[i] = rsiFrom(avgGain, avgLoss);
  }
  return out;
}

function rsiFrom(avgGain: number, avgLoss: number): number {
  if (avgLoss === 0) return 100;
  return 100 - 100 / (1 + avgGain / avgLoss);
}
