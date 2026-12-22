// Render helper: React Query + an in-memory router, like the real app but without the network.

import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter, type InitialEntry } from "react-router";
import { createTestQueryClient } from "./fixtures";

/**
 * Render with React Query and an in-memory router starting at `route`. `route` is a path string,
 * or a location object when the test also needs router state, e.g.
 * `{ pathname: "/login", state: { reason: "session-ended" } }`.
 */
export function renderWithProviders(
  ui: ReactElement,
  {
    route = "/",
    queryClient = createTestQueryClient(),
  }: { route?: InitialEntry; queryClient?: QueryClient } = {},
) {
  const result = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[route]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
  return { queryClient, ...result };
}
