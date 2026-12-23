import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SettingsMcpTab } from "./SettingsMcpTab";

describe("SettingsMcpTab", () => {
  it("supports permission presets, privacy warning, 4-state status, and Pause/Resume controls", async () => {
    const onCreate = vi.fn().mockResolvedValue({
      id: 10,
      label: "Claude",
      token_prefix: "chv_12345678",
      token: "chv_12345678_secret",
      expires_at: null,
      permissions: ["read", "submit", "propose"],
      allowed_pans: null,
    });
    const onPause = vi.fn().mockResolvedValue(undefined);
    const onResume = vi.fn().mockResolvedValue(undefined);
    const onRevoke = vi.fn().mockResolvedValue(undefined);
    const onToggleAutoApply = vi.fn().mockResolvedValue(undefined);
    const threeDaysAgo = new Date(Date.now() - 3 * 24 * 60 * 60 * 1000).toISOString();

    render(
      <SettingsMcpTab
        summary={null}
        mcpTokens={[
          {
            id: 1,
            label: "Active Agent",
            token_prefix: "chv_active01",
            created_at: new Date(2026, 0, 1).toISOString(),
            last_used_at: null,
            revoked_at: null,
            paused_at: null,
            expires_at: new Date(Date.now() + 10 * 24 * 60 * 60 * 1000).toISOString(),
            expired: false,
            expiring_soon: true,
            permissions: ["read", "submit", "propose"],
            auto_apply_cas: false,
            allowed_pans: null,
            last_run: {
              app_name: "chavanni-imap-cas",
              app_version: "0.1.0",
              last_run_at: threeDaysAgo,
              last_success_at: threeDaysAgo,
              coverage: "INBOX · last 14d",
              stats: { submitted: 0 },
              errors: [],
            },
          },
          {
            id: 2,
            label: "Paused Agent",
            token_prefix: "chv_paused02",
            created_at: new Date(2026, 0, 1).toISOString(),
            last_used_at: null,
            revoked_at: null,
            paused_at: new Date(2026, 0, 2).toISOString(),
            expires_at: null,
            expired: false,
            expiring_soon: false,
            permissions: ["submit"],
            auto_apply_cas: true,
            allowed_pans: null,
            last_run: null,
          },
          {
            id: 3,
            label: "Expired Token",
            token_prefix: "chv_expire03",
            created_at: new Date(2025, 0, 1).toISOString(),
            last_used_at: null,
            revoked_at: null,
            paused_at: null,
            expires_at: new Date(2025, 1, 1).toISOString(),
            expired: true,
            expiring_soon: false,
            permissions: ["read"],
            auto_apply_cas: false,
            allowed_pans: null,
            last_run: null,
          },
          {
            id: 4,
            label: "Revoked Token",
            token_prefix: "chv_revoke04",
            created_at: new Date(2025, 0, 1).toISOString(),
            last_used_at: null,
            revoked_at: new Date(2025, 0, 5).toISOString(),
            paused_at: null,
            expires_at: null,
            expired: false,
            expiring_soon: false,
            permissions: ["read"],
            auto_apply_cas: false,
            allowed_pans: null,
            last_run: null,
          },
        ]}
        pans={[]}
        tokenLabel="Claude"
        setTokenLabel={vi.fn()}
        createdToken={null}
        setCreatedToken={vi.fn()}
        tokenExpiry="365"
        setTokenExpiry={vi.fn()}
        tokenPanIds={[]}
        setTokenPanIds={vi.fn()}
        confirmRevokeId={null}
        setConfirmRevokeId={vi.fn()}
        copiedKey={null}
        copyFailedKey={null}
        copyText={vi.fn()}
        httpConfigSnippet="{}"
        stdioConfigSnippet="{}"
        onCreateMcpToken={onCreate}
        onToggleAutoApplyCas={onToggleAutoApply}
        onPauseMcpToken={onPause}
        onResumeMcpToken={onResume}
        onRevokeMcpToken={onRevoke}
        onUpdatePreferences={vi.fn()}
        setErrMsg={vi.fn()}
        setStatusMsg={vi.fn()}
      />
    );

    expect(screen.getByText(/Privacy note:/)).toBeTruthy();
    expect(screen.getByText("Active")).toBeTruthy();
    expect(screen.getByText("Paused")).toBeTruthy();
    expect(screen.getByText("Expired")).toBeTruthy();
    expect(screen.getByText("Revoked")).toBeTruthy();
    expect(screen.getByText("Expiring soon")).toBeTruthy();
    expect(screen.getByText(/Last seen 3 days ago/)).toBeTruthy();
    expect(screen.queryByText("Failed")).toBeNull();

    // Select AI agent preset and submit (default expiry 365 days, auto_apply_cas off by default)
    fireEvent.click(screen.getByLabelText(/AI agent/));
    fireEvent.click(screen.getByRole("button", { name: "Create token" }));
    await waitFor(() => {
      expect(onCreate).toHaveBeenCalledWith("Claude", 365, null, "ai_agent", false);
    });

    // Toggle auto_apply_cas on Active Agent
    fireEvent.click(screen.getByRole("switch", { name: "Auto-apply CAS for Active Agent" }));
    await waitFor(() => expect(onToggleAutoApply).toHaveBeenCalledWith(1, true));

    // Pause active token and resume paused token
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(onPause).toHaveBeenCalledWith(1));

    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(onResume).toHaveBeenCalledWith(2));
  });
});
