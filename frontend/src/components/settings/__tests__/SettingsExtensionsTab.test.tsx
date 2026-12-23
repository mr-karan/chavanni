import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SettingsExtensionsTab } from "../SettingsExtensionsTab";

describe("SettingsExtensionsTab", () => {
  it("renders coverage summary, toggles proposer, and runs proposer job", async () => {
    const onUpdatePreferences = vi.fn().mockResolvedValue({ preferences: {} });
    const onRunJob = vi.fn().mockResolvedValue(undefined);
    const onOpenMcpTab = vi.fn();
    const setErrMsg = vi.fn();
    const setStatusMsg = vi.fn();

    render(
      <SettingsExtensionsTab
        summary={
          {
            preferences: { builtin_ca_proposer_enabled: "true" },
            corporate_action_coverage: {
              total_shares_checked: 42,
              held_equity_count: 42,
              nse_official_count: 39,
              bse_price_only_count: 3,
              uncovered_count: 0,
              checked_through: [2026, 12, 21].join("-"),
              nse_membership_date: [2026, 12, 21].join("-"),
              sync_enabled: true,
              proposer_enabled: true,
              summary_text:
                "Checked 42 shares to 21 Dec. 3 BSE-only shares were checked by price only.",
            },
          } as never
        }
        sampleMode={false}
        onUpdatePreferences={onUpdatePreferences}
        onRunJob={onRunJob}
        onOpenMcpTab={onOpenMcpTab}
        setErrMsg={setErrMsg}
        setStatusMsg={setStatusMsg}
      />
    );

    expect(
      screen.getByText(
        "Checked 42 shares to 21 Dec. 3 BSE-only shares were checked by price only."
      )
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /run proposer now/i }));
    await waitFor(() => {
      expect(onRunJob).toHaveBeenCalledWith("propose-corporate-actions");
    });

    fireEvent.click(screen.getByRole("switch", { name: /built-in corporate-action proposer/i }));
    await waitFor(() => {
      expect(onUpdatePreferences).toHaveBeenCalledWith({
        builtin_ca_proposer_enabled: "false",
      });
    });

    fireEvent.click(screen.getByRole("button", { name: /connected apps & ai/i }));
    expect(onOpenMcpTab).toHaveBeenCalled();
  });
});
