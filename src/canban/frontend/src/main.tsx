import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { CanbanApp } from "./App";
import "./styles.css";

const rootEl = document.getElementById("root");
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode>
      <CanbanApp />
    </StrictMode>,
  );
}
