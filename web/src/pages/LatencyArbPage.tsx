import { PagePlaceholder } from "../components/PagePlaceholder";

export function LatencyArbPage() {
  return (
    <PagePlaceholder
      title="Latency arb"
      tip="Trade a slow venue when a fast 'leader' venue has already moved. Only works from a VPS close to the venues."
      description="Track how far follower venues lag a leader venue, and fire when the gap passes a threshold."
      phase={8}
      details="Per-venue latency in milliseconds, lead/lag tracking and trigger settings."
    />
  );
}
