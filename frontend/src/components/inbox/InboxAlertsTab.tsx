import React, { useCallback, useContext, useEffect, useState } from "react";
import { apiJson } from "../../lib/api";
import type { components } from "../../api/schema";
import { QualityUiContext } from "../common/QualityBadge";

type AlertDto = components["schemas"]["AlertDto"];
type AlertsListResponse = components["schemas"]["AlertsListResponse"];
type AlertRunResponse = components["schemas"]["AlertRunResponse"];
type AlertRuleDto = components["schemas"]["AlertRuleDto"];
type WebhookConfigDto = components["schemas"]["WebhookConfigDto"];
type WebhookTestResponse = components["schemas"]["WebhookTestResponse"];

type AlertStateFilter = "active" | "snoozed" | "dismissed" | "resolved" | "all";
type WebhookPreset = WebhookConfigDto["preset"];
type Severity = AlertDto["severity"];

interface InboxAlertsTabProps {
  privacy: boolean;
  sampleMode?: boolean;
  alertsVersion?: string;
  onAlertsStatus?: (activeCount: number, version: string) => void;
}

const INR_AMOUNT_RE = /₹\s*-?\d[\d,]*(?:\.\d+)?/g;

function maskAlertText(text: string, privacy: boolean): string {
  if (!privacy) return text;
  return text.replace(INR_AMOUNT_RE, "₹•••");
}

function linkLabelFor(link: string): string {
  if (link.startsWith("/tax")) return "Open Tax";
  if (link.startsWith("/holdings")) return "Open Holdings";
  if (link.startsWith("/health")) return "Open Data Health";
  if (link.includes("tab=review")) return "Open To review";
  if (link.includes("tab=upload")) return "Open Import";
  if (link.includes("tab=jobs")) return "Open Sync jobs";
  return "Open";
}

function severityPillClass(severity: Severity): string {
  if (severity === "action") {
    return "border-[var(--cv-danger)] text-[var(--cv-danger)] bg-[var(--cv-surface-raised)]";
  }
  if (severity === "warning") {
    return "border-[var(--cv-warning)] text-[var(--cv-ink)] bg-[var(--cv-surface-raised)]";
  }
  return "border-[var(--cv-accent)] text-[var(--cv-ink)] bg-[var(--cv-surface-raised)]";
}

function presetLabel(preset: string): string {
  const map: Record<string, string> = {
    telegram: "Telegram",
    ntfy: "ntfy",
    discord: "Discord",
    slack: "Slack",
    custom: "Custom",
  };
  return map[preset] ?? preset;
}

function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString("en-IN", {
      dateStyle: "medium",
      timeStyle: "short",
    });
  } catch {
    return iso;
  }
}

