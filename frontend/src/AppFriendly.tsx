import React from "react";
import { ActionStrip } from "./components/ActionStrip";
import { FriendlyNav } from "./components/FriendlyNav";
import { FriendlyTopBar } from "./components/FriendlyTopBar";
import { AlarmsScreen } from "./screens/AlarmsScreen";
import { AutoScreen } from "./screens/AutoScreen";
import { HomeScreen } from "./screens/HomeScreen";
import { ManualScreen } from "./screens/ManualScreen";
import { ProductionLogScreen } from "./screens/ProductionLogScreen";
import { RecipeIoScreen } from "./screens/RecipeIoScreen";
import { SettingsScreen } from "./screens/SettingsScreen";
import { VisionScreen } from "./screens/VisionScreen";
import { HmiProvider, useHmi } from "./store/hmiStore";

const FriendlyHost: React.FC = () => {
  const { screen, bannerFeedback, clearFeedback } = useHmi();

  return (
    <div className="hmi-shell">
      <FriendlyTopBar />

      <main className="hmi-stage scrollable">
        {bannerFeedback && (
          <div
            className="notice-bar"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              border: "1px solid",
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
            <button className="btn btn-sm" onClick={clearFeedback}>
              Close
            </button>
          </div>
        )}

        <div style={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          {screen === "overview" && <HomeScreen />}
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
      <FriendlyNav />
    </div>
  );
};

export const AppFriendly: React.FC = () => (
  <HmiProvider>
    <FriendlyHost />
  </HmiProvider>
);

export default AppFriendly;
