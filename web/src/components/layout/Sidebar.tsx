import { useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  ArrowLeftRight,
  ChartColumn,
  Grid3x3,
  KeyRound,
  LogOut,
  Moon,
  Repeat,
  SlidersHorizontal,
  Sun,
  Zap,
  type LucideIcon,
} from "lucide-react";
import { NavLink, useNavigate } from "react-router";
import { useLogout, useSystemStatus } from "../../api/queries";
import { APP_NAME } from "../../lib/pageTitle";
import { CURRENT_CONTEXT } from "../../lib/venues";
import { requestNavigation } from "../../store/navGuard";
import { useUiStore } from "../../store/ui";
import { getFeedClient } from "../../ws/feed";

interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
}

const NAV_ITEMS: readonly NavItem[] = [
  { to: "/market", label: "Market Overview", icon: SlidersHorizontal },
  { to: "/grids", label: "Grid Trading", icon: Grid3x3 },
  { to: "/arbitrage", label: "Arbitrage", icon: ArrowLeftRight },
  { to: "/latency", label: "Latency Arb", icon: Zap },
  { to: "/dashboard", label: "Live Dashboard", icon: ChartColumn },
  { to: "/system", label: "System Monitoring", icon: Activity },
  { to: "/accounts", label: "Accounts", icon: KeyRound },
];

/**
 * Current venue and account, read from the same CURRENT_CONTEXT as the header's account chip so
 * the two always agree. In Phase 1 no venue is selected (it says so instead of naming one the
 * engine is not using) and the account is the engine's `main`. They become switchers later.
 */
function ContextLines({ compact = false }: { compact?: boolean }) {
  return (
    <div className={compact ? "text-[11px] leading-tight text-muted" : "leading-tight"}>
      <div className={`flex items-center gap-1 ${compact ? "" : "font-semibold"}`}>
        {CURRENT_CONTEXT.venue ?? (
          <span
            title="Choosing a venue arrives in a later phase"
            className="font-normal text-muted"
          >
            No venue selected
          </span>
        )}
        <Repeat size={compact ? 10 : 12} aria-label="Switch venue (later phase)" />
      </div>
      <div title="Account" className={compact ? "" : "font-semibold"}>
        {CURRENT_CONTEXT.account}
      </div>
    </div>
  );
}

export function Sidebar() {
  const theme = useUiStore((s) => s.theme);
  const toggleTheme = useUiStore((s) => s.toggleTheme);
  const status = useSystemStatus();
  const logout = useLogout();
  const queryClient = useQueryClient();
  const navigate = useNavigate();

  const onLogout = () => {
    logout.mutate(undefined, {
      onSuccess: () => {
        getFeedClient().stop();
        queryClient.clear();
        navigate("/login", { replace: true });
      },
    });
  };

  return (
    // 176 px below `md`, 208 px above: in a narrow window those 32 px give the header room to
    // keep the feed chip, the mode badge and both buttons on screen down to 640 px (D-029).
    <aside className="flex w-44 shrink-0 flex-col border-r border-border bg-panel md:w-52">
      <div className="px-3 pt-2 pb-3">
        <ContextLines />
      </div>

      <nav aria-label="Main" className="flex flex-col gap-0.5 px-1.5">
        {NAV_ITEMS.map(({ to, label, icon: Icon }) => (
          <NavLink
            key={to}
            to={to}
            // Unsaved grid edits: ask before leaving (D-090). The dialog navigates on "Leave".
            onClick={(e) => {
              if (!requestNavigation(to)) e.preventDefault();
            }}
            className={({ isActive }) =>
              `flex items-center gap-2 rounded px-2 py-1 ${
                isActive
                  ? "bg-primary-soft font-medium text-text"
                  : "text-text/85 hover:bg-primary-soft/60"
              }`
            }
          >
            <Icon size={14} aria-hidden="true" className="text-muted" />
            {label}
          </NavLink>
        ))}
      </nav>

      <div className="mt-auto flex flex-col gap-2 px-3 pb-3">
        <button
          type="button"
          onClick={toggleTheme}
          className="flex h-7 items-center justify-center gap-1.5 rounded border border-border bg-bg font-medium hover:bg-panel"
        >
          {theme === "dark" ? (
            <Sun size={13} aria-hidden="true" />
          ) : (
            <Moon size={13} aria-hidden="true" />
          )}
          {theme === "dark" ? "Light theme" : "Dark theme"}
        </button>
        <div>
          <ContextLines compact />
          {/* This app's own name (same as the tab title), not the reference's "arb" (D-032). */}
          <div className="text-[11px] text-muted">
            {APP_NAME} · <span className="num">v{status.data?.version ?? "—"}</span>
          </div>
        </div>
        <button
          type="button"
          onClick={onLogout}
          disabled={logout.isPending}
          className="flex items-center gap-1 self-start text-[11px] text-muted hover:text-text"
        >
          <LogOut size={11} aria-hidden="true" />
          {logout.isPending ? "Logging out…" : "Log out"}
        </button>
        {logout.isError ? (
          <div role="alert" className="text-[11px] text-danger">
            Log out failed: {logout.error.message}
          </div>
        ) : null}
      </div>
    </aside>
  );
}
