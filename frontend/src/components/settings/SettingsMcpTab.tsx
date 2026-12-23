import { Check, Copy, Pause, Play, Plus, ShieldCheck, Trash2 } from "lucide-react";
import React, { useState } from "react";
import type { components } from "../../api/schema";
import { ToggleSwitch } from "../common/ToggleSwitch";
import { formatIst, formatIstDate } from "../../lib/istDate";
import { maskPan, maskPanText } from "../../lib/pan";
import { SettingsMcpConfig } from "./SettingsMcpConfig";

type SettingsSummaryResponse = components["schemas"]["SettingsSummaryResponse"];
type McpTokenDto = components["schemas"]["McpTokenDto"];
type McpTokenCreatedResponse = components["schemas"]["McpTokenCreatedResponse"];
type PanDto = components["schemas"]["PanDto"];
type PreferencesUpdateResponse = components["schemas"]["PreferencesUpdateResponse"];

export type McpPreset = "read_only" | "submit_only" | "ai_agent";

const PRESET_OPTIONS: Array<{
  id: McpPreset;
  label: string;
  permissionsLabel: string;
  description: string;
}> = [
  {
    id: "read_only",
    label: "Read only",
    permissionsLabel: "read",
    description: "Can answer portfolio questions via read-only tools. Cannot submit or propose changes.",
  },
  {
    id: "submit_only",
    label: "Submit only",
    permissionsLabel: "submit",
    description:
      "Can submit statement-v1 payloads to Inbox for your approval. Cannot read your portfolio.",
  },
  {
    id: "ai_agent",
    label: "AI agent",
    permissionsLabel: "read, submit, propose",
    description:
      "Can read your portfolio, submit statements, and propose corporate actions or bulk transaction edits and deletions. Every write waits in Inbox.",
  },
];

function formatPermissions(perms?: string[]): string {
  const list = perms && perms.length > 0 ? perms : ["read"];
  return list.join(", ");
}

