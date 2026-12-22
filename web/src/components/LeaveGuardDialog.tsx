import { useNavigate } from "react-router";
import { cancelNavigation, confirmNavigation, useNavGuard } from "../store/navGuard";
import { Button } from "./ui/Button";
import { Modal } from "./ui/Modal";

/**
 * "Leave without saving?": shown when one of the app's own links is used while a page has unsaved
 * changes (src/store/navGuard.ts). Stay keeps the page; Leave goes where the link pointed.
 */
export function LeaveGuardDialog() {
  const pendingTo = useNavGuard((s) => s.pendingTo);
  const message = useNavGuard((s) => s.message);
  const navigate = useNavigate();
  if (pendingTo === null) return null;

  const leave = () => {
    const to = confirmNavigation();
    if (to !== null) navigate(to);
  };
  return (
    <Modal title="Leave without saving?" onClose={cancelNavigation} widthClass="max-w-md">
      <p className="m-0 text-[12px]">{message}</p>
      <div className="mt-3 flex justify-end gap-2">
        <Button onClick={cancelNavigation}>Stay</Button>
        <Button variant="danger" onClick={leave}>
          Leave
        </Button>
      </div>
    </Modal>
  );
}
