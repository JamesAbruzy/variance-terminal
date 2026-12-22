// The grid list's confirm dialogs (Phase 4 §12.3): switching a grid off, cancelling its orders,
// and deleting it. Each says exactly what happens to the grid's orders and to its position, and
// asks before anything is sent.

import { useState } from "react";
import { ApiError } from "../../api/client";
import { useAdoptPosition, useCancelGrid, useDeleteGrid, useDisableGrid } from "../../api/queries";
import type { GridOut, GridRuntimeSummary } from "../../api/types";
import { baseAsset, heldText, isZeroDecimal } from "../../lib/gridRuntime";
import { venueName } from "../../lib/venues";
import { RefusalText } from "../engine/RefusalText";
import { Button } from "../ui/Button";
import { Modal } from "../ui/Modal";

/** "Its 5 open orders are cancelled; its 0.395 SOL position stays." */
function ordersAndPosition(runtime: GridRuntimeSummary, symbol: string): string {
  const position = isZeroDecimal(runtime.inventory_size)
    ? "it holds no position."
    : `its ${heldText(runtime, baseAsset(symbol))} position stays.`;
  return `Its ${runtime.open_orders} open orders are cancelled; ${position}`;
}

/** "Switch the SOL-PERP grid off?" (only asked when it has orders or a position). */
export function SwitchOffDialog({
  grid,
  runtime,
  onClose,
}: {
  grid: GridOut;
  runtime: GridRuntimeSummary;
  onClose: () => void;
}) {
  const disable = useDisableGrid();
  const { symbol } = grid.config;
  return (
    <Modal title="Switch the grid off?" onClose={onClose} widthClass="max-w-md">
      <p className="m-0 text-[12px]">
        Switch the {symbol} grid off? {ordersAndPosition(runtime, symbol)}
      </p>
      <RefusalText error={disable.error} className="mt-2" />
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={onClose}>Keep it on</Button>
        <Button
          variant="danger"
          disabled={disable.isPending}
          onClick={() => disable.mutate(grid.id, { onSuccess: onClose })}
        >
          {disable.isPending ? "Switching off…" : "Switch off"}
        </Button>
      </div>
    </Modal>
  );
}

/**
 * "Adopt the account's position?" (Part 5 §9.13): after a reconciliation found that the venue
 * holds a different position than the grid's records (`position_mismatch`), the grid can take the
 * venue's position over. The engine decides whether that is allowed (409 `no_position_mismatch`
 * or `adopt_refused` with its reasons); this only asks.
 */
export function AdoptPositionDialog({ grid, onClose }: { grid: GridOut; onClose: () => void }) {
  const adopt = useAdoptPosition();
  const { symbol, venue } = grid.config;
  return (
    <Modal title="Adopt the account's position?" onClose={onClose} widthClass="max-w-md">
      <p className="m-0 text-[12px]">
        The {symbol} grid&apos;s records disagree with what {venueName(venue)} holds. Adopting sets
        the grid&apos;s inventory to the venue&apos;s position, minus what other grids hold there: a
        larger position becomes a lot at the venue&apos;s entry price that the grid sells with a
        take-profit; a smaller one shrinks the grid&apos;s newest lots, with no PnL.
      </p>
      <RefusalText error={adopt.error} className="mt-2" />
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={onClose}>Keep it</Button>
        <Button
          variant="primary"
          disabled={adopt.isPending}
          onClick={() => adopt.mutate(grid.id, { onSuccess: onClose })}
        >
          {adopt.isPending ? "Adopting…" : "Adopt position"}
        </Button>
      </div>
    </Modal>
  );
}

/** "Cancel the SOL-PERP grid's orders?": switches it off and cancels; the position stays. */
export function CancelGridDialog({
  grid,
  runtime,
  onClose,
}: {
  grid: GridOut;
  runtime: GridRuntimeSummary;
  onClose: () => void;
}) {
  const cancel = useCancelGrid();
  const { symbol } = grid.config;
  return (
    <Modal title="Cancel the grid's orders?" onClose={onClose} widthClass="max-w-md">
      <p className="m-0 text-[12px]">
        Cancel the {symbol} grid&apos;s orders? It is switched off and its {runtime.open_orders}{" "}
        open orders are cancelled; its position stays.
      </p>
      <RefusalText error={cancel.error} className="mt-2" />
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={onClose}>Keep it</Button>
        <Button
          variant="danger"
          disabled={cancel.isPending}
          onClick={() => cancel.mutate(grid.id, { onSuccess: onClose })}
        >
          {cancel.isPending ? "Cancelling…" : "Cancel orders"}
        </Button>
      </div>
    </Modal>
  );
}

/**
 * "Delete grid?". Deleting removes the saved settings; the order and fill history stays. When the
 * engine answers that the grid still holds a position (409 `grid_has_inventory`), the dialog
 * shows why and asks a second time; only "Delete anyway" sends `confirm_inventory=true`.
 */
export function DeleteGridDialog({ grid, onClose }: { grid: GridOut; onClose: () => void }) {
  const remove = useDeleteGrid();
  const [inventoryWarning, setInventoryWarning] = useState<string | null>(null);
  const { symbol, venue } = grid.config;
  const onDelete = (confirmInventory: boolean) =>
    remove.mutate(
      { id: grid.id, confirmInventory },
      {
        onSuccess: onClose,
        onError: (err) => {
          if (err instanceof ApiError && err.code === "grid_has_inventory") {
            setInventoryWarning(err.message);
          }
        },
      },
    );
  // The inventory refusal is shown as the question it is, not as an error line.
  const otherError =
    remove.error instanceof ApiError && remove.error.code === "grid_has_inventory"
      ? null
      : remove.error;
  return (
    <Modal title="Delete grid?" onClose={onClose} widthClass="max-w-md">
      <p className="m-0 text-[12px]">
        Delete the {symbol} grid on {venueName(venue)}? Its saved settings are removed; its order
        and fill history is kept.
      </p>
      {inventoryWarning ? (
        <p role="alert" className="m-0 mt-2 text-[12px] font-medium text-warn">
          {inventoryWarning}
        </p>
      ) : null}
      <RefusalText error={otherError} className="mt-2" />
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={onClose}>Keep it</Button>
        {inventoryWarning ? (
          <Button variant="danger" disabled={remove.isPending} onClick={() => onDelete(true)}>
            {remove.isPending ? "Deleting…" : "Delete anyway"}
          </Button>
        ) : (
          <Button variant="danger" disabled={remove.isPending} onClick={() => onDelete(false)}>
            {remove.isPending ? "Deleting…" : "Delete grid"}
          </Button>
        )}
      </div>
    </Modal>
  );
}
