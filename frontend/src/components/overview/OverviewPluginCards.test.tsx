import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { OverviewPluginCards } from "./OverviewPluginCards";

afterEach(cleanup);

const SAMPLE_CARD = {
  plugin_id: "asset_drift",
  plugin_name: "Asset drift",
  plugin_source: "bundled" as const,
  card_key: "asset_drift",
  run_date: new Date(Date.UTC(2026, 5, 15)).toISOString().slice(0, 10),
  generated_at: new Date(Date.UTC(2026, 5, 15, 4, 0, 0)).toISOString(),
  stale_refresh: true,
  stale_error: "Last run failed",
  card: {
    key: "asset_drift",
    title: "Asset drift",
    subtitle: "Core mix across ₹22,50,000 priced equity, debt, and gold",
    badge: { label: "Rebalance check", tone: "warning" as const },
    disclaimer: "Estimate only — not financial advice.",
    metrics: [
      { label: "Core priced total", value: "₹22,50,000", subtext: "Equity + debt + gold", tone: "neutral" as const },
    ],
    bars: [
      {
        label: "Equity",
        current_pct: "68.4",
        target_pct: "60.0",
        delta_pct: "8.4",
        value_display: "₹15,40,000",
        tone: "warning" as const,
      },
    ],
    table: {
      columns: ["Excluded bucket", "Holdings", "Priced value"],
      rows: [["Hybrid", "1", "₹2,50,000"]],
    },
    callouts: [
      {
        title: "Excluded from core drift targets",
        body: "Hybrid: 1 (₹2,50,000).",
        tone: "info" as const,
      },
    ],
    footer: "Threshold: 5.0 pp",
  },
};

describe("OverviewPluginCards", () => {
  it("renders card metrics, bars, disclaimer, stale badge, and navigates to Extensions", () => {
    const onNavigate = vi.fn();
    render(<OverviewPluginCards cards={[SAMPLE_CARD]} privacy={false} onNavigate={onNavigate} />);

    expect(screen.getByText("Asset drift")).toBeTruthy();
    expect(screen.getByText("₹22,50,000")).toBeTruthy();
    expect(screen.getByText("Estimate only — not financial advice.")).toBeTruthy();
    expect(screen.getByText(/Stale \(last refresh failed\)/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Asset drift · Plugin/ }));
    expect(onNavigate).toHaveBeenCalledWith("settings", { settingsTab: "extensions" });
  });

  it("masks all plugin card values when Privacy Mode is on", () => {
    render(<OverviewPluginCards cards={[SAMPLE_CARD]} privacy={true} onNavigate={vi.fn()} />);

    expect(screen.queryByText("₹22,50,000")).toBeNull();
    expect(screen.queryByText("₹15,40,000")).toBeNull();
    expect(screen.queryByText("₹2,50,000")).toBeNull();
    expect(screen.getByText("Portfolio figures hidden in privacy mode")).toBeTruthy();
    expect(screen.getAllByText("•••••").length).toBeGreaterThan(0);
  });
});
