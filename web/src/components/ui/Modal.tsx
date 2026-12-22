import { X } from "lucide-react";
import { useEffect, useId, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";

interface ModalProps {
  title: string;
  onClose: () => void;
  children: ReactNode;
  /** Tailwind max-width class for the dialog box. */
  widthClass?: string;
}

/** Everything Tab can land on inside the dialog. */
const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * Accessible dialog: role="dialog", aria-modal, labelled by its title, closes on Escape, on the
 * close button and on a click outside. Focus moves into the dialog when it opens, stays trapped
 * inside it while it is open (Tab and Shift+Tab wrap around), and goes back to whatever had it
 * (usually the button that opened it) when it closes.
 */
export function Modal({ title, onClose, children, widthClass = "max-w-2xl" }: ModalProps) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  // Keep the latest onClose in a ref so the effect below runs only once per open dialog.
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    const previouslyFocused = document.activeElement as HTMLElement | null;
    // The dialog is portaled to <body>, next to #root. Making #root inert stops Tab, clicks and
    // screen readers from reaching the page hidden behind the backdrop.
    const appRoot = document.getElementById("root");
    appRoot?.setAttribute("inert", "");
    dialogRef.current?.focus();

    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onCloseRef.current();
        return;
      }
      if (e.key !== "Tab") return;
      // Wrap Tab / Shift+Tab around the dialog's own controls. This also covers browsers (and
      // jsdom in tests) that ignore `inert`.
      const dialog = dialogRef.current;
      if (!dialog) return;
      const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE));
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (!first || !last) {
        e.preventDefault(); // nothing to move to: keep focus on the dialog itself
        return;
      }
      const active = document.activeElement;
      const outside = !dialog.contains(active);
      if (e.shiftKey && (active === first || active === dialog || outside)) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && (active === last || outside)) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      // Order matters: an inert element cannot take focus, so un-inert the page before handing
      // focus back to the button that opened the dialog.
      appRoot?.removeAttribute("inert");
      previouslyFocused?.focus?.();
    };
  }, []);

  return createPortal(
    <div
      className="fixed inset-0 z-40 flex items-start justify-center bg-black/40 px-4 pt-[10vh]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        className={`w-full ${widthClass} rounded border border-border bg-bg text-text shadow-xl outline-none`}
      >
        <div className="flex items-center justify-between border-b border-border px-3 py-2">
          <h2
            id={titleId}
            className="m-0 text-[11px] font-semibold tracking-[.06em] text-muted uppercase"
          >
            {title}
          </h2>
          <button
            type="button"
            aria-label="Close"
            onClick={onClose}
            className="inline-flex h-5 w-5 items-center justify-center rounded text-muted hover:bg-panel hover:text-text"
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>
        <div className="p-3">{children}</div>
      </div>
    </div>,
    document.body,
  );
}