function formatLastSeen(iso: string): string {
  const ms = Date.now() - Date.parse(iso);
  if (!Number.isFinite(ms) || ms < 0) return "Last seen just now";
  const mins = Math.floor(ms / 60_000);
  if (mins < 60) return mins <= 1 ? "Last seen just now" : `Last seen ${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `Last seen ${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `Last seen ${days} day${days === 1 ? "" : "s"} ago`;
}

export const SettingsMcpTab: React.FC<{
  summary: SettingsSummaryResponse | null;
  mcpTokens: McpTokenDto[];
  pans: PanDto[];
  sampleMode?: boolean;
  tokenLabel: string;
  setTokenLabel: React.Dispatch<React.SetStateAction<string>>;
  createdToken: McpTokenCreatedResponse | null;
  setCreatedToken: React.Dispatch<React.SetStateAction<McpTokenCreatedResponse | null>>;
  tokenExpiry: string;
  setTokenExpiry: React.Dispatch<React.SetStateAction<string>>;
  tokenPanIds: string[];
  setTokenPanIds: React.Dispatch<React.SetStateAction<string[]>>;
  confirmRevokeId: number | null;
  setConfirmRevokeId: React.Dispatch<React.SetStateAction<number | null>>;
  copiedKey: string | null;
  copyFailedKey: string | null;
  copyText: (key: string, text: string) => Promise<void>;
  httpConfigSnippet: string;
  stdioConfigSnippet: string;
  onCreateMcpToken: (
    label: string,
    expiresInDays: number | null,
    panIds: string[] | null,
    preset?: McpPreset,
    autoApplyCas?: boolean
  ) => Promise<McpTokenCreatedResponse>;
  onToggleAutoApplyCas?: (id: number, enabled: boolean) => Promise<void>;
  onPauseMcpToken?: (id: number) => Promise<void>;
  onResumeMcpToken?: (id: number) => Promise<void>;
  onRevokeMcpToken: (id: number) => Promise<void>;
  onUpdatePreferences: (
    prefs: Record<string, string>,
    confirmBackupSecondDir?: boolean
  ) => Promise<PreferencesUpdateResponse>;
  setErrMsg: React.Dispatch<React.SetStateAction<string | null>>;
  setStatusMsg: React.Dispatch<React.SetStateAction<string | null>>;
}> = ({
  summary,
  mcpTokens,
  pans,
  sampleMode = false,
  tokenLabel,
  setTokenLabel,
  createdToken,
  setCreatedToken,
  tokenExpiry,
  setTokenExpiry,
  tokenPanIds,
  setTokenPanIds,
  confirmRevokeId,
  setConfirmRevokeId,
  copiedKey,
  copyFailedKey,
  copyText,
  httpConfigSnippet,
  stdioConfigSnippet,
  onCreateMcpToken,
  onToggleAutoApplyCas,
  onPauseMcpToken,
  onResumeMcpToken,
  onRevokeMcpToken,
  onUpdatePreferences,
  setErrMsg,
  setStatusMsg,
}) => {
  const [tokenPreset, setTokenPreset] = useState<McpPreset>("read_only");
  const [autoApplyCas, setAutoApplyCas] = useState(false);
  const [busyTokenId, setBusyTokenId] = useState<number | null>(null);
  const presetHasSubmit = tokenPreset === "submit_only" || tokenPreset === "ai_agent";

  return (
    <div className="space-y-5">
      <div className="cv-card p-5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-[16px] font-semibold flex flex-wrap items-center gap-2">
              <span>Connected apps &amp; AI</span>
              <span className="px-2 py-0.5 text-[11px] rounded-[2px] border border-[var(--cv-gain)]/40 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)]">
                Inbox approval required for changes
              </span>
            </h2>
            <p className="text-[12px] text-[var(--cv-ink-muted)] mt-1">
              Allows AI clients and connected apps to connect via MCP at{" "}
              <span className="font-mono-code text-[var(--cv-ink)]">
                {summary?.mcp_http_url || "/mcp"}
              </span>{" "}
              and REST at{" "}
              <span className="font-mono-code text-[var(--cv-ink)]">/api/ext</span> using a Bearer
              token. Also available standalone via{" "}
              <span className="font-mono-code">chavanni mcp --http --port 8766</span>, which listens
              on this machine only and serves plain HTTP; put a TLS proxy in front before using it
              from another machine.
            </p>
          </div>

          <ToggleSwitch
            checked={!!summary?.mcp_http_enabled}
            disabled={sampleMode}
            label={summary?.mcp_http_enabled ? "Enabled" : "Disabled"}
            ariaLabel="Toggle Network Streamable HTTP MCP"
            onChange={async (nextBool) => {
              setErrMsg(null);
              try {
                await onUpdatePreferences({ mcp_http_enabled: nextBool ? "true" : "false" });
                setStatusMsg(
                  nextBool
                    ? "Connected apps & MCP HTTP access enabled."
                    : "Connected apps & MCP HTTP access disabled."
                );
              } catch (err) {
                setErrMsg(err instanceof Error ? err.message : "Failed to update preference");
              }
            }}
          />
        </div>
        <div
          role="note"
          className="p-3 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12px] text-[var(--cv-ink)]"
        >
          <strong>Privacy note:</strong> any app or AI token with <strong>read</strong> permission
          can read your portfolio and send those figures elsewhere. Tokens with{" "}
          <strong>submit</strong> or <strong>propose</strong> wait in{" "}
          <strong>Inbox → To review</strong> unless you explicitly turn on{" "}
          <strong>Auto-apply CAS</strong> for that token (for email apps, DKIM is verified by the
          email app while Chavanni enforces the other 5 checks server-side).
        </div>
      </div>

      {/* Create Bearer Token */}
      <div className="cv-card p-5 space-y-3">
        <h3 className="text-[14px] font-semibold">Issue MCP Bearer token</h3>
        {sampleMode && (
          <p className="text-[12px] text-[var(--cv-warning)]">
            MCP tokens belong to your real installation and cannot be created or changed in Sample
            Data mode.
          </p>
        )}
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setErrMsg(null);
            try {
              const res = await onCreateMcpToken(
                tokenLabel,
                tokenExpiry === "" ? null : Number(tokenExpiry),
                tokenPanIds.length > 0 ? tokenPanIds : null,
                tokenPreset,
                presetHasSubmit ? autoApplyCas : false
              );
              setCreatedToken(res);
              setTokenLabel("");
              setTokenExpiry("365");
              setTokenPanIds([]);
              setTokenPreset("read_only");
              setAutoApplyCas(false);
            } catch (err) {
              setErrMsg(err instanceof Error ? err.message : "Failed to create token");
            }
          }}
          className="space-y-3"
        >
          <div className="flex flex-wrap items-center gap-2">
            <input
              type="text"
              required
              disabled={sampleMode}
              value={tokenLabel}
              onChange={(e) => setTokenLabel(e.target.value)}
              placeholder="Client name (e.g. Laptop Claude Code)"
              className="flex-1 min-w-[220px] px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[13px] disabled:opacity-50"
            />
            <label className="inline-flex items-center gap-1.5 text-[12px] text-[var(--cv-ink-muted)]">
              <span>Expires</span>
              <select
                value={tokenExpiry}
                disabled={sampleMode}
                onChange={(e) => setTokenExpiry(e.target.value)}
                aria-label="Token expiry"
                className="px-2 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[13px] text-[var(--cv-ink)] disabled:opacity-50"
              >
                <option value="30">in 30 days</option>
                <option value="90">in 90 days</option>
                <option value="365">in 1 year</option>
                <option value="">never</option>
              </select>
            </label>
            <button
              type="submit"
              disabled={sampleMode}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[13px] font-semibold transition-colors disabled:opacity-50"
            >
              <Plus className="w-3.5 h-3.5" />
              <span>Create token</span>
            </button>
          </div>

          <fieldset className="text-[12px] space-y-1.5" disabled={sampleMode}>
            <legend className="text-[var(--cv-ink-muted)] font-semibold mb-1">
              Permission preset
            </legend>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
              {PRESET_OPTIONS.map((opt) => (
                <label
                  key={opt.id}
                  className={`flex items-start gap-2 p-2.5 rounded-[2px] border cursor-pointer ${
                    tokenPreset === opt.id
                      ? "border-[var(--cv-accent)] bg-[var(--cv-accent)]/5"
                      : "border-[var(--cv-rule)]"
                  }`}
                >
                  <input
                    type="radio"
                    name="mcp-token-preset"
                    value={opt.id}
                    checked={tokenPreset === opt.id}
                    onChange={() => setTokenPreset(opt.id)}
                    className="mt-0.5"
                  />
                  <div>
                    <div className="font-semibold text-[var(--cv-ink)]">
                      {opt.label}{" "}
                      <span className="font-mono-code text-[10.5px] font-normal text-[var(--cv-ink-muted)]">
                        ({opt.permissionsLabel})
                      </span>
                    </div>
                    <p className="text-[11px] text-[var(--cv-ink-muted)] mt-0.5">
                      {opt.description}
                    </p>
                  </div>
                </label>
              ))}
            </div>
          </fieldset>

          {presetHasSubmit && (
            <label className="flex items-start gap-2 p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px]">
              <input
                type="checkbox"
                className="mt-0.5"
                disabled={sampleMode}
                checked={autoApplyCas}
                onChange={(e) => setAutoApplyCas(e.target.checked)}
              />
              <div>
                <div className="font-semibold text-[var(--cv-ink)]">
                  Auto-apply verified CAS PDFs (off by default)
                </div>
                <p className="text-[11px] text-[var(--cv-ink-muted)] mt-0.5">
                  Only applies when all 6 checks pass: core CAS PDF parser, password-protected PDF
                  unlocked by a saved secret in Settings, all accounts already known with zero
                  conflicts/duplicates/blocking warnings, every PAN in scope, active unpaused token,
                  and (for email) DKIM verified by the email app from an aligned CAS issuer domain.
                  Anything else waits in Inbox → To review.
                </p>
              </div>
            </label>
          )}

          <fieldset className="text-[12px]" disabled={sampleMode}>
            <legend className="text-[var(--cv-ink-muted)] mb-1">
              Which PANs can this token read?{" "}
              {tokenPanIds.length === 0 ? (
                <span className="text-[var(--cv-ink)]">All PANs</span>
              ) : (
                <span className="text-[var(--cv-ink)]">
                  Only the {tokenPanIds.length} ticked below
                </span>
              )}
            </legend>
            <div className="flex flex-wrap gap-x-4 gap-y-1">
              {pans.map((p) => (
                <label key={p.pan_id} className="inline-flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    className="h-6 w-6 shrink-0"
                    checked={tokenPanIds.includes(p.pan_id)}
                    onChange={(e) =>
                      setTokenPanIds((prev) =>
                        e.target.checked
                          ? [...prev, p.pan_id]
                          : prev.filter((id) => id !== p.pan_id)
                      )
                    }
                  />
                  <span>
                    {maskPanText(p.label)} · {maskPan(p.pan)}
                  </span>
                </label>
              ))}
            </div>
            <p className="mt-1 text-[var(--cv-ink-muted)]">
              Leave all unticked to allow every PAN. A limited token cannot see, or ask for, any
              other PAN in any tool.
            </p>
          </fieldset>
        </form>

        {createdToken && (
          <div className="p-3.5 rounded-[2px] border border-[var(--cv-gain)] bg-[var(--cv-gain-soft)] space-y-2">
            <div className="flex items-center justify-between gap-2 text-[12px] font-semibold text-[var(--cv-gain)]">
              <span className="flex items-center gap-1.5">
                <ShieldCheck className="w-4 h-4" />
                Copy your new MCP Bearer token now (shown once):
              </span>
              <button
                type="button"
                onClick={() => copyText("tok", createdToken.token)}
                className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-[2px] border border-[var(--cv-gain)] bg-[var(--cv-surface-raised)] text-[var(--cv-ink)]"
              >
                {copiedKey === "tok" ? (
                  <Check className="w-3 h-3 text-[var(--cv-gain)]" aria-hidden="true" />
                ) : (
                  <Copy className="w-3 h-3" aria-hidden="true" />
                )}
                <span>{copiedKey === "tok" ? "Copied" : "Copy"}</span>
              </button>
            </div>
            {copyFailedKey === "tok" && (
              <p role="status" className="text-[11px] text-[var(--cv-warning)]">
                Couldn&apos;t copy automatically — select the token and copy it by hand.
              </p>
            )}
            <div className="font-mono-code text-[13px] p-2.5 rounded-[2px] bg-[var(--cv-surface-raised)] border border-[var(--cv-rule)] select-all break-all">
              {createdToken.token}
            </div>
            <div className="text-[12px] text-[var(--cv-ink-muted)]">
              Permissions:{" "}
              <span className="font-mono-code text-[var(--cv-ink)]">
                {formatPermissions(createdToken.permissions)}
              </span>
              .{" "}
              {createdToken.expires_at
                ? `Expires ${formatIstDate(createdToken.expires_at)}.`
                : "Never expires."}{" "}
              {createdToken.allowed_pans
                ? `Limited to ${createdToken.allowed_pans.map((p) => maskPanText(p.label)).join(", ")}.`
                : "Can read all PANs."}
            </div>
          </div>
        )}

        <div className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto" tabIndex={0}>
          <table className="cv-ledger-table">
            <thead>
              <tr>
                <th>Label</th>
                <th>Prefix</th>
                <th>Permissions</th>
                <th>Auto-apply CAS</th>
                <th>App activity</th>
                <th>Expires</th>
                <th>PANs</th>
                <th>Status</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {mcpTokens.length === 0 ? (
                <tr>
                  <td colSpan={9} className="text-center py-4 text-[var(--cv-ink-muted)]">
                    No MCP tokens issued yet. Create one above for remote agents.
                  </td>
                </tr>
              ) : (
                mcpTokens.map((t) => {
                  const isRevoked = Boolean(t.revoked_at);
                  const isExpired = !isRevoked && Boolean(t.expired);
                  const isPaused = !isRevoked && !isExpired && Boolean(t.paused_at);
                  const hasSubmit = (t.permissions ?? []).includes("submit");
                  const run = t.last_run;
                  const runErrors = run?.errors ?? [];
                  return (
                    <tr key={t.id}>
                      <td className="font-semibold">{t.label}</td>
                      <td className="font-mono-code text-[12px]">{t.token_prefix}…</td>
                      <td className="font-mono-code text-[11.5px]">
                        {formatPermissions(t.permissions)}
                      </td>
                      <td className="text-[12px]">
                        {hasSubmit && !isRevoked && !isExpired && onToggleAutoApplyCas ? (
                          <ToggleSwitch
                            checked={Boolean(t.auto_apply_cas)}
                            disabled={sampleMode || busyTokenId === t.id}
                            label={t.auto_apply_cas ? "On" : "Off"}
                            ariaLabel={`Auto-apply CAS for ${t.label}`}
                            onChange={async (nextVal) => {
                              setErrMsg(null);
                              setBusyTokenId(t.id);
                              try {
                                await onToggleAutoApplyCas(t.id, nextVal);
                                setStatusMsg(
                                  `Auto-apply CAS ${nextVal ? "enabled" : "disabled"} for '${t.label}'.`
                                );
                              } catch (err) {
                                setErrMsg(
                                  err instanceof Error
                                    ? err.message
                                    : "Failed to update auto-apply setting"
                                );
                              } finally {
                                setBusyTokenId(null);
                              }
                            }}
                          />
                        ) : (
                          <span className="text-[var(--cv-ink-muted)]">—</span>
                        )}
                      </td>
                      <td className="text-[12px]">
                        {run ? (
                          <div className="space-y-0.5">
                            <div title={formatIst(run.last_run_at)}>
                              {formatLastSeen(run.last_run_at)}
                            </div>
                            {run.coverage && (
                              <div className="text-[11px] text-[var(--cv-ink-muted)]">
                                {run.coverage}
                              </div>
                            )}
                            {runErrors.length > 0 && (
                              <div className="text-[11px] text-[var(--cv-warning)] font-medium">
                                {runErrors.length} error{runErrors.length === 1 ? "" : "s"}:{" "}
                                {runErrors.join("; ")}
                              </div>
                            )}
                          </div>
                        ) : t.last_used_at ? (
                          <span className="font-mono-code text-[12px]">
                            {formatIst(t.last_used_at)}
                          </span>
                        ) : (
                          <span className="text-[var(--cv-ink-muted)]">—</span>
                        )}
                      </td>
                      <td className="font-mono-code text-[12px]">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span>{t.expires_at ? formatIstDate(t.expires_at) : "No expiry"}</span>
                          {t.expiring_soon && !isRevoked && !isExpired && !isPaused && (
                            <span className="px-1.5 py-0.5 text-[10px] rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold">
                              Expiring soon
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="text-[12px]">
                        {t.allowed_pans
                          ? t.allowed_pans.map((p) => maskPanText(p.label)).join(", ")
                          : "All PANs"}
                      </td>
                      <td>
                        {isRevoked ? (
                          <span className="text-[var(--cv-ink-muted)]">Revoked</span>
                        ) : isExpired ? (
                          <span className="text-[var(--cv-loss)] font-semibold">Expired</span>
                        ) : isPaused ? (
                          <span className="text-[var(--cv-warning)] font-semibold">Paused</span>
                        ) : (
                          <span className="text-[var(--cv-gain)] font-semibold">Active</span>
                        )}
                      </td>
                      <td>
                        {!isRevoked && (
                          <div className="flex flex-wrap items-center gap-2">
                            {!isExpired &&
                              (isPaused
                                ? onResumeMcpToken && (
                                    <button
                                      type="button"
                                      disabled={sampleMode || busyTokenId === t.id}
                                      onClick={async () => {
                                        setErrMsg(null);
                                        setBusyTokenId(t.id);
                                        try {
                                          await onResumeMcpToken(t.id);
                                          setStatusMsg(`Resumed MCP token '${t.label}'.`);
                                        } catch (err) {
                                          setErrMsg(
                                            err instanceof Error
                                              ? err.message
                                              : "Failed to resume token"
                                          );
                                        } finally {
                                          setBusyTokenId(null);
                                        }
                                      }}
                                      className="inline-flex items-center gap-1 text-[12px] text-[var(--cv-accent)] hover:underline disabled:opacity-50"
                                    >
                                      <Play className="w-3 h-3" />
                                      <span>Resume</span>
                                    </button>
                                  )
                                : onPauseMcpToken && (
                                    <button
                                      type="button"
                                      disabled={sampleMode || busyTokenId === t.id}
                                      onClick={async () => {
                                        setErrMsg(null);
                                        setBusyTokenId(t.id);
                                        try {
                                          await onPauseMcpToken(t.id);
                                          setStatusMsg(`Paused MCP token '${t.label}'.`);
                                        } catch (err) {
                                          setErrMsg(
                                            err instanceof Error
                                              ? err.message
                                              : "Failed to pause token"
                                          );
                                        } finally {
                                          setBusyTokenId(null);
                                        }
                                      }}
                                      className="inline-flex items-center gap-1 text-[12px] text-[var(--cv-warning)] hover:underline disabled:opacity-50"
                                    >
                                      <Pause className="w-3 h-3" />
                                      <span>Pause</span>
                                    </button>
                                  ))}
                            {confirmRevokeId === t.id ? (
                              <span className="inline-flex items-center gap-1.5 text-[11px]">
                                <button
                                  type="button"
                                  disabled={sampleMode}
                                  onClick={async () => {
                                    setErrMsg(null);
                                    try {
                                      await onRevokeMcpToken(t.id);
                                      setConfirmRevokeId(null);
                                      setStatusMsg(`Revoked MCP token '${t.label}'.`);
                                    } catch (err) {
                                      setErrMsg(
                                        err instanceof Error
                                          ? err.message
                                          : "Failed to revoke token"
                                      );
                                    }
                                  }}
                                  className="px-2 py-0.5 rounded-[2px] bg-[var(--cv-loss)] text-white font-semibold"
                                >
                                  Revoke
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setConfirmRevokeId(null)}
                                  className="px-1.5 py-0.5 rounded-[2px] border border-[var(--cv-rule)]"
                                >
                                  Cancel
                                </button>
                              </span>
                            ) : (
                              <button
                                type="button"
                                disabled={sampleMode}
                                onClick={() => setConfirmRevokeId(t.id)}
                                className="inline-flex items-center gap-1 text-[12px] text-[var(--cv-loss)] hover:underline disabled:opacity-50"
                              >
                                <Trash2 className="w-3 h-3" />
                                <span>Revoke</span>
                              </button>
                            )}
                          </div>
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      <SettingsMcpConfig
        httpConfigSnippet={httpConfigSnippet}
        stdioConfigSnippet={stdioConfigSnippet}
        copiedKey={copiedKey}
        copyFailedKey={copyFailedKey}
        copyText={copyText}
      />
    </div>
  );
};
