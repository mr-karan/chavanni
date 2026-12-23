import { Play, Puzzle } from "lucide-react";
import React, { useState } from "react";
import type { components } from "../../api/schema";
import { ToggleSwitch } from "../common/ToggleSwitch";

type SettingsSummaryResponse = components["schemas"]["SettingsSummaryResponse"];
type PreferencesUpdateResponse = components["schemas"]["PreferencesUpdateResponse"];

export interface SettingsExtensionsTabProps {
  summary: SettingsSummaryResponse | null;
  sampleMode: boolean;
  onUpdatePreferences: (
    prefs: Record<string, string>,
    confirmBackupSecondDir?: boolean
  ) => Promise<PreferencesUpdateResponse>;
  onRunJob: (jobName: string) => Promise<void>;
  onOpenMcpTab: () => void;
  setErrMsg: (msg: string | null) => void;
  setStatusMsg: (msg: string | null) => void;
}

export const SettingsExtensionsTab: React.FC<SettingsExtensionsTabProps> = ({
  summary,
  sampleMode,
  onUpdatePreferences,
  onRunJob,
  onOpenMcpTab,
  setErrMsg,
  setStatusMsg,
}) => {
  const [busy, setBusy] = useState(false);
  const proposerEnabled =
    (summary?.preferences?.builtin_ca_proposer_enabled ?? "true") !== "false";
  const coverage = summary?.corporate_action_coverage ?? null;

  return (
    <div className="space-y-4">
      <div className="cv-card p-5 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-1 max-w-2xl">
            <div className="flex items-center gap-2">
              <Puzzle className="w-4 h-4 text-[var(--cv-accent)]" aria-hidden="true" />
              <h2 className="text-[15px] font-semibold">Corporate-action proposer</h2>
            </div>
            <p className="text-[12.5px] text-[var(--cv-ink-muted)] leading-relaxed">
              Reads downloaded NSE corporate-action files and BSE-only bhavcopy data to propose
              splits, bonuses, ISIN changes, and &ldquo;Needs details&rdquo; notices in{" "}
              <strong>Inbox → Review</strong>. Every proposal waits for your approval and never
              edits your ledger on its own.
            </p>
          </div>
          <ToggleSwitch
            checked={proposerEnabled}
            label={proposerEnabled ? "On" : "Off"}
            ariaLabel="Built-in corporate-action proposer"
            onChange={async (next) => {
              setErrMsg(null);
              setStatusMsg(null);
              try {
                await onUpdatePreferences({
                  builtin_ca_proposer_enabled: next ? "true" : "false",
                });
                setStatusMsg(
                  next
                    ? "Built-in corporate-action proposer turned on."
                    : "Built-in corporate-action proposer turned off. Waiting items, applied actions, and core exchange data sync are unaffected."
                );
              } catch (err) {
                setErrMsg(err instanceof Error ? err.message : "Failed to update proposer setting");
              }
            }}
          />
        </div>

        {coverage && (
          <div
            data-testid="ca-coverage-summary"
            className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12.5px] space-y-1"
          >
            <div className="font-semibold text-[var(--cv-ink)]">{coverage.summary_text}</div>
            <div className="text-[11.5px] text-[var(--cv-ink-muted)]">
              Core exchange data sync is{" "}
              <strong>{coverage.sync_enabled ? "enabled" : "off (opt-in)"}</strong> in{" "}
              <strong>Settings → Sync &amp; Backups</strong>.
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-3">
          <button
            type="button"
            disabled={busy || sampleMode || !proposerEnabled}
            title={
              sampleMode
                ? "Not available with sample data"
                : !proposerEnabled
                ? "Turn the built-in proposer on first"
                : undefined
            }
            onClick={async () => {
              setBusy(true);
              setErrMsg(null);
              setStatusMsg(null);
              try {
                await onRunJob("propose-corporate-actions");
                setStatusMsg(
                  "Built-in corporate-action proposer finished. Check Inbox → Review for any new proposals."
                );
              } catch (err) {
                setErrMsg(err instanceof Error ? err.message : "Proposer run failed");
              } finally {
                setBusy(false);
              }
            }}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12.5px] font-semibold hover:border-[var(--cv-accent)] disabled:opacity-50"
          >
            <Play className="w-3.5 h-3.5" aria-hidden="true" />
            <span>{busy ? "Running…" : "Run proposer now"}</span>
          </button>

          <button
            type="button"
            onClick={onOpenMcpTab}
            className="text-[12.5px] text-[var(--cv-accent)] font-semibold hover:underline"
          >
            Replace with an AI agent in Connected apps &amp; AI →
          </button>
        </div>

        <p className="text-[12px] text-[var(--cv-ink-muted)] leading-relaxed border-t border-[var(--cv-rule)] pt-3">
          Turning this off stops all new built-in proposals while keeping existing waiting items,
          applied corporate actions, and the core NSE/BSE data sync running. Any external agent with{" "}
          <code className="font-mono-code">read</code> and{" "}
          <code className="font-mono-code">propose</code> permissions can read{" "}
          <code className="font-mono-code">get_corporate_action_feed</code> and submit proposals via{" "}
          <code className="font-mono-code">propose_corporate_action</code>.
        </p>
      </div>
    </div>
  );
};
