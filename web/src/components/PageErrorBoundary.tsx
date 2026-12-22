import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
  /** Changing it clears a caught error: AppShell passes the route, so moving to a page resets. */
  resetKey: string;
}

interface State {
  error: Error | null;
  resetKey: string;
}

/**
 * Catches a crash while drawing a page (for example a market value the display helpers cannot
 * read) so it replaces only that page with a message. Without it React would blank the whole app,
 * header and sidebar included. It only affects this browser tab: the engine keeps running.
 *
 * A class, because React only offers error boundaries as class components.
 */
export class PageErrorBoundary extends Component<Props, State> {
  state: State = { error: null, resetKey: this.props.resetKey };

  static getDerivedStateFromError(error: unknown): Partial<State> {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    return props.resetKey !== state.resetKey ? { error: null, resetKey: props.resetKey } : null;
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // Kept in the browser console for debugging; nothing is sent anywhere.
    console.error("A page crashed while drawing:", error, info.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <section
        role="alert"
        className="flex flex-col items-start gap-2 rounded border border-danger/40 bg-danger/10 p-3 text-[12px]"
      >
        <div className="font-semibold text-danger">This page stopped drawing after an error.</div>
        <div className="num text-text">{error.message}</div>
        <div className="text-muted">
          Only this view is affected; the engine keeps running. Try again, or open another page.
        </div>
        <button
          type="button"
          onClick={() => this.setState({ error: null })}
          className="h-6 rounded border border-border bg-bg px-2 font-medium hover:bg-panel"
        >
          Try again
        </button>
      </section>
    );
  }
}