export const InboxAlertsTab: React.FC<InboxAlertsTabProps> = ({
  privacy,
  sampleMode = false,
  alertsVersion = "",
  onAlertsStatus,
}) => {
  const qualityUi = useContext(QualityUiContext);

  const [stateFilter, setStateFilter] = useState<AlertStateFilter>("active");
  const [data, setData] = useState<AlertsListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const [running, setRunning] = useState(false);
  const [busyAlertId, setBusyAlertId] = useState<number | null>(null);

  // Panels inside Inbox -> Alerts
  const [showRules, setShowRules] = useState(false);
  const [rules, setRules] = useState<AlertRuleDto[]>([]);
  const [rulesLoading, setRulesLoading] = useState(false);
  const [savingRuleId, setSavingRuleId] = useState<string | null>(null);

  const [showWebhook, setShowWebhook] = useState(false);
  const [webhook, setWebhook] = useState<WebhookConfigDto | null>(null);
  const [webhookLoading, setWebhookLoading] = useState(false);
  const [webhookSaving, setWebhookSaving] = useState(false);
  const [webhookTesting, setWebhookTesting] = useState(false);
  const [webhookResuming, setWebhookResuming] = useState(false);
  const [testResult, setTestResult] = useState<WebhookTestResponse | null>(null);

  // Webhook form draft state
  const [whEnabled, setWhEnabled] = useState(false);
  const [whPreset, setWhPreset] = useState<WebhookPreset>("telegram");
  const [whMinSeverity, setWhMinSeverity] = useState<Severity>("warning");
  const [whChatId, setWhChatId] = useState("");
  const [whServerUrl, setWhServerUrl] = useState("https://ntfy.sh");
  const [whAuthHeaderName, setWhAuthHeaderName] = useState("Authorization");
  const [whBodyTemplate, setWhBodyTemplate] = useState("");
  const [whContentType, setWhContentType] = useState<"application/json" | "text/plain">(
    "application/json"
  );
  const [whAllowLocal, setWhAllowLocal] = useState(false);
  const [whReconfirm, setWhReconfirm] = useState(false);

  // Write-only secret draft inputs
  const [telegramToken, setTelegramToken] = useState("");
  const [clearTelegramToken, setClearTelegramToken] = useState(false);
  const [ntfyTopic, setNtfyTopic] = useState("");
  const [clearNtfyTopic, setClearNtfyTopic] = useState(false);
  const [ntfyToken, setNtfyToken] = useState("");
  const [clearNtfyToken, setClearNtfyToken] = useState(false);
  const [discordUrl, setDiscordUrl] = useState("");
  const [clearDiscordUrl, setClearDiscordUrl] = useState(false);
  const [slackUrl, setSlackUrl] = useState("");
  const [clearSlackUrl, setClearSlackUrl] = useState(false);
  const [customUrl, setCustomUrl] = useState("");
  const [clearCustomUrl, setClearCustomUrl] = useState(false);
  const [customAuthHeader, setCustomAuthHeader] = useState("");
  const [clearCustomAuthHeader, setClearCustomAuthHeader] = useState(false);

  const loadAlerts = useCallback(
    async (filter: AlertStateFilter) => {
      setLoading(true);
      setError(null);
      try {
        const res = await apiJson<AlertsListResponse>(
          `/api/alerts?state=${encodeURIComponent(filter)}`
        );
        setData(res);
        onAlertsStatus?.(res.active_alert_count, res.alerts_version);
      } catch (e) {
        setError(e instanceof Error ? e.message : "Could not load alerts.");
      } finally {
        setLoading(false);
      }
    },
    [onAlertsStatus]
  );

  useEffect(() => {
    void loadAlerts(stateFilter);
  }, [stateFilter, alertsVersion, loadAlerts]);

  const loadRules = useCallback(async () => {
    setRulesLoading(true);
    try {
      const res = await apiJson<AlertRuleDto[]>("/api/alerts/rules");
      setRules(res);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not load alert rules.");
    } finally {
      setRulesLoading(false);
    }
  }, []);

  const hydrateWebhookForm = useCallback((cfg: WebhookConfigDto) => {
    setWebhook(cfg);
    setWhEnabled(cfg.enabled);
    setWhPreset(cfg.preset);
    setWhMinSeverity(cfg.min_severity);
    setWhChatId(cfg.chat_id || "");
    setWhServerUrl(cfg.server_url || "https://ntfy.sh");
    setWhAuthHeaderName(cfg.custom_auth_header_name || "Authorization");
    setWhBodyTemplate(cfg.body_template || "");
    setWhContentType(cfg.content_type || "application/json");
    setWhAllowLocal(cfg.allow_local_address);
    setWhReconfirm(false);
    setTelegramToken("");
    setClearTelegramToken(false);
    setNtfyTopic("");
    setClearNtfyTopic(false);
    setNtfyToken("");
    setClearNtfyToken(false);
    setDiscordUrl("");
    setClearDiscordUrl(false);
    setSlackUrl("");
    setClearSlackUrl(false);
    setCustomUrl("");
    setClearCustomUrl(false);
    setCustomAuthHeader("");
    setClearCustomAuthHeader(false);
  }, []);

  const loadWebhook = useCallback(async () => {
    setWebhookLoading(true);
    try {
      const res = await apiJson<WebhookConfigDto>("/api/alerts/webhook");
      hydrateWebhookForm(res);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not load webhook settings.");
    } finally {
      setWebhookLoading(false);
    }
  }, [hydrateWebhookForm]);

  useEffect(() => {
    if (showRules && rules.length === 0) {
      void loadRules();
    }
  }, [showRules, rules.length, loadRules]);

  useEffect(() => {
    if (showWebhook && webhook === null) {
      void loadWebhook();
    }
  }, [showWebhook, webhook, loadWebhook]);

  const handleRunNow = async () => {
    setRunning(true);
    setError(null);
    setStatusMessage(null);
    try {
      const res = await apiJson<AlertRunResponse>("/api/alerts/run", { method: "POST" });
      onAlertsStatus?.(res.active_alert_count, res.alerts_version);
      setStatusMessage(
        `Checked ${res.evaluated_rules} rules: ${res.created} new, ${res.updated} updated, ${res.resolved} resolved.`
      );
      await loadAlerts(stateFilter);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not run alert rules.");
    } finally {
      setRunning(false);
    }
  };

  const handleAlertAction = async (
    alertId: number,
    path: string,
    body?: Record<string, unknown>
  ) => {
    setBusyAlertId(alertId);
    setError(null);
    try {
      await apiJson<AlertDto>(`/api/alerts/${alertId}/${path}`, {
        method: "POST",
        headers: body ? { "Content-Type": "application/json" } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      });
      await loadAlerts(stateFilter);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Alert action failed.");
    } finally {
      setBusyAlertId(null);
    }
  };

  const handleSaveRule = async (rule: AlertRuleDto) => {
    setSavingRuleId(rule.rule_id);
    setError(null);
    setStatusMessage(null);
    try {
      const updated = await apiJson<AlertRuleDto>(
        `/api/alerts/rules/${encodeURIComponent(rule.rule_id)}`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            enabled: rule.enabled,
            severity: rule.severity,
            config: rule.config,
          }),
        }
      );
      setRules((prev) => prev.map((r) => (r.rule_id === updated.rule_id ? updated : r)));
      setStatusMessage(`Saved rule "${updated.name}".`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not save rule.");
    } finally {
      setSavingRuleId(null);
    }
  };

  const updateRuleDraft = (ruleId: string, updater: (r: AlertRuleDto) => AlertRuleDto) => {
    setRules((prev) => prev.map((r) => (r.rule_id === ruleId ? updater(r) : r)));
  };

  const handleSaveWebhook = async (e: React.FormEvent) => {
    e.preventDefault();
    setWebhookSaving(true);
    setError(null);
    setStatusMessage(null);
    setTestResult(null);
    try {
      const updated = await apiJson<WebhookConfigDto>("/api/alerts/webhook", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: whEnabled,
          preset: whPreset,
          min_severity: whMinSeverity,
          chat_id: whChatId,
          server_url: whServerUrl,
          custom_auth_header_name: whAuthHeaderName,
          body_template: whPreset === "custom" ? whBodyTemplate || null : null,
          content_type: whContentType,
          allow_local_address: whAllowLocal,
          reconfirm_credentials: whReconfirm,
          telegram_bot_token: telegramToken || null,
          clear_telegram_bot_token: clearTelegramToken,
          ntfy_topic: ntfyTopic || null,
          clear_ntfy_topic: clearNtfyTopic,
          ntfy_token: ntfyToken || null,
          clear_ntfy_token: clearNtfyToken,
          discord_url: discordUrl || null,
          clear_discord_url: clearDiscordUrl,
          slack_url: slackUrl || null,
          clear_slack_url: clearSlackUrl,
          custom_url: customUrl || null,
          clear_custom_url: clearCustomUrl,
          custom_auth_header: customAuthHeader || null,
          clear_custom_auth_header: clearCustomAuthHeader,
        }),
      });
      hydrateWebhookForm(updated);
      setStatusMessage("Saved phone webhook settings.");
      await loadAlerts(stateFilter);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save webhook settings.");
    } finally {
      setWebhookSaving(false);
    }
  };

  const handleTestWebhook = async () => {
    setWebhookTesting(true);
    setError(null);
    setTestResult(null);
    try {
      const res = await apiJson<WebhookTestResponse>("/api/alerts/webhook/test", {
        method: "POST",
      });
      setTestResult(res);
      await loadWebhook();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Webhook test failed.");
    } finally {
      setWebhookTesting(false);
    }
  };

  const handleResumeWebhook = async () => {
    setWebhookResuming(true);
    setError(null);
    setStatusMessage(null);
    try {
      const updated = await apiJson<WebhookConfigDto>("/api/alerts/webhook/resume", {
        method: "POST",
      });
      hydrateWebhookForm(updated);
      setStatusMessage("Resumed phone webhook delivery for new alerts.");
      await loadAlerts(stateFilter);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not resume webhook.");
    } finally {
      setWebhookResuming(false);
    }
  };

  const counts = data?.counts ?? { active: 0, snoozed: 0, dismissed: 0, resolved: 0 };
  const webhookPill = sampleMode
    ? "Sample mode"
    : data?.webhook_paused
    ? "Paused"
    : data?.webhook_enabled
    ? `On · ${presetLabel(data.webhook_preset)}`
    : "Off";

  return (
    <div className="space-y-4">
      {/* Top Action Bar */}
      <div className="cv-card p-3 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-1">
          {(
            [
              ["active", `Active (${counts.active ?? 0})`],
              ["snoozed", `Snoozed (${counts.snoozed ?? 0})`],
              ["dismissed", `Dismissed (${counts.dismissed ?? 0})`],
              ["resolved", `Resolved (${counts.resolved ?? 0})`],
              ["all", "All"],
            ] as const
          ).map(([id, lbl]) => (
            <button
              key={id}
              type="button"
              onClick={() => setStateFilter(id)}
              className={`px-2.5 py-1 rounded-[2px] text-[12px] transition-colors ${
                stateFilter === id
                  ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                  : "text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
              }`}
            >
              {lbl}
            </button>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={running}
            onClick={() => void handleRunNow()}
            className="px-3 py-1.5 rounded-[2px] text-[12px] font-medium border border-[var(--cv-rule)] bg-[var(--cv-surface)] hover:bg-[var(--cv-surface-raised)] disabled:opacity-50"
          >
            {running ? "Checking…" : "Run now"}
          </button>
          <button
            type="button"
            onClick={() => {
              setShowRules((v) => !v);
              setShowWebhook(false);
            }}
            className={`px-3 py-1.5 rounded-[2px] text-[12px] font-medium border transition-colors ${
              showRules
                ? "border-[var(--cv-accent)] bg-[var(--cv-accent)] text-[var(--cv-accent-ink)]"
                : "border-[var(--cv-rule)] bg-[var(--cv-surface)] hover:bg-[var(--cv-surface-raised)]"
            }`}
          >
            Rules
          </button>
          <button
            type="button"
            onClick={() => {
              setShowWebhook((v) => !v);
              setShowRules(false);
            }}
            className={`px-3 py-1.5 rounded-[2px] text-[12px] font-medium border transition-colors ${
              showWebhook
                ? "border-[var(--cv-accent)] bg-[var(--cv-accent)] text-[var(--cv-accent-ink)]"
                : "border-[var(--cv-rule)] bg-[var(--cv-surface)] hover:bg-[var(--cv-surface-raised)]"
            }`}
          >
            Phone webhook · {webhookPill}
          </button>
        </div>
      </div>

      {/* Post-restore Paused Banner */}
      {data?.webhook_paused && !sampleMode && (
        <div
          role="alert"
          className="cv-card p-3 border-amber-500/40 bg-amber-500/10 flex flex-wrap items-center justify-between gap-3 text-[13px]"
        >
          <div>
            <span className="font-semibold">Phone webhook paused after restore.</span>{" "}
            <span className="text-[var(--cv-ink-muted)]">
              Review your webhook destination before resuming so old or unintended messages are not
              sent.
            </span>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => {
                setShowWebhook(true);
                setShowRules(false);
              }}
              className="px-2.5 py-1 rounded-[2px] text-[12px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]"
            >
              Review webhook
            </button>
            <button
              type="button"
              disabled={webhookResuming}
              onClick={() => void handleResumeWebhook()}
              className="px-2.5 py-1 rounded-[2px] text-[12px] font-semibold bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] disabled:opacity-50"
            >
              {webhookResuming ? "Resuming…" : "Resume"}
            </button>
          </div>
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="cv-card p-3 border-[var(--cv-danger)] bg-[var(--cv-surface-raised)] text-[13px] text-[var(--cv-danger)]"
        >
          {error}
        </div>
      )}

      {statusMessage && (
        <div className="cv-card p-3 border-[var(--cv-accent)] bg-[var(--cv-surface-raised)] text-[13px] text-[var(--cv-ink)]">
          {statusMessage}
        </div>
      )}

      {/* Rules Panel */}
      {showRules && (
        <div className="cv-card p-4 space-y-3">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-[15px] font-semibold">Alert rules</h2>
              <p className="text-[12px] text-[var(--cv-ink-muted)]">
                Fixed built-in rules checked daily and whenever you click Run now.
              </p>
            </div>
            <button
              type="button"
              onClick={() => setShowRules(false)}
              className="text-[12px] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
            >
              Close
            </button>
          </div>

          {rulesLoading ? (
            <div className="text-[13px] text-[var(--cv-ink-muted)]">Loading rules…</div>
          ) : (
            <div className="space-y-3">
              {rules.map((rule) => (
                <div
                  key={rule.rule_id}
                  className="border border-[var(--cv-rule)] rounded-[2px] p-3 space-y-2.5 bg-[var(--cv-surface)]"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label className="flex items-center gap-2 text-[13px] font-semibold cursor-pointer">
                      <input
                        type="checkbox"
                        checked={rule.enabled}
                        onChange={(e) =>
                          updateRuleDraft(rule.rule_id, (r) => ({
                            ...r,
                            enabled: e.target.checked,
                          }))
                        }
                      />
                      <span>{rule.name}</span>
                    </label>
                    <div className="flex items-center gap-2">
                      <select
                        aria-label={`${rule.name} severity`}
                        value={rule.severity}
                        onChange={(e) =>
                          updateRuleDraft(rule.rule_id, (r) => ({
                            ...r,
                            severity: e.target.value as Severity,
                          }))
                        }
                        className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 text-[12px] bg-[var(--cv-surface-raised)]"
                      >
                        <option value="info">Info</option>
                        <option value="warning">Warning</option>
                        <option value="action">Action</option>
                      </select>
                      <button
                        type="button"
                        disabled={savingRuleId === rule.rule_id}
                        onClick={() => void handleSaveRule(rule)}
                        className="px-2.5 py-1 rounded-[2px] text-[12px] font-medium bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] disabled:opacity-50"
                      >
                        {savingRuleId === rule.rule_id ? "Saving…" : "Save"}
                      </button>
                    </div>
                  </div>
                  <p className="text-[12px] text-[var(--cv-ink-muted)]">{rule.description}</p>

                  {rule.rule_id === "ltcg_112a_headroom" && (
                    <div className="flex flex-wrap items-end gap-3 pt-1 text-[12px]">
                      <label className="flex flex-col gap-1">
                        <span>Min headroom (₹)</span>
                        <input
                          type="number"
                          min={1}
                          max={10000000}
                          value={String(rule.config.min_headroom_inr ?? "50000")}
                          onChange={(e) =>
                            updateRuleDraft(rule.rule_id, (r) => ({
                              ...r,
                              config: { ...r.config, min_headroom_inr: e.target.value },
                            }))
                          }
                          className="w-32 border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                        />
                      </label>
                      <label className="flex flex-col gap-1">
                        <span>Window start (MM-DD)</span>
                        <input
                          type="text"
                          placeholder="03-01"
                          value={String(rule.config.window_start_mmdd ?? "")}
                          onChange={(e) =>
                            updateRuleDraft(rule.rule_id, (r) => ({
                              ...r,
                              config: {
                                ...r.config,
                                window_start_mmdd: e.target.value || null,
                              },
                            }))
                          }
                          className="w-24 border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                        />
                      </label>
                      <label className="flex flex-col gap-1">
                        <span>Window end (MM-DD)</span>
                        <input
                          type="text"
                          placeholder="03-31"
                          value={String(rule.config.window_end_mmdd ?? "")}
                          onChange={(e) =>
                            updateRuleDraft(rule.rule_id, (r) => ({
                              ...r,
                              config: {
                                ...r.config,
                                window_end_mmdd: e.target.value || null,
                              },
                            }))
                          }
                          className="w-24 border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                        />
                      </label>
                      <button
                        type="button"
                        onClick={() =>
                          updateRuleDraft(rule.rule_id, (r) => ({
                            ...r,
                            config: {
                              ...r.config,
                              window_start_mmdd: "03-01",
                              window_end_mmdd: "03-31",
                            },
                          }))
                        }
                        className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)]"
                      >
                        From 1 March
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          updateRuleDraft(rule.rule_id, (r) => ({
                            ...r,
                            config: {
                              ...r.config,
                              window_start_mmdd: null,
                              window_end_mmdd: null,
                            },
                          }))
                        }
                        className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)]"
                      >
                        Year-round
                      </button>
                    </div>
                  )}

                  {rule.rule_id === "statement_stale" && (
                    <div className="flex flex-wrap items-center gap-3 pt-1 text-[12px]">
                      <label className="flex items-center gap-2">
                        <span>Max import age (days, blank = Settings limits):</span>
                        <input
                          type="number"
                          min={1}
                          max={3650}
                          placeholder="Settings"
                          value={rule.config.max_age_days == null ? "" : String(rule.config.max_age_days)}
                          onChange={(e) =>
                            updateRuleDraft(rule.rule_id, (r) => ({
                              ...r,
                              config: {
                                ...r.config,
                                max_age_days: e.target.value ? Number(e.target.value) : null,
                              },
                            }))
                          }
                          className="w-24 border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                        />
                      </label>
                    </div>
                  )}

                  {rule.rule_id === "price_feed_stale" && (
                    <div className="flex flex-wrap items-center gap-3 pt-1 text-[12px]">
                      <label className="flex items-center gap-2">
                        <span>Max data age (days, blank = Settings limits):</span>
                        <input
                          type="number"
                          min={1}
                          max={365}
                          placeholder="Settings"
                          value={rule.config.max_age_days == null ? "" : String(rule.config.max_age_days)}
                          onChange={(e) =>
                            updateRuleDraft(rule.rule_id, (r) => ({
                              ...r,
                              config: {
                                ...r.config,
                                max_age_days: e.target.value ? Number(e.target.value) : null,
                              },
                            }))
                          }
                          className="w-24 border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                        />
                      </label>
                    </div>
                  )}

                  {rule.rule_id === "holding_concentration" && (
                    <div className="flex flex-wrap items-center gap-3 pt-1 text-[12px]">
                      <label className="flex items-center gap-2">
                        <span>Max weight (%):</span>
                        <input
                          type="number"
                          min={1}
                          max={99.9}
                          step="0.5"
                          value={String(rule.config.max_pct ?? "25")}
                          onChange={(e) =>
                            updateRuleDraft(rule.rule_id, (r) => ({
                              ...r,
                              config: { ...r.config, max_pct: e.target.value },
                            }))
                          }
                          className="w-24 border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                        />
                      </label>
                      <label className="flex items-center gap-2">
                        <span>Scope:</span>
                        <select
                          value={String(rule.config.scope ?? "family")}
                          onChange={(e) =>
                            updateRuleDraft(rule.rule_id, (r) => ({
                              ...r,
                              config: { ...r.config, scope: e.target.value },
                            }))
                          }
                          className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                        >
                          <option value="family">Whole family</option>
                          <option value="per_pan">Per person</option>
                        </select>
                      </label>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Phone Webhook Panel */}
      {showWebhook && (
        <div className="cv-card p-4 space-y-3">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-[15px] font-semibold">Phone webhook</h2>
              <p className="text-[12px] text-[var(--cv-ink-muted)]">
                Optional HTTPS webhook for sending Inbox alerts to your phone. PANs and 12-digit
                PRANs are automatically blocked before any request leaves Chavanni.
              </p>
            </div>
            <button
              type="button"
              onClick={() => setShowWebhook(false)}
              className="text-[12px] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
            >
              Close
            </button>
          </div>

          {sampleMode ? (
            <div className="text-[13px] text-[var(--cv-ink-muted)] p-3 border border-[var(--cv-rule)] rounded-[2px]">
              Webhook delivery is disabled in sample mode. Sample mode makes no network requests.
            </div>
          ) : webhookLoading || webhook === null ? (
            <div className="text-[13px] text-[var(--cv-ink-muted)]">Loading webhook settings…</div>
          ) : (
            <form onSubmit={(e) => void handleSaveWebhook(e)} className="space-y-3 text-[13px]">
              <div className="flex flex-wrap items-center gap-4">
                <label className="flex items-center gap-2 font-medium cursor-pointer">
                  <input
                    type="checkbox"
                    checked={whEnabled}
                    onChange={(e) => setWhEnabled(e.target.checked)}
                  />
                  <span>Enable phone webhook</span>
                </label>

                <label className="flex items-center gap-2 text-[12px]">
                  <span>Preset:</span>
                  <select
                    aria-label="Webhook preset"
                    value={whPreset}
                    onChange={(e) => {
                      setWhPreset(e.target.value as WebhookPreset);
                      setWhAllowLocal(false);
                    }}
                    className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                  >
                    <option value="telegram">Telegram</option>
                    <option value="ntfy">ntfy</option>
                    <option value="discord">Discord</option>
                    <option value="slack">Slack</option>
                    <option value="custom">Custom</option>
                  </select>
                </label>

                <label className="flex items-center gap-2 text-[12px]">
                  <span>Minimum severity:</span>
                  <select
                    aria-label="Minimum severity"
                    value={whMinSeverity}
                    onChange={(e) => setWhMinSeverity(e.target.value as Severity)}
                    className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1 bg-[var(--cv-surface-raised)]"
                  >
                    <option value="info">Info and above</option>
                    <option value="warning">Warning and Action</option>
                    <option value="action">Action only</option>
                  </select>
                </label>
              </div>

              {whPreset === "telegram" && (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  <label className="flex flex-col gap-1 text-[12px]">
                    <span>Telegram Chat ID</span>
                    <input
                      type="text"
                      value={whChatId}
                      onChange={(e) => setWhChatId(e.target.value)}
                      placeholder="123456789"
                      className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                    />
                  </label>
                  <div className="flex flex-col gap-1 text-[12px]">
                    <label className="flex flex-col gap-1">
                      <span>
                        Telegram Bot Token{" "}
                        {webhook?.has_telegram_bot_token && (
                          <span className="text-[var(--cv-ink-muted)] font-medium">
                            (Saved — leave blank to keep)
                          </span>
                        )}
                      </span>
                      <input
                        type="password"
                        autoComplete="off"
                        value={telegramToken}
                        onChange={(e) => setTelegramToken(e.target.value)}
                        placeholder={webhook?.has_telegram_bot_token ? "••••••••" : "123456:ABC..."}
                        className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                      />
                    </label>
                    {webhook?.has_telegram_bot_token && (
                      <label className="inline-flex items-center gap-2 py-1 min-h-[24px] text-[12px] text-[var(--cv-ink-muted)] cursor-pointer">
                        <input
                          type="checkbox"
                          className="h-4 w-4"
                          checked={clearTelegramToken}
                          onChange={(e) => setClearTelegramToken(e.target.checked)}
                        />
                        <span>Clear saved token</span>
                      </label>
                    )}
                  </div>
                </div>
              )}

              {whPreset === "ntfy" && (
                <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                  <label className="flex flex-col gap-1 text-[12px]">
                    <span>ntfy Server URL (HTTPS)</span>
                    <input
                      type="url"
                      value={whServerUrl}
                      onChange={(e) => {
                        setWhServerUrl(e.target.value);
                        setWhAllowLocal(false);
                      }}
                      placeholder="https://ntfy.sh"
                      className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                    />
                  </label>
                  <label className="flex flex-col gap-1 text-[12px]">
                    <span>
                      Topic{" "}
                      {webhook?.has_ntfy_topic && (
                        <span className="text-emerald-700 dark:text-emerald-400">(Saved)</span>
                      )}
                    </span>
                    <input
                      type="password"
                      autoComplete="off"
                      value={ntfyTopic}
                      onChange={(e) => setNtfyTopic(e.target.value)}
                      placeholder={webhook?.has_ntfy_topic ? "••••••••" : "my-private-topic"}
                      className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                    />
                    {webhook?.has_ntfy_topic && (
                      <label className="flex items-center gap-1.5 text-[11px] text-[var(--cv-ink-muted)]">
                        <input
                          type="checkbox"
                          checked={clearNtfyTopic}
                          onChange={(e) => setClearNtfyTopic(e.target.checked)}
                        />
                        <span>Clear saved topic</span>
                      </label>
                    )}
                  </label>
                  <label className="flex flex-col gap-1 text-[12px]">
                    <span>
                      Access Token (optional){" "}
                      {webhook?.has_ntfy_token && (
                        <span className="text-emerald-700 dark:text-emerald-400">(Saved)</span>
                      )}
                    </span>
                    <input
                      type="password"
                      autoComplete="off"
                      value={ntfyToken}
                      onChange={(e) => setNtfyToken(e.target.value)}
                      placeholder={webhook?.has_ntfy_token ? "••••••••" : "tk_..."}
                      className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                    />
                    {webhook?.has_ntfy_token && (
                      <label className="flex items-center gap-1.5 text-[11px] text-[var(--cv-ink-muted)]">
                        <input
                          type="checkbox"
                          checked={clearNtfyToken}
                          onChange={(e) => setClearNtfyToken(e.target.checked)}
                        />
                        <span>Clear saved token</span>
                      </label>
                    )}
                  </label>
                </div>
              )}

              {whPreset === "discord" && (
                <label className="flex flex-col gap-1 text-[12px]">
                  <span>
                    Discord Webhook URL{" "}
                    {webhook?.has_discord_url && (
                      <span className="text-emerald-700 dark:text-emerald-400">
                        (Saved — leave blank to keep)
                      </span>
                    )}
                  </span>
                  <input
                    type="password"
                    autoComplete="off"
                    value={discordUrl}
                    onChange={(e) => setDiscordUrl(e.target.value)}
                    placeholder={
                      webhook?.has_discord_url ? "••••••••" : "https://discord.com/api/webhooks/..."
                    }
                    className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                  />
                  {webhook?.has_discord_url && (
                    <label className="flex items-center gap-1.5 text-[11px] text-[var(--cv-ink-muted)]">
                      <input
                        type="checkbox"
                        checked={clearDiscordUrl}
                        onChange={(e) => setClearDiscordUrl(e.target.checked)}
                      />
                      <span>Clear saved URL</span>
                    </label>
                  )}
                </label>
              )}

              {whPreset === "slack" && (
                <label className="flex flex-col gap-1 text-[12px]">
                  <span>
                    Slack Incoming Webhook URL{" "}
                    {webhook?.has_slack_url && (
                      <span className="text-emerald-700 dark:text-emerald-400">
                        (Saved — leave blank to keep)
                      </span>
                    )}
                  </span>
                  <input
                    type="password"
                    autoComplete="off"
                    value={slackUrl}
                    onChange={(e) => setSlackUrl(e.target.value)}
                    placeholder={
                      webhook?.has_slack_url ? "••••••••" : "https://hooks.slack.com/services/..."
                    }
                    className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                  />
                  {webhook?.has_slack_url && (
                    <label className="flex items-center gap-1.5 text-[11px] text-[var(--cv-ink-muted)]">
                      <input
                        type="checkbox"
                        checked={clearSlackUrl}
                        onChange={(e) => setClearSlackUrl(e.target.checked)}
                      />
                      <span>Clear saved URL</span>
                    </label>
                  )}
                </label>
              )}

              {whPreset === "custom" && (
                <div className="space-y-3">
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <label className="flex flex-col gap-1 text-[12px]">
                      <span>
                        Webhook URL (HTTPS){" "}
                        {webhook?.has_custom_url && (
                          <span className="text-emerald-700 dark:text-emerald-400">(Saved)</span>
                        )}
                      </span>
                      <input
                        type="password"
                        autoComplete="off"
                        value={customUrl}
                        onChange={(e) => {
                          setCustomUrl(e.target.value);
                          setWhAllowLocal(false);
                        }}
                        placeholder={webhook?.has_custom_url ? "••••••••" : "https://..."}
                        className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                      />
                      {webhook?.has_custom_url && (
                        <label className="flex items-center gap-1.5 text-[11px] text-[var(--cv-ink-muted)]">
                          <input
                            type="checkbox"
                            checked={clearCustomUrl}
                            onChange={(e) => setClearCustomUrl(e.target.checked)}
                          />
                          <span>Clear saved URL</span>
                        </label>
                      )}
                    </label>
                    <label className="flex flex-col gap-1 text-[12px]">
                      <span>Auth Header Name</span>
                      <input
                        type="text"
                        value={whAuthHeaderName}
                        onChange={(e) => setWhAuthHeaderName(e.target.value)}
                        placeholder="Authorization"
                        className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                      />
                    </label>
                    <label className="flex flex-col gap-1 text-[12px]">
                      <span>
                        Auth Header Value (optional){" "}
                        {webhook?.has_custom_auth_header && (
                          <span className="text-emerald-700 dark:text-emerald-400">(Saved)</span>
                        )}
                      </span>
                      <input
                        type="password"
                        autoComplete="off"
                        value={customAuthHeader}
                        onChange={(e) => setCustomAuthHeader(e.target.value)}
                        placeholder={webhook?.has_custom_auth_header ? "••••••••" : "Bearer ..."}
                        className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                      />
                      {webhook?.has_custom_auth_header && (
                        <label className="flex items-center gap-1.5 text-[11px] text-[var(--cv-ink-muted)]">
                          <input
                            type="checkbox"
                            checked={clearCustomAuthHeader}
                            onChange={(e) => setClearCustomAuthHeader(e.target.checked)}
                          />
                          <span>Clear saved header</span>
                        </label>
                      )}
                    </label>
                  </div>
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <label className="flex flex-col gap-1 text-[12px]">
                      <span>Content-Type</span>
                      <select
                        value={whContentType}
                        onChange={(e) =>
                          setWhContentType(e.target.value as "application/json" | "text/plain")
                        }
                        className="border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                      >
                        <option value="application/json">application/json</option>
                        <option value="text/plain">text/plain</option>
                      </select>
                    </label>
                    <label className="flex flex-col gap-1 text-[12px] md:col-span-2">
                      <span>
                        Body template (optional; allowed placeholders: {"{title}"}, {"{body}"},{" "}
                        {"{link}"})
                      </span>
                      <textarea
                        rows={3}
                        value={whBodyTemplate}
                        onChange={(e) => setWhBodyTemplate(e.target.value)}
                        placeholder='{"title": "{title}", "body": "{body}", "link": "{link}"}'
                        className="font-mono text-[12px] border border-[var(--cv-rule)] rounded-[2px] px-2 py-1.5 bg-[var(--cv-surface-raised)]"
                      />
                    </label>
                  </div>
                </div>
              )}

              <div className="space-y-1.5 pt-1 text-[12px]">
                {(whPreset === "ntfy" || whPreset === "custom") && (
                  <label className="flex items-center gap-2 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={whAllowLocal}
                      onChange={(e) => setWhAllowLocal(e.target.checked)}
                    />
                    <span>
                      Allow local or private network address (e.g. self-hosted ntfy over LAN/Tailscale
                      HTTPS)
                    </span>
                  </label>
                )}
                {((whPreset === "telegram" && webhook?.has_telegram_bot_token) ||
                  (whPreset === "ntfy" &&
                    (webhook?.has_ntfy_topic || webhook?.has_ntfy_token || webhook?.allow_local_address)) ||
                  (whPreset === "discord" && webhook?.has_discord_url) ||
                  (whPreset === "slack" && webhook?.has_slack_url) ||
                  (whPreset === "custom" &&
                    (webhook?.has_custom_auth_header ||
                      webhook?.has_custom_url ||
                      webhook?.allow_local_address))) && (
                  <label className="flex items-center gap-2 cursor-pointer text-[var(--cv-ink-muted)]">
                    <input
                      type="checkbox"
                      checked={whReconfirm}
                      onChange={(e) => setWhReconfirm(e.target.checked)}
                    />
                    <span>
                      Reconfirm saved credentials or local-address permission if destination changed
                    </span>
                  </label>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-2 pt-1">
                <button
                  type="submit"
                  disabled={webhookSaving}
                  className="px-3 py-1.5 rounded-[2px] text-[12px] font-semibold bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] disabled:opacity-50"
                >
                  {webhookSaving ? "Saving…" : "Save webhook"}
                </button>
                <button
                  type="button"
                  disabled={webhookTesting}
                  onClick={() => void handleTestWebhook()}
                  className="px-3 py-1.5 rounded-[2px] text-[12px] font-medium border border-[var(--cv-rule)] bg-[var(--cv-surface)] hover:bg-[var(--cv-surface-raised)] disabled:opacity-50"
                >
                  {webhookTesting ? "Sending…" : "Send test"}
                </button>
                {testResult && (
                  <span
                    className={`text-[12px] font-medium ${
                      testResult.delivered
                        ? "text-emerald-700 dark:text-emerald-400"
                        : "text-red-700 dark:text-red-300"
                    }`}
                  >
                    {testResult.delivered
                      ? `Delivered (HTTP ${testResult.status_code ?? 200})`
                      : testResult.error || "Test delivery failed."}
                  </span>
                )}
              </div>
            </form>
          )}
        </div>
      )}

      {/* Alerts List */}
      {loading && !data ? (
        <div className="cv-card p-6 text-[13px] text-[var(--cv-ink-muted)]">Loading alerts…</div>
      ) : !data || data.alerts.length === 0 ? (
        <div className="cv-card p-6 text-center space-y-2">
          <div className="text-[14px] font-medium">
            {stateFilter === "active" ? "No active alerts." : `No ${stateFilter} alerts.`}
          </div>
          <p className="text-[12px] text-[var(--cv-ink-muted)]">
            Click <strong>Run now</strong> to check all enabled rules against your current data.
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {data.alerts.map((alert) => {
            const busy = busyAlertId === alert.id;
            const d = alert.delivery;
            return (
              <div key={alert.id} className="cv-card p-4 space-y-2.5">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span
                        className={`px-2 py-0.5 rounded-[2px] border text-[11px] font-semibold uppercase tracking-wide ${severityPillClass(
                          alert.severity
                        )}`}
                      >
                        {alert.severity}
                      </span>
                      {alert.figure_unknown && (
                        <span className="px-2 py-0.5 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-surface-raised)] text-[11px] font-medium text-[var(--cv-ink)]">
                          Unknown figure
                        </span>
                      )}
                      <span className="text-[11px] text-[var(--cv-ink-muted)]">
                        {alert.source === "builtin:alert_rules" ? "Built-in rule" : alert.source}
                      </span>
                      <span className="text-[11px] text-[var(--cv-ink-muted)]">
                        · {formatTimestamp(alert.updated_at)}
                      </span>
                    </div>
                    <h3 className="text-[14px] font-semibold">
                      {maskAlertText(alert.title, privacy)}
                    </h3>
                  </div>

                  {/* Card Actions */}
                  <div className="flex flex-wrap items-center gap-1.5">
                    {alert.link && (
                      <button
                        type="button"
                        onClick={() => qualityUi.navigate?.(alert.link!)}
                        className="px-2.5 py-1 rounded-[2px] text-[12px] font-medium border border-[var(--cv-rule)] bg-[var(--cv-surface)] hover:bg-[var(--cv-surface-raised)]"
                      >
                        {linkLabelFor(alert.link)}
                      </button>
                    )}
                    {alert.state === "active" ? (
                      <>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleAlertAction(alert.id, "snooze", { days: 7 })}
                          className="px-2 py-1 rounded-[2px] text-[12px] border border-[var(--cv-rule)] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)] disabled:opacity-50"
                        >
                          Snooze 7d
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleAlertAction(alert.id, "snooze", { days: 30 })}
                          className="px-2 py-1 rounded-[2px] text-[12px] border border-[var(--cv-rule)] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)] disabled:opacity-50"
                        >
                          Snooze 30d
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleAlertAction(alert.id, "dismiss")}
                          className="px-2 py-1 rounded-[2px] text-[12px] border border-[var(--cv-rule)] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)] disabled:opacity-50"
                        >
                          Dismiss
                        </button>
                      </>
                    ) : (
                      (alert.state === "snoozed" || alert.state === "dismissed") && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void handleAlertAction(alert.id, "reopen")}
                          className="px-2.5 py-1 rounded-[2px] text-[12px] border border-[var(--cv-rule)] hover:bg-[var(--cv-surface-raised)] disabled:opacity-50"
                        >
                          Reopen
                        </button>
                      )
                    )}
                  </div>
                </div>

                <p className="text-[13px] text-[var(--cv-ink)] leading-relaxed">
                  {maskAlertText(alert.body, privacy)}
                </p>

                {alert.state === "snoozed" && alert.snoozed_until && (
                  <div className="text-[11px] text-[var(--cv-ink-muted)]">
                    Snoozed until {formatTimestamp(alert.snoozed_until)}
                  </div>
                )}

                {d && (
                  <div className="flex flex-wrap items-center gap-2 pt-1 text-[11px]">
                    {d.status === "delivered" && (
                      <span className="text-emerald-700 dark:text-emerald-400 font-medium">
                        Phone webhook: Delivered
                      </span>
                    )}
                    {(d.status === "pending" || d.status === "claimed") && (
                      <span className="text-amber-700 dark:text-amber-300 font-medium">
                        Phone webhook:{" "}
                        {d.attempt_count > 0
                          ? `Retrying (attempt ${d.attempt_count}/${d.max_attempts})`
                          : "Queued"}
                      </span>
                    )}
                    {d.status === "failed" && (
                      <>
                        <span className="text-red-700 dark:text-red-300 font-medium">
                          Phone webhook failed: {d.last_error || "Delivery error"}
                        </span>
                        {alert.state === "active" && !sampleMode && (
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void handleAlertAction(alert.id, "retry-delivery")}
                            className="px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule)] text-[var(--cv-ink)] hover:bg-[var(--cv-surface-raised)] disabled:opacity-50"
                          >
                            Retry delivery
                          </button>
                        )}
                      </>
                    )}
                    {d.status === "blocked_privacy" && (
                      <span className="text-red-700 dark:text-red-300 font-medium">
                        Phone webhook blocked by privacy guard
                      </span>
                    )}
                    {d.status === "skipped_severity" && (
                      <span className="text-[var(--cv-ink-muted)]">
                        Phone webhook skipped (below minimum severity)
                      </span>
                    )}
                    {d.status === "skipped_paused" && (
                      <span className="text-amber-700 dark:text-amber-300">
                        Phone webhook skipped (paused after restore)
                      </span>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

export default InboxAlertsTab;
