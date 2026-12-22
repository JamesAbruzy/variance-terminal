import { GRID_STATUSES } from "../../lib/gridUi";
import { GridStatusPill } from "./GridStatusPill";

/**
 * "What the status column means": the 13 grid statuses, most serious first, each with its pill
 * and one sentence (D-087). Collapsed by default, like the reference.
 */
export function GridStatusLegend() {
  return (
    <details className="group rounded border border-border bg-bg text-[12px]">
      <summary className="flex cursor-pointer items-center gap-2 px-2 py-1.5 select-none">
        <span className="font-semibold">What the status column means</span>
        <span className="num text-[11px] text-muted">
          {GRID_STATUSES.length} states · most serious first
        </span>
      </summary>
      <ul
        data-testid="status-legend"
        className="m-0 flex list-none flex-col gap-1 px-2 pt-0.5 pb-2"
      >
        {GRID_STATUSES.map(({ status, meaning }) => (
          <li key={status} className="flex items-start gap-2">
            <span className="w-36 shrink-0">
              <GridStatusPill status={status} />
            </span>
            <span className="text-muted">{meaning}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}
