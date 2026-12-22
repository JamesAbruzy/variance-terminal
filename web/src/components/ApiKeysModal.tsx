import { Modal } from "./ui/Modal";
import { VenueKeysTable } from "./VenueKeysTable";

export const API_KEYS_NOTICE =
  "API keys live only on the server (in its .env file) and are never sent to this browser. Use keys that are trade-only, have withdrawals disabled, and are IP-whitelisted to your VPS.";

// WHY: three venues cannot enforce the rule above (docs/SECURITY.md section 2.2), so on those
// accounts a small balance is the only real control. Without this a beginner could believe a
// Lighter key is "withdrawals disabled".
export const API_KEYS_VENUE_CAVEAT =
  "Hyperliquid, Lighter and RISEx keys cannot be fully restricted (no IP whitelist, and they may be able to move funds): keep only the funds a strategy needs on those accounts. See docs/SECURITY.md section 2.2.";

export function ApiKeysModal({ onClose }: { onClose: () => void }) {
  return (
    <Modal title="API keys" onClose={onClose}>
      <p className="mt-0 mb-2 text-muted">{API_KEYS_NOTICE}</p>
      <p className="mt-0 mb-3 text-warn">{API_KEYS_VENUE_CAVEAT}</p>
      <VenueKeysTable />
    </Modal>
  );
}
