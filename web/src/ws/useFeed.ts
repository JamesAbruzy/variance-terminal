import { useEffect } from "react";
import { getFeedClient } from "./feed";

/**
 * Keep the live feed connected while the component using it is mounted. AppShell calls this,
 * and AppShell only renders for a signed-in user, so the socket never opens on the login page.
 */
export function useFeed(): void {
  useEffect(() => {
    const client = getFeedClient();
    client.start();
    return () => client.stop();
  }, []);
}
