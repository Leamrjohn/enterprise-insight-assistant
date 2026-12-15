import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./styles/tokens.css";
import "./styles/layout.css";
import "./styles/assistant.css";
import "./styles/workspace.css";
import "./styles/observability.css";
import "./report-evidence.css";
import "./styles.css";
import "./mobile-fixes.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
