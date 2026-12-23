import {
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  Eye,
  Play,
  Puzzle,
  Shield,
  Sliders,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import React, { useCallback, useEffect, useRef, useState } from "react";
import type { components } from "../../api/schema";
import { apiJson, dataModeHeaders } from "../../lib/api";
import { ToggleSwitch } from "../common/ToggleSwitch";
import { PluginCardView } from "../overview/OverviewPluginCards";
import { BrokerRecipesCard } from "./BrokerRecipesCard";

type SettingsSummaryResponse = components["schemas"]["SettingsSummaryResponse"];
type PreferencesUpdateResponse = components["schemas"]["PreferencesUpdateResponse"];
type PluginDto = components["schemas"]["PluginDto"];
type PluginsListResponse = components["schemas"]["PluginsListResponse"];
type PluginPreviewResponse = components["schemas"]["PluginPreviewResponse"];
type PluginActionResponse = components["schemas"]["PluginActionResponse"];
type PluginGlobalToggleResponse = components["schemas"]["PluginGlobalToggleResponse"];

export interface SettingsExtensionsTabProps {
  summary: SettingsSummaryResponse | null;
  sampleMode: boolean;
  privacy?: boolean;
  onUpdatePreferences: (
    prefs: Record<string, string>,
    confirmBackupSecondDir?: boolean
  ) => Promise<PreferencesUpdateResponse>;
  onRunJob: (jobName: string) => Promise<void>;
  onOpenMcpTab: () => void;
  onRefresh?: () => Promise<void>;
  setErrMsg: (msg: string | null) => void;
  setStatusMsg: (msg: string | null) => void;
}

export const SettingsExtensionsTab: React.FC<SettingsExtensionsTabProps> = ({
  summary,
  sampleMode,
  privacy = false,
  onUpdatePreferences,
  onRunJob,
  onOpenMcpTab,
  onRefresh,
  setErrMsg,
  setStatusMsg,
}) => {
  const [proposerBusy, setProposerBusy] = useState(false);
  const [pluginsEnabled, setPluginsEnabled] = useState(true);
  const [plugins, setPlugins] = useState<PluginDto[]>([]);
  const [loadingPlugins, setLoadingPlugins] = useState(true);
  const [busyPluginId, setBusyPluginId] = useState<string | null>(null);
  const [globalBusy, setGlobalBusy] = useState(false);
  const [uploading, setUploading] = useState(false);

  // Settings form expansion & draft values per plugin.
  const [openSettingsId, setOpenSettingsId] = useState<string | null>(null);
  const [settingsDraft, setSettingsDraft] = useState<
    Record<string, Record<string, string | number | boolean>>
  >({});

  // Logs drawer expansion per plugin.
  const [openLogsId, setOpenLogsId] = useState<string | null>(null);

  // Preview / Enable consent modal state.
  const [modalPlugin, setModalPlugin] = useState<PluginDto | null>(null);
  const [modalMode, setModalMode] = useState<"preview" | "enable">("preview");
  const [previewData, setPreviewData] = useState<PluginPreviewResponse | null>(null);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [previewErr, setPreviewErr] = useState<string | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const proposerEnabled =
    (summary?.preferences?.builtin_ca_proposer_enabled ?? "true") !== "false";
  const coverage = summary?.corporate_action_coverage ?? null;

  const loadPlugins = useCallback(async () => {
    try {
      const res = await apiJson<PluginsListResponse>("/api/extensions/plugins");
      setPluginsEnabled(res.plugins_enabled);
      setPlugins(res.plugins);
      setSettingsDraft((prev) => {
        const next = { ...prev };
        for (const p of res.plugins) {
          next[p.id] = { ...(p.settings_values as Record<string, string | number | boolean>) };
        }
        return next;
      });
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : "Failed to load plugins");
    } finally {
      setLoadingPlugins(false);
    }
  }, [setErrMsg]);

  useEffect(() => {
    void loadPlugins();
  }, [loadPlugins]);

  const runPreview = async (plugin: PluginDto, mode: "preview" | "enable") => {
    setModalPlugin(plugin);
    setModalMode(mode);
    setPreviewData(null);
    setPreviewErr(null);
    setPreviewBusy(true);
    try {
      const res = await apiJson<PluginPreviewResponse>(
        `/api/extensions/plugins/${encodeURIComponent(plugin.id)}/preview`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ settings: settingsDraft[plugin.id] ?? null }),
        }
      );
      setPreviewData(res);
    } catch (err) {
      setPreviewErr(err instanceof Error ? err.message : "Preview failed");
    } finally {
      setPreviewBusy(false);
    }
  };

  const handleGlobalToggle = async (next: boolean) => {
    setGlobalBusy(true);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      const res = await apiJson<PluginGlobalToggleResponse>("/api/extensions/plugins/global", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: next }),
      });
      setPluginsEnabled(res.plugins_enabled);
      setStatusMsg(
        res.plugins_enabled
          ? "Sandboxed WASM plugins turned on."
          : "All WASM plugins turned off. Overview plugin cards are hidden and scheduled runs are paused."
      );
      await onRefresh?.();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : "Failed to update plugin switch");
    } finally {
      setGlobalBusy(false);
    }
  };

  const handleTogglePlugin = async (plugin: PluginDto, next: boolean) => {
    if (next && !plugin.enabled) {
      // Open consent + preview modal before enabling a plugin.
      setModalPlugin(plugin);
      setModalMode("enable");
      setPreviewData(null);
      setPreviewErr(null);
      return;
    }
    setBusyPluginId(plugin.id);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      const res = await apiJson<PluginActionResponse>(
        `/api/extensions/plugins/${encodeURIComponent(plugin.id)}/toggle`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: next }),
        }
      );
      setPlugins((prev) => prev.map((p) => (p.id === plugin.id ? res.plugin : p)));
      setStatusMsg(
        next ? `${plugin.name} enabled.` : `${plugin.name} turned off and its cards removed.`
      );
      await onRefresh?.();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : `Failed to update ${plugin.name}`);
    } finally {
      setBusyPluginId(null);
    }
  };

  const confirmEnablePlugin = async (plugin: PluginDto) => {
    setBusyPluginId(plugin.id);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      const res = await apiJson<PluginActionResponse>(
        `/api/extensions/plugins/${encodeURIComponent(plugin.id)}/toggle`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: true }),
        }
      );
      setPlugins((prev) => prev.map((p) => (p.id === plugin.id ? res.plugin : p)));
      setModalPlugin(null);
      if (res.run == null) {
        setStatusMsg(`${plugin.name} enabled (paused while global plugins switch is off).`);
      } else if (!res.run.ok && !res.run.skipped) {
        setErrMsg(`${plugin.name} enabled, but the initial run failed: ${res.run.error ?? "error"}`);
      } else {
        setStatusMsg(`${plugin.name} enabled and ran successfully.`);
      }
      await onRefresh?.();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : `Failed to enable ${plugin.name}`);
    } finally {
      setBusyPluginId(null);
    }
  };

  const handleRunNow = async (plugin: PluginDto) => {
    setBusyPluginId(plugin.id);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      const res = await apiJson<PluginActionResponse>(
        `/api/extensions/plugins/${encodeURIComponent(plugin.id)}/run`,
        { method: "POST" }
      );
      setPlugins((prev) => prev.map((p) => (p.id === plugin.id ? res.plugin : p)));
      if (res.run && !res.run.ok) {
        setErrMsg(`${plugin.name} run failed: ${res.run.error ?? "error"}`);
      } else {
        setStatusMsg(
          `${plugin.name} finished in ${res.run?.duration_ms ?? 0} ms (${res.run?.cards_count ?? 0} card).`
        );
      }
      await onRefresh?.();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : `Failed to run ${plugin.name}`);
    } finally {
      setBusyPluginId(null);
    }
  };

  const handleSaveSettings = async (plugin: PluginDto) => {
    setBusyPluginId(plugin.id);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      const res = await apiJson<PluginActionResponse>(
        `/api/extensions/plugins/${encodeURIComponent(plugin.id)}/settings`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ settings: settingsDraft[plugin.id] ?? {} }),
        }
      );
      setPlugins((prev) => prev.map((p) => (p.id === plugin.id ? res.plugin : p)));
      setSettingsDraft((prev) => ({
        ...prev,
        [plugin.id]: { ...(res.plugin.settings_values as Record<string, string | number | boolean>) },
      }));
      setStatusMsg(
        plugin.enabled
          ? `Saved ${plugin.name} settings and refreshed Overview card.`
          : `Saved ${plugin.name} settings.`
      );
      await onRefresh?.();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : `Failed to save ${plugin.name} settings`);
    } finally {
      setBusyPluginId(null);
    }
  };

  const handleUploadZip = async (file: File) => {
    setUploading(true);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      const form = new FormData();
      form.append("file", file);
      const res = await fetch("/api/extensions/plugins/upload", {
        method: "POST",
        headers: dataModeHeaders(),
        body: form,
        credentials: "same-origin",
      });
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(typeof payload?.detail === "string" ? payload.detail : `Upload failed (${res.status})`);
      }
      const installed = payload as PluginDto;
      setStatusMsg(
        `Installed "${installed.name}" (Unverified). Preview it on sample data before turning it on.`
      );
      await loadPlugins();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : "Failed to install plugin ZIP");
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const handleRemovePlugin = async (plugin: PluginDto) => {
    setBusyPluginId(plugin.id);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      await apiJson<{ removed: string }>(
        `/api/extensions/plugins/${encodeURIComponent(plugin.id)}`,
        { method: "DELETE" }
      );
      setPlugins((prev) => prev.filter((p) => p.id !== plugin.id));
      setStatusMsg(`Removed "${plugin.name}".`);
      await onRefresh?.();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : `Failed to remove ${plugin.name}`);
    } finally {
      setBusyPluginId(null);
    }
  };

  return (
    <div className="space-y-5">
      {/* 1. Global WASM Plugin Kill Switch */}
      <div className="cv-card p-5 space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-1 max-w-2xl">
            <div className="flex items-center gap-2">
              <Shield className="w-4 h-4 text-[var(--cv-accent)]" aria-hidden="true" />
              <h2 className="text-[15px] font-semibold">Sandboxed WASM plugins</h2>
            </div>
            <p className="text-[12.5px] text-[var(--cv-ink-muted)] leading-relaxed">
              Plugins run offline inside an isolated WebAssembly sandbox with no network,
              filesystem, or secret access. Every plugin starts switched off — preview it on
              sample data before enabling.
            </p>
          </div>
          <div data-testid="plugins-global-toggle">
            <ToggleSwitch
              checked={pluginsEnabled}
              disabled={globalBusy}
              label={pluginsEnabled ? "Plugins on" : "All plugins off"}
              ariaLabel="Enable sandboxed WASM plugins"
              onChange={(next) => void handleGlobalToggle(next)}
            />
          </div>
        </div>

        {!pluginsEnabled && (
          <div
            data-testid="plugins-global-off-banner"
            className="flex items-start gap-2 p-3 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12.5px] text-[var(--cv-ink)]"
          >
            <AlertTriangle
              className="w-4 h-4 text-[var(--cv-warning)] shrink-0 mt-0.5"
              aria-hidden="true"
            />
            <span>
              All plugins are turned off. Plugin cards are hidden from Overview and scheduled runs
              are paused without erasing your plugin settings.
            </span>
          </div>
        )}
      </div>

      {/* 2. Sandboxed Plugins List + Local .zip Upload */}
      <section className="space-y-3" aria-label="Installed WASM plugins">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h3 className="text-[13.5px] font-semibold text-[var(--cv-ink)]">
            Available plugins
          </h3>
          <div className="flex items-center gap-2">
            <input
              ref={fileInputRef}
              type="file"
              accept=".zip"
              data-testid="plugin-zip-upload"
              className="hidden"
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) void handleUploadZip(file);
              }}
            />
            <button
              type="button"
              disabled={uploading}
              onClick={() => fileInputRef.current?.click()}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12.5px] font-semibold hover:border-[var(--cv-accent)] disabled:opacity-50"
            >
              <Upload className="w-3.5 h-3.5" aria-hidden="true" />
              <span>{uploading ? "Installing…" : "Install local plugin (.zip)"}</span>
            </button>
          </div>
        </div>

        {loadingPlugins ? (
          <div className="cv-card p-5 text-[12.5px] text-[var(--cv-ink-muted)]">
            Loading plugins…
          </div>
        ) : (
          <div className="space-y-3">
            {plugins.map((plugin) => {
              const isBusy = busyPluginId === plugin.id;
              const settingsOpen = openSettingsId === plugin.id;
              const logsOpen = openLogsId === plugin.id;
              const draft = settingsDraft[plugin.id] ?? {};

              return (
                <div
                  key={plugin.id}
                  data-testid={`plugin-row-${plugin.id}`}
                  className="cv-card p-5 space-y-3"
                >
                  <div className="flex flex-wrap items-start justify-between gap-4">
                    <div className="space-y-1 max-w-2xl">
                      <div className="flex flex-wrap items-center gap-2">
                        <h4 className="text-[14.5px] font-semibold text-[var(--cv-ink)]">
                          {plugin.name}
                        </h4>
                        <span className="text-[11.5px] font-mono-code text-[var(--cv-ink-muted)]">
                          v{plugin.version}
                        </span>
                        {plugin.source === "bundled" ? (
                          <span className="px-1.5 py-0.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-sunken)] text-[10.5px] font-semibold text-[var(--cv-ink-muted)]">
                            Bundled
                          </span>
                        ) : (
                          <span className="px-1.5 py-0.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[10.5px] font-semibold text-[var(--cv-warning)]">
                            Unverified
                          </span>
                        )}
                        <span
                          className={`px-1.5 py-0.5 rounded-[2px] border text-[10.5px] font-semibold ${
                            plugin.status === "active"
                              ? "border-[var(--cv-gain)]/50 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)]"
                              : plugin.status === "paused"
                              ? "border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)]"
                              : "border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[var(--cv-ink-muted)]"
                          }`}
                        >
                          {plugin.status === "active"
                            ? "Active"
                            : plugin.status === "paused"
                            ? "Paused"
                            : "Off"}
                        </span>
                      </div>
                      <p className="text-[12.5px] text-[var(--cv-ink-muted)] leading-relaxed">
                        {plugin.description}
                      </p>
                      <ul className="pt-1 space-y-0.5 text-[11.5px] text-[var(--cv-ink-muted)] list-disc pl-4">
                        {plugin.permissions_summary.map((line, idx) => (
                          <li key={idx}>{line}</li>
                        ))}
                      </ul>
                    </div>

                    <div data-testid={`plugin-toggle-${plugin.id}`}>
                      <ToggleSwitch
                        checked={plugin.enabled}
                        disabled={isBusy}
                        label={plugin.enabled ? "On" : "Off"}
                        ariaLabel={`Toggle ${plugin.name} plugin`}
                        onChange={(next) => void handleTogglePlugin(plugin, next)}
                      />
                    </div>
                  </div>

                  {plugin.status === "paused" && plugin.pause_reason && (
                    <div className="flex items-start gap-2 p-2.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12px] text-[var(--cv-ink)]">
                      <AlertTriangle
                        className="w-3.5 h-3.5 text-[var(--cv-warning)] shrink-0 mt-0.5"
                        aria-hidden="true"
                      />
                      <span>
                        {plugin.pause_reason === "restored_from_backup"
                          ? "Paused automatically after a backup restore. Review and click Resume & run to re-enable."
                          : plugin.pause_reason}
                      </span>
                    </div>
                  )}

                  <div className="flex flex-wrap items-center gap-2 pt-1">
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => void runPreview(plugin, "preview")}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12px] font-semibold hover:border-[var(--cv-accent)] disabled:opacity-50"
                    >
                      <Eye className="w-3.5 h-3.5" aria-hidden="true" />
                      <span>Preview on sample data</span>
                    </button>

                    {plugin.enabled && (
                      <button
                        type="button"
                        disabled={isBusy || !pluginsEnabled}
                        onClick={() => void handleRunNow(plugin)}
                        className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12px] font-semibold hover:border-[var(--cv-accent)] disabled:opacity-50"
                      >
                        <Play className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>
                          {isBusy
                            ? "Running…"
                            : plugin.status === "paused"
                            ? "Resume & run"
                            : "Run now"}
                        </span>
                      </button>
                    )}

                    {plugin.settings_schema.length > 0 && (
                      <button
                        type="button"
                        onClick={() =>
                          setOpenSettingsId(settingsOpen ? null : plugin.id)
                        }
                        className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px] font-semibold hover:border-[var(--cv-accent)]"
                      >
                        <Sliders className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>Settings</span>
                        {settingsOpen ? (
                          <ChevronUp className="w-3.5 h-3.5" aria-hidden="true" />
                        ) : (
                          <ChevronDown className="w-3.5 h-3.5" aria-hidden="true" />
                        )}
                      </button>
                    )}

                    <button
                      type="button"
                      onClick={() => setOpenLogsId(logsOpen ? null : plugin.id)}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
                    >
                      <span>Last run &amp; logs</span>
                      {logsOpen ? (
                        <ChevronUp className="w-3.5 h-3.5" aria-hidden="true" />
                      ) : (
                        <ChevronDown className="w-3.5 h-3.5" aria-hidden="true" />
                      )}
                    </button>

                    {plugin.source === "unverified" && (
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => void handleRemovePlugin(plugin)}
                        className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-error)]/40 text-[12px] font-semibold text-[var(--cv-error)] hover:bg-[var(--cv-error-soft)] disabled:opacity-50 ml-auto"
                      >
                        <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>Remove</span>
                      </button>
                    )}
                  </div>

                  {settingsOpen && plugin.settings_schema.length > 0 && (
                    <div
                      data-testid={`plugin-settings-${plugin.id}`}
                      className="p-4 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] space-y-3"
                    >
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        {plugin.settings_schema.map((spec) => {
                          const inputId = `plugin-${plugin.id}-${spec.key}`;
                          const val = draft[spec.key] ?? spec.default;
                          return (
                            <div key={spec.key} className="space-y-1">
                              <label
                                htmlFor={inputId}
                                className="block text-[12px] font-semibold text-[var(--cv-ink)]"
                              >
                                {spec.label}
                              </label>
                              {spec.type === "boolean" ? (
                                <input
                                  id={inputId}
                                  type="checkbox"
                                  checked={Boolean(val)}
                                  onChange={(e) =>
                                    setSettingsDraft((prev) => ({
                                      ...prev,
                                      [plugin.id]: {
                                        ...(prev[plugin.id] ?? {}),
                                        [spec.key]: e.target.checked,
                                      },
                                    }))
                                  }
                                />
                              ) : spec.type === "select" ? (
                                <select
                                  id={inputId}
                                  value={String(val)}
                                  onChange={(e) =>
                                    setSettingsDraft((prev) => ({
                                      ...prev,
                                      [plugin.id]: {
                                        ...(prev[plugin.id] ?? {}),
                                        [spec.key]: e.target.value,
                                      },
                                    }))
                                  }
                                  className="w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[12.5px]"
                                >
                                  {(spec.options ?? []).map((opt) => (
                                    <option key={opt} value={opt}>
                                      {opt}
                                    </option>
                                  ))}
                                </select>
                              ) : (
                                <input
                                  id={inputId}
                                  type={spec.type === "string" ? "text" : "number"}
                                  step={spec.type === "decimal" ? "any" : "1"}
                                  min={spec.min != null ? String(spec.min) : undefined}
                                  max={spec.max != null ? String(spec.max) : undefined}
                                  maxLength={spec.max_length ?? undefined}
                                  value={String(val)}
                                  onChange={(e) =>
                                    setSettingsDraft((prev) => ({
                                      ...prev,
                                      [plugin.id]: {
                                        ...(prev[plugin.id] ?? {}),
                                        [spec.key]:
                                          spec.type === "integer"
                                            ? e.target.value === ""
                                              ? ""
                                              : Number(e.target.value)
                                            : e.target.value,
                                      },
                                    }))
                                  }
                                  className="w-full px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-raised)] text-[12.5px]"
                                />
                              )}
                              {spec.help && (
                                <p className="text-[11px] text-[var(--cv-ink-muted)]">
                                  {spec.help}
                                </p>
                              )}
                            </div>
                          );
                        })}
                      </div>
                      <div className="flex justify-end">
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleSaveSettings(plugin)}
                          className="px-3 py-1.5 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[12.5px] font-semibold disabled:opacity-50"
                        >
                          {isBusy ? "Saving…" : "Save settings"}
                        </button>
                      </div>
                    </div>
                  )}

                  {logsOpen && (
                    <div className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px] space-y-2">
                      <div className="flex flex-wrap gap-x-4 gap-y-1 text-[var(--cv-ink-muted)]">
                        <span>
                          Last run:{" "}
                          <strong className="text-[var(--cv-ink)]">
                            {plugin.last_run_at ?? "Never"}
                          </strong>
                        </span>
                        {plugin.last_run_duration_ms != null && (
                          <span>
                            Duration:{" "}
                            <strong className="text-[var(--cv-ink)]">
                              {plugin.last_run_duration_ms} ms
                            </strong>
                          </span>
                        )}
                        {plugin.last_run_fuel != null && (
                          <span>
                            Fuel:{" "}
                            <strong className="text-[var(--cv-ink)]">
                              {plugin.last_run_fuel.toLocaleString()}
                            </strong>
                          </span>
                        )}
                      </div>
                      {plugin.last_error && (
                        <div className="text-[var(--cv-error)] font-mono-code text-[11.5px]">
                          Error: {plugin.last_error}
                        </div>
                      )}
                      {plugin.last_logs && plugin.last_logs.length > 0 ? (
                        <pre className="p-2 rounded-[2px] bg-[var(--cv-surface-sunken)] text-[11px] font-mono-code overflow-x-auto whitespace-pre-wrap">
                          {plugin.last_logs.join("\n")}
                        </pre>
                      ) : (
                        <div className="text-[11.5px] text-[var(--cv-ink-muted)]">
                          No logs recorded yet.
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* 3. Built-in Extensions (Corporate-action proposer) */}
      <div className="cv-card p-5 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-1 max-w-2xl">
            <div className="flex items-center gap-2">
              <Puzzle className="w-4 h-4 text-[var(--cv-accent)]" aria-hidden="true" />
              <h2 className="text-[15px] font-semibold">Corporate-action proposer</h2>
              <span className="px-1.5 py-0.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-sunken)] text-[10.5px] font-semibold text-[var(--cv-ink-muted)]">
                Built-in
              </span>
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
            disabled={proposerBusy || sampleMode || !proposerEnabled}
            title={
              sampleMode
                ? "Not available with sample data"
                : !proposerEnabled
                ? "Turn the built-in proposer on first"
                : undefined
            }
            onClick={async () => {
              setProposerBusy(true);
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
                setProposerBusy(false);
              }
            }}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12.5px] font-semibold hover:border-[var(--cv-accent)] disabled:opacity-50"
          >
            <Play className="w-3.5 h-3.5" aria-hidden="true" />
            <span>{proposerBusy ? "Running…" : "Run proposer now"}</span>
          </button>

          <button
            type="button"
            onClick={onOpenMcpTab}
            className="text-[12.5px] text-[var(--cv-accent)] font-semibold hover:underline"
          >
            Replace with an AI agent in Connected apps &amp; AI →
          </button>
        </div>
      </div>

      {/* 4. Broker Recipes */}
      <BrokerRecipesCard onMessage={(m) => setStatusMsg(m)} />

      {/* Preview / Enable Consent Dialog */}
      {modalPlugin && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="plugin-modal-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        >
          <div className="cv-card w-full max-w-2xl max-h-[85vh] overflow-y-auto p-5 space-y-4">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 id="plugin-modal-title" className="text-[16px] font-semibold">
                  {modalMode === "enable"
                    ? `Enable ${modalPlugin.name}?`
                    : `Sample preview · ${modalPlugin.name}`}
                </h3>
                <p className="text-[12px] text-[var(--cv-ink-muted)]">
                  Runs against deterministic sample data — your real portfolio is untouched.
                </p>
              </div>
              <button
                type="button"
                aria-label="Close preview"
                onClick={() => setModalPlugin(null)}
                className="p-1 text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] space-y-1">
              <div className="text-[12px] font-semibold text-[var(--cv-ink)]">
                Permissions
              </div>
              <ul className="space-y-0.5 text-[12px] text-[var(--cv-ink-muted)] list-disc pl-4">
                {modalPlugin.permissions_summary.map((line, idx) => (
                  <li key={idx}>{line}</li>
                ))}
              </ul>
            </div>

            {previewBusy && (
              <div className="p-4 text-[12.5px] text-[var(--cv-ink-muted)]">
                Running plugin in isolated sandbox…
              </div>
            )}
            {previewErr && (
              <div className="p-3 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[12.5px]">
                {previewErr}
              </div>
            )}
            {previewData && (
              <div className="space-y-3" data-testid="plugin-preview-output">
                <div className="text-[11.5px] text-[var(--cv-ink-muted)]">
                  Sample date {previewData.run_date} · {previewData.duration_ms} ms ·{" "}
                  {previewData.fuel_consumed.toLocaleString()} fuel
                </div>
                {previewData.cards.map((card) => (
                  <PluginCardView
                    key={card.key}
                    card={card}
                    privacy={privacy}
                    pluginName={modalPlugin.name}
                    pluginSource={modalPlugin.source}
                  />
                ))}
                {previewData.alerts.length > 0 && (
                  <div className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12px]">
                    <strong>Sample alerts ({previewData.alerts.length}):</strong>{" "}
                    {previewData.alerts.map((a) => String(a.title ?? "")).join("; ")}
                  </div>
                )}
              </div>
            )}

            <div className="flex flex-wrap items-center justify-end gap-2 pt-2 border-t border-[var(--cv-rule)]">
              <button
                type="button"
                disabled={previewBusy}
                onClick={() => void runPreview(modalPlugin, modalMode)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface)] text-[12.5px] font-semibold hover:border-[var(--cv-accent)] disabled:opacity-50"
              >
                <Eye className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{previewData ? "Re-run sample preview" : "Preview on sample data"}</span>
              </button>

              {modalMode === "enable" && (
                <button
                  type="button"
                  disabled={busyPluginId === modalPlugin.id}
                  onClick={() => void confirmEnablePlugin(modalPlugin)}
                  className="px-3.5 py-1.5 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[12.5px] font-semibold disabled:opacity-50"
                >
                  {busyPluginId === modalPlugin.id ? "Enabling…" : "Enable & run now"}
                </button>
              )}

              <button
                type="button"
                onClick={() => setModalPlugin(null)}
                className="px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule)] text-[12.5px] text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
