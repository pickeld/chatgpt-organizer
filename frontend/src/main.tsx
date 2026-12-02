import "./index.css";

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { createAppApi, MOCK_MODE } from "@/api";
import { App } from "@/App";
import { createQueryClient } from "@/lib/queryClient";

const root = document.getElementById("root");
if (!root) throw new Error("#root not found");

if (MOCK_MODE) document.title = "ChatGPT Organizer (mock data)";

void createAppApi().then((api) => {
  createRoot(root).render(
    <StrictMode>
      <App api={api} queryClient={createQueryClient()} />
    </StrictMode>,
  );
});
