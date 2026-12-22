import { Button } from "./ui/Button";
import { Modal } from "./ui/Modal";

export function AddAccountModal({ onClose }: { onClose: () => void }) {
  return (
    <Modal title="Add account" onClose={onClose} widthClass="max-w-md">
      <p className="mt-0 mb-3">Adding accounts and sub-accounts arrives in a later phase.</p>
      <div className="flex justify-end">
        <Button onClick={onClose}>OK</Button>
      </div>
    </Modal>
  );
}
