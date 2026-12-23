import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SettingsExtensionsTab } from "./SettingsExtensionsTab";

const mockFetch = vi.fn();

beforeEach(() => {
  mockFetch.mockReset();
  vi.stubGlobal("fetch", mockFetch);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const SAMPLE_PLUGINS_RESPONSE = {
  plugins_enabled: true,
  plugins: [
    {
      id: "asset_drift",
      name: "Asset drift",
      version: "1.0.0",
      description: "Compares asset mix against targets.",
      author: "Chavanni",
      source: "bundled",
      enabled: false,
      status: "off",
      permissions_summary: [
        "Reads your holdings summary and asset classes.",
        "Runs offline inside a sandbox — no network, no files, no secrets.",
      ],
      views: ["holdings"],
      outputs: ["cards", "alerts"],
      settings_schema: [
        { key: "target_equity_pct", label: "Target equity (%)", type: "decimal", default: "60", min: "0", max: "100" },
      ],
      settings_values: { target_equity_pct: "60" },
      last_run_at: null,
      last_run_status: null,
      last_run_duration_ms: null,
      last_run_fuel: null,
      consecutive_failures: 0,
      paused_at: null,
      pause_reason: null,
      last_error: null,
      last_logs: [],
    },
  ],
};

describe("SettingsExtensionsTab", () => {
  it("loads plugins, opens sample preview modal, and toggles global kill switch", async () => {
    mockFetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/extensions/plugins")) {
        return new Response(JSON.stringify(SAMPLE_PLUGINS_RESPONSE), { status: 200 });
      }
      if (url.includes("/settings/recipes")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/api/extensions/plugins/asset_drift/preview") && init?.method === "POST") {
        return new Response(
          JSON.stringify({
            plugin_id: "asset_drift",
            run_date: new Date(Date.UTC(2026, 5, 15)).toISOString().slice(0, 10),
            permissions_summary: SAMPLE_PLUGINS_RESPONSE.plugins[0].permissions_summary,
            cards: [{ key: "asset_drift", title: "Asset drift", subtitle: "Sample preview" }],
            alerts: [],
            proposals: [],
            logs: [],
            duration_ms: 42,
            fuel_consumed: 1000,
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/extensions/plugins/global") && init?.method === "POST") {
        return new Response(JSON.stringify({ plugins_enabled: false }), { status: 200 });
      }
      return new Response("{}", { status: 200 });
    });

    const setStatusMsg = vi.fn();
    render(
      <SettingsExtensionsTab
        summary={null}
        sampleMode={false}
        onUpdatePreferences={vi.fn()}
        onRunJob={vi.fn()}
        onOpenMcpTab={vi.fn()}
        setErrMsg={vi.fn()}
        setStatusMsg={setStatusMsg}
      />
    );

    await waitFor(() => {
      expect(screen.getByText("Asset drift")).toBeTruthy();
    });
    expect(screen.getByText("Bundled")).toBeTruthy();

    // Preview on sample data
    fireEvent.click(screen.getByRole("button", { name: /Preview on sample data/ }));
    await waitFor(() => {
      expect(screen.getByTestId("plugin-preview-output")).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));

    // Flip global kill switch off
    fireEvent.click(screen.getByRole("switch", { name: "Enable sandboxed WASM plugins" }));
    await waitFor(() => {
      expect(screen.getByTestId("plugins-global-off-banner")).toBeTruthy();
    });
  });
});
