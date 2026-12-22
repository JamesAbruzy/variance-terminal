import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./index.css";
import { App } from "./App";
import { createQueryClient } from "./api/queries";
import { applyTheme, useUiStore } from "./store/ui";

// public/theme-init.js already put a saved dark theme on <html> before the first paint (a
// same-origin file, which the CSP allows; inline code it would block). This re-applies it from
// the store, which stays the one source of truth for the theme from here on.
applyTheme(useUiStore.getState().theme);

const rootElement = document.getElementById("root");
if (!rootElement) throw new Error("index.html is missing the #root element");

createRoot(rootElement).render(
  <StrictMode>
    <App queryClient={createQueryClient()} />
  </StrictMode>,
);
