import React from "react";
import { ActionStrip } from "./components/ActionStrip";
import { NavRail } from "./components/NavRail";
import { TopBar } from "./components/TopBar";
import { AlarmsScreen } from "./screens/AlarmsScreen";
import { AutoScreen } from "./screens/AutoScreen";
import { ManualScreen } from "./screens/ManualScreen";
import { OverviewScreen } from "./screens/OverviewScreen";
import { ProductionLogScreen } from "./screens/ProductionLogScreen";
import { RecipeIoScreen } from "./screens/RecipeIoScreen";
import { SettingsScreen } from "./screens/SettingsScreen";
import { VisionScreen } from "./screens/VisionScreen";
import { HmiProvider, useHmi } from "./store/hmiStore";

const ScreenHost: React.FC = () => {
  const { screen, bannerFeedback, clearFeedback, railCollapsed } = useHmi();
  const isRunScreen = screen === "overview" || screen === "auto";
  const shellCollapsed = railCollapsed && (screen === "manual" || screen === "recipe_io");

  return (
    <div className={`hmi-shell ${shellCollapsed ? "actions-collapsed" : ""}`}>
      <TopBar />

      <main className={`hmi-stage ${isRunScreen ? "" : "scrollable"}`}>
        {bannerFeedback && (
          <div
            className="notice-bar"
            style={{
              borderColor:
                bannerFeedback.level === "alarm"
                  ? "var(--alarm)"
                  : bannerFeedback.level === "ok"
                  ? "var(--ok)"
                  : "var(--warn)",
              background:
                bannerFeedback.level === "alarm"
                  ? "var(--alarm-bg)"
                  : bannerFeedback.level === "ok"
                  ? "var(--ok-bg)"
                  : "var(--warn-bg)",
            }}
          >
            <span>{bannerFeedback.text}</span>
            <button className="btn-sm" onClick={clearFeedback}>
              Dismiss
            </button>
          </div>
        )}

        <div style={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          {screen === "overview" && <OverviewScreen />}
          {screen === "auto" && <AutoScreen />}
          {screen === "manual" && <ManualScreen />}
          {screen === "vision" && <VisionScreen />}
          {screen === "recipe_io" && <RecipeIoScreen />}
          {screen === "log" && <ProductionLogScreen />}
          {screen === "alarms" && <AlarmsScreen />}
          {screen === "settings" && <SettingsScreen />}
        </div>
      </main>

      <ActionStrip />
      <NavRail />
    </div>
  );
};

export const App: React.FC = () => (
  <HmiProvider>
    <ScreenHost />
  </HmiProvider>
);

export default App;
