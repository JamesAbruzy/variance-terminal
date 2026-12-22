import type { GridStatus } from "../../api/types";
import { statusTone } from "../../lib/gridUi";
import { Pill } from "../ui/Pill";

/** A grid's status as a coloured pill: danger, warning, ok or muted (Phase 3 §11.3). */
export function GridStatusPill({ status }: { status: GridStatus }) {
  return (
    // The value itself ("stopped"), lower case like the reference (the "!" makes it win over
    // the pill's own upper case); the legend explains each one.
    <Pill tone={statusTone(status)} className="tracking-normal normal-case!">
      {status}
    </Pill>
  );
}
