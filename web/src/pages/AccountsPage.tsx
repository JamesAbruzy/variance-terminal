import { API_KEYS_NOTICE, API_KEYS_VENUE_CAVEAT } from "../components/ApiKeysModal";
import { ComingInPhase, PageHeading } from "../components/PagePlaceholder";
import { SectionLabel } from "../components/ui/SectionLabel";
import { VenueKeysTable } from "../components/VenueKeysTable";

export function AccountsPage() {
  return (
    <section className="flex flex-col gap-3 rounded border border-border bg-bg p-2">
      <PageHeading
        title="Accounts"
        tip="Which venues have API keys configured on the server. Key values are never shown here."
        description="Venue accounts and sub-accounts. Each grid runs on its own account so its positions stay separate."
      />
      <div className="flex flex-col gap-1">
        {/* The caveat goes in the tooltip too, so this page never states the key rule as if
            every venue could meet it. */}
        <SectionLabel tip={`${API_KEYS_NOTICE} ${API_KEYS_VENUE_CAVEAT}`}>
          Venues and keys
        </SectionLabel>
        <VenueKeysTable />
      </div>
      <ComingInPhase phase={5}>
        Adding accounts, sub-account IDs and per-account balances arrives with live trading.
      </ComingInPhase>
    </section>
  );
}
