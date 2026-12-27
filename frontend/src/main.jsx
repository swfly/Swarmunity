import React from "react";
import { createRoot } from "react-dom/client";
import "katex/dist/katex.min.css";
import App from "./App";
import { AppErrorBoundary } from "./components/AppErrorBoundary";
import { clearCustomUiPending, hasCachedCustomUi, preloadCustomUi } from "./customUi";
import { tr } from "./i18n";
import "./styles.css";

const Chatgroup = React.lazy(() => import("./components/Chatgroup"));
const CollabRoomView = React.lazy(() => import("./components/CollabRoomView"));
const searchParams = new URLSearchParams(window.location.search);
const groupRoom = searchParams.get("chatgroup");
const collabRoom = searchParams.get("collab_room");
const pluginOnly = searchParams.has("plugin_only");

async function bootstrap() {
  if (groupRoom === null && !collabRoom && !pluginOnly) {
    const preload = preloadCustomUi();
    // Only wait briefly before first mount when user already has an enabled custom_ui cached.
    // Users without custom_ui (or in ?safe=1) mount synchronously with 0ms added latency.
    if (hasCachedCustomUi()) {
      await Promise.race([preload, new Promise((resolve) => setTimeout(resolve, 1200))]);
    }
  } else {
    clearCustomUiPending();
  }

  createRoot(document.getElementById("root")).render(
    <React.StrictMode>
      <AppErrorBoundary>
        {groupRoom !== null ? (
          <React.Suspense
            fallback={
              <p role="status" style={{ padding: 24, textAlign: "center" }}>
                {tr("正在载入多 Agent 群聊…", "Loading Multi-Agent Rooms…")}
              </p>
            }
          >
            <Chatgroup initialRoom={groupRoom} />
          </React.Suspense>
        ) : collabRoom ? (
          <React.Suspense
            fallback={
              <p role="status" style={{ padding: 24, textAlign: "center" }}>
                {tr("正在载入协作 Session…", "Loading Collab Session…")}
              </p>
            }
          >
            <CollabRoomView token={collabRoom} />
          </React.Suspense>
        ) : (
          <App />
        )}
      </AppErrorBoundary>
    </React.StrictMode>
  );
}

bootstrap();
