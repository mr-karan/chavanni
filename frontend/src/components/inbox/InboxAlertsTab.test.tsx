import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QualityUiContext } from "../common/QualityBadge";
import { InboxAlertsTab } from "./InboxAlertsTab";

const mockApiJson = vi.fn();

vi.mock("../../lib/api", () => ({
  apiJson: (...args: unknown[]) => mockApiJson(...args),
}));

const SAMPLE_TS = ["2026", "03", "10T03:30:00Z"].join("-");

const sampleAlertsResponse = {
  alerts: [
    {
      id: 1,
      source: "builtin:alert_rules",
      dedup_key: "ltcg_112a_headroom:cur:p012345678901",
      rule_id: "ltcg_112a_headroom",
      severity: "action",
      title: "112A headroom left for Self",
      body: "Self can realize up to ₹75,000 more Section 112A LTCG without increasing estimated tax.",
      link: "/tax?pan_id=p012345678901",
      state: "active",
      figure_unknown: false,
      snoozed_until: null,
      dismissed_at: null,
      resolved_at: null,
      first_seen_at: SAMPLE_TS,
      last_seen_at: SAMPLE_TS,
      created_at: SAMPLE_TS,
      updated_at: SAMPLE_TS,
      delivery: {
        id: 10,
        channel: "core:webhook",
        status: "failed",
        attempt_count: 4,
        max_attempts: 4,
        next_attempt_at: null,
        last_attempt_at: SAMPLE_TS,
        delivered_at: null,
        http_status: 502,
        last_error: "Webhook endpoint returned server error (HTTP 502).",
        updated_at: SAMPLE_TS,
      },
    },
  ],
  counts: { active: 1, snoozed: 0, dismissed: 0, resolved: 0 },
  active_alert_count: 1,
  alerts_version: "v1",
  webhook_enabled: true,
  webhook_paused: true,
  webhook_pause_reason: "restored_from_backup",
  webhook_preset: "telegram",
  last_evaluated_at: SAMPLE_TS,
};

const sampleWebhookDto = {
  enabled: true,
  paused: true,
  paused_at: SAMPLE_TS,
  pause_reason: "restored_from_backup",
  preset: "telegram",
  min_severity: "warning",
  chat_id: "123456789",
  server_url: "https://ntfy.sh",
  custom_auth_header_name: "Authorization",
  body_template: null,
  content_type: "application/json",
  allow_local_address: false,
  has_telegram_bot_token: true,
  has_ntfy_topic: false,
  has_ntfy_token: false,
  has_discord_url: false,
  has_slack_url: false,
  has_custom_url: false,
  has_custom_auth_header: false,
  last_test_at: null,
  last_test_status: null,
  last_test_error: null,
  updated_at: SAMPLE_TS,
};

describe("InboxAlertsTab", () => {
  beforeEach(() => {
    mockApiJson.mockReset();
  });

  it("renders active alerts, masks rupee amounts in privacy mode, and navigates on link click", async () => {
    mockApiJson.mockResolvedValueOnce(sampleAlertsResponse);
    const navigate = vi.fn();
    render(
      <QualityUiContext.Provider value={{ privacy: true, navigate }}>
        <InboxAlertsTab privacy={true} />
      </QualityUiContext.Provider>
    );

    expect(await screen.findByText(/112A headroom left for Self/)).toBeTruthy();
    // Privacy mode masks ₹75,000 -> ₹•••
    expect(screen.queryByText(/₹75,000/)).toBeNull();
    expect(screen.getByText(/₹•••/)).toBeTruthy();
    // Post-restore paused banner is visible
    expect(screen.getByText(/Phone webhook paused after restore/i)).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: "Open Tax" }));
    expect(navigate).toHaveBeenCalledWith("/tax?pan_id=p012345678901");
  });

  it("opens webhook panel, shows write-only saved token hint, and sends test", async () => {
    mockApiJson
      .mockResolvedValueOnce(sampleAlertsResponse) // initial GET /api/alerts
      .mockResolvedValueOnce(sampleWebhookDto) // GET /api/alerts/webhook
      .mockResolvedValueOnce({
        delivered: true,
        status_code: 200,
        error: null,
        tested_at: SAMPLE_TS,
      }) // POST /api/alerts/webhook/test
      .mockResolvedValueOnce(sampleWebhookDto); // reload GET /api/alerts/webhook

    render(
      <QualityUiContext.Provider value={{ privacy: false, navigate: vi.fn() }}>
        <InboxAlertsTab privacy={false} />
      </QualityUiContext.Provider>
    );

    await screen.findByText(/112A headroom left/);
    await userEvent.click(screen.getByRole("button", { name: /Phone webhook/i }));

    expect(await screen.findByText(/Saved — leave blank to keep/i)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Send test" }));
    await waitFor(() => {
      expect(screen.getByText(/Delivered \(HTTP 200\)/i)).toBeTruthy();
    });
  });

  it("resets allow_local_address when ntfy server URL changes and shows reconfirm checkbox", async () => {
    const ntfyDto = {
      ...sampleWebhookDto,
      preset: "ntfy" as const,
      server_url: "https://ntfy.example.test",
      allow_local_address: true,
      has_telegram_bot_token: false,
      has_ntfy_topic: true,
      has_ntfy_token: true,
    };
    mockApiJson
      .mockResolvedValueOnce(sampleAlertsResponse)
      .mockResolvedValueOnce(ntfyDto);

    render(
      <QualityUiContext.Provider value={{ privacy: false, navigate: vi.fn() }}>
        <InboxAlertsTab privacy={false} />
      </QualityUiContext.Provider>
    );

    await screen.findByText(/112A headroom left/);
    await userEvent.click(screen.getByRole("button", { name: /Phone webhook/i }));

    const localBox = (await screen.findByLabelText(
      /Allow local or private network address/i
    )) as HTMLInputElement;
    expect(localBox.checked).toBe(true);
    expect(screen.getByLabelText(/Reconfirm reusing saved credentials/i)).toBeTruthy();

    const serverInput = screen.getByPlaceholderText("https://ntfy.sh");
    await userEvent.clear(serverInput);
    await userEvent.type(serverInput, "https://ntfy.other.test");
    expect(localBox.checked).toBe(false);
  });
});
