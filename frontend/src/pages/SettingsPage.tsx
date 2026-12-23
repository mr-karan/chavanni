import { Database, Lock, Network, Puzzle, Users } from "lucide-react";
import React, { useEffect, useState } from "react";
import type { components } from "../api/schema";
import { SettingsExtensionsTab } from "../components/settings/SettingsExtensionsTab";
import { SettingsFamilyTab } from "../components/settings/SettingsFamilyTab";
import { SettingsMcpTab, type McpPreset } from "../components/settings/SettingsMcpTab";
import { SettingsSecurityTab } from "../components/settings/SettingsSecurityTab";
import { SettingsSystemTab } from "../components/settings/SettingsSystemTab";

type SettingsSummaryResponse = components["schemas"]["SettingsSummaryResponse"];
type McpTokenDto = components["schemas"]["McpTokenDto"];
type McpTokenCreatedResponse = components["schemas"]["McpTokenCreatedResponse"];
type PasskeyDto = components["schemas"]["PasskeyDto"];
type SessionDto = components["schemas"]["SessionDto"];
type RecoveryKeyStatusDto = components["schemas"]["RecoveryKeyStatusDto"];
type RecoveryKeyCreatedResponse = components["schemas"]["RecoveryKeyCreatedResponse"];
type PanDto = components["schemas"]["PanDto"];
type AccountDto = components["schemas"]["AccountDto"];
type PreferencesUpdateResponse = components["schemas"]["PreferencesUpdateResponse"];
type RestoreResponse = components["schemas"]["RestoreResponse"];

export interface SettingsPageProps {
  summary: SettingsSummaryResponse | null;
  mcpTokens: McpTokenDto[];
  passkeys: PasskeyDto[];
  sessions: SessionDto[];
  recoveryKeyStatus: RecoveryKeyStatusDto | null;
  secretNames: string[];
  pans: PanDto[];
  accounts: AccountDto[];
  /** Privacy mode: PANs stay masked and cannot be revealed. */
  privacy: boolean;
  dataMode?: "real" | "sample";
  launchMode?: "start" | "web";
  currentRpId?: string | null;
  /** Open a specific tab when arriving from a Quality fix link. */
  initialSubTab?: "family" | "system" | "extensions" | "security" | "mcp";
  onChangeSubTab?: (tab: "family" | "system" | "extensions" | "security" | "mcp") => void;
  /** Scroll to and focus one account's link choice when arriving from Quality. */
  initialAccountId?: number | null;
  /** Focus the fund folio selector for this mutual fund when arriving from Quality. */
  initialInstrumentId?: number | null;
  onUpdatePreferences: (
    prefs: Record<string, string>,
    confirmBackupSecondDir?: boolean
  ) => Promise<PreferencesUpdateResponse>;
  /** `expiresInDays` null = never expires; `panIds` null = every PAN. */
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
  onUpsertPan: (pan: string, label: string, isPrimary: boolean) => Promise<void>;
  onReassignAccountPan: (accountId: number, ownerPan: string) => Promise<void>;
  onSetAccountLink: (
    accountId: number,
    dematAccountId: number | "outside" | null,
    targetKind?: "demat" | "folio" | "separate",
    instrumentId?: number | null
  ) => Promise<void>;
  /** Resolves to how many other sessions were signed out with the passkey. */
  onDeletePasskey: (id: number) => Promise<number>;
  onSignOutSession: (id: number) => Promise<void>;
  /** Resolves to how many sessions were signed out. */
  onSignOutOtherSessions: () => Promise<number>;
  onCreateRecoveryKey: () => Promise<RecoveryKeyCreatedResponse>;
  onSaveSecret: (name: string, value: string) => Promise<void>;
  onDeleteSecret: (name: string) => Promise<void>;
  onUpdateSchedule: (jobName: string, enabled: boolean, cron: string) => Promise<void>;
  onRunJob: (jobName: string) => Promise<void>;
  onRestoreIgnoredInstrument: (instrumentId: number) => Promise<void>;
  onRunBackup: () => Promise<void>;
  onResetNotes: () => Promise<void>;
  onRestored?: (res: RestoreResponse) => Promise<void> | void;
  onRefresh: () => Promise<void>;
}

function bufferToBase64url(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let str = "";
  for (let i = 0; i < bytes.byteLength; i++) {
    str += String.fromCharCode(bytes[i]);
  }
  return btoa(str).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

function base64urlToBuffer(b64u: string): ArrayBuffer {
  const pad = b64u.length % 4 === 0 ? "" : "=".repeat(4 - (b64u.length % 4));
  const b64 = b64u.replace(/-/g, "+").replace(/_/g, "/") + pad;
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    bytes[i] = bin.charCodeAt(i);
  }
  return bytes.buffer;
}

export const SettingsPage: React.FC<SettingsPageProps> = ({
  privacy,
  dataMode = "real",
  launchMode = "web",
  currentRpId = null,
  initialSubTab,
  onChangeSubTab,
  initialAccountId,
  initialInstrumentId,
  summary,
  mcpTokens,
  passkeys,
  sessions,
  recoveryKeyStatus,
  secretNames,
  pans,
  accounts,
  onUpdatePreferences,
  onCreateMcpToken,
  onToggleAutoApplyCas,
  onPauseMcpToken,
  onResumeMcpToken,
  onRevokeMcpToken,
  onUpsertPan,
  onReassignAccountPan,
  onSetAccountLink,
  onDeletePasskey,
  onSignOutSession,
  onSignOutOtherSessions,
  onCreateRecoveryKey,
  onSaveSecret,
  onDeleteSecret,
  onUpdateSchedule,
  onRunJob,
  onRestoreIgnoredInstrument,
  onRunBackup,
  onResetNotes,
  onRestored,
  onRefresh,
}) => {
  const [subTab, setSubTab] = useState<"family" | "system" | "extensions" | "security" | "mcp">(
    initialSubTab ?? "family"
  );
  const [tokenLabel, setTokenLabel] = useState("Remote Claude / Cursor");
  const [createdToken, setCreatedToken] = useState<McpTokenCreatedResponse | null>(null);
  // "" = never expires; otherwise a number of days. New tokens expire after 1 year (365 days) unless changed.
  const [tokenExpiry, setTokenExpiry] = useState("365");
  // Empty = every PAN; otherwise the opaque ids of the PANs the token may read.
  const [tokenPanIds, setTokenPanIds] = useState<string[]>([]);
  const [newRecoveryKey, setNewRecoveryKey] = useState<RecoveryKeyCreatedResponse | null>(null);
  const [issuedPasskeyRecoveryKey, setIssuedPasskeyRecoveryKey] = useState<string | null>(null);
  const [confirmRecoveryKey, setConfirmRecoveryKey] = useState(false);
  const [confirmSignOutOthers, setConfirmSignOutOthers] = useState(false);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [copyFailedKey, setCopyFailedKey] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  // Confirmations
  const [confirmRevokeId, setConfirmRevokeId] = useState<number | null>(null);
  const [confirmPasskeyId, setConfirmPasskeyId] = useState<number | null>(null);
  const [confirmSecretName, setConfirmSecretName] = useState<string | null>(null);

  // Family PAN form
  const [panForm, setPanForm] = useState({ pan: "", label: "", isPrimary: false });
  const [acctPanDraft, setAcctPanDraft] = useState<Record<number, string>>({});

  // Security / Secret form
  const [passkeyLabel, setPasskeyLabel] = useState("Workstation Passkey");
  const [secretName, setSecretName] = useState("cas_password_primary");
  const [secretVal, setSecretVal] = useState("");

  // System preferences & scheduler draft
  const [prefDraft, setPrefDraft] = useState<Record<string, string>>({});
  const [cronDraft, setCronDraft] = useState<Record<string, string>>({});
  const [schedBusyJob, setSchedBusyJob] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (initialSubTab) setSubTab(initialSubTab);
  }, [initialSubTab]);

  useEffect(() => {
    if (summary?.preferences) {
      setPrefDraft(summary.preferences);
    }
    if (summary?.scheduled_jobs) {
      const nextCron: Record<string, string> = {};
      for (const j of summary.scheduled_jobs) {
        nextCron[j.job_name] = j.cron;
      }
      setCronDraft(nextCron);
    }
  }, [summary]);

  const copyText = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      setCopyFailedKey(null);
      setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1500);
    } catch {
      // Clipboard may be unavailable on plain HTTP; show a hint to copy by hand.
      setCopiedKey(null);
      setCopyFailedKey(key);
    }
  };

  const handleRegisterExtraPasskey = async () => {
    setBusy(true);
    setErrMsg(null);
    setStatusMsg(null);
    try {
      const optRes = await fetch("/api/auth/register/options", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: passkeyLabel || "Passkey" }),
      });
      if (!optRes.ok)
        throw new Error((await optRes.json()).detail || "Failed to start passkey registration");
      const { challenge_id, options } = await optRes.json();
      const publicKey: PublicKeyCredentialCreationOptions = {
        ...options,
        challenge: base64urlToBuffer(options.challenge),
        user: { ...options.user, id: base64urlToBuffer(options.user.id) },
        excludeCredentials: (options.excludeCredentials || []).map(
          (c: { id: string; type: PublicKeyCredentialType }) => ({
            ...c,
            id: base64urlToBuffer(c.id),
          })
        ),
      };
      const cred = (await navigator.credentials.create({ publicKey })) as PublicKeyCredential | null;
      if (!cred) throw new Error("Passkey creation cancelled.");
      const resp = cred.response as AuthenticatorAttestationResponse;
      const verRes = await fetch("/api/auth/register/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          challenge_id,
          label: passkeyLabel || "Passkey",
          credential: {
            id: cred.id,
            rawId: bufferToBase64url(cred.rawId),
            type: cred.type,
            response: {
              attestationObject: bufferToBase64url(resp.attestationObject),
              clientDataJSON: bufferToBase64url(resp.clientDataJSON),
            },
          },
        }),
      });
      if (!verRes.ok) {
        let detail = "Passkey registration failed";
        try {
          const body = await verRes.json();
          if (body && typeof body.detail === "string" && body.detail) detail = body.detail;
        } catch {
          // Non-JSON error response (e.g. proxy error page)
        }
        throw new Error(detail);
      }
      let recoveryKey: string | null = null;
      try {
        const data = (await verRes.json()) as { recovery_key?: unknown };
        if (typeof data?.recovery_key === "string" && data.recovery_key) {
          recoveryKey = data.recovery_key;
        }
      } catch {
        // An empty or non-JSON success body means no recovery key was issued.
      }
      if (recoveryKey) {
        setNewRecoveryKey(null);
        setIssuedPasskeyRecoveryKey(recoveryKey);
        setStatusMsg(null);
      } else {
        setIssuedPasskeyRecoveryKey(null);
        setStatusMsg("New passkey registered.");
      }
      await onRefresh();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : "Passkey error");
    } finally {
      setBusy(false);
    }
  };

  const httpConfigSnippet = JSON.stringify(
    {
      mcpServers: {
        chavanni: {
          type: "http",
          url: summary?.mcp_http_url || "https://chavanni.home.example.com/mcp",
          headers: {
            Authorization: `Bearer ${createdToken?.token || "<PASTE_CHV_TOKEN>"}`,
          },
        },
      },
    },
    null,
    2
  );

  const stdioConfigSnippet = JSON.stringify(
    {
      mcpServers: {
        chavanni: {
          command: "uv",
          args: [
            "run",
            "--directory",
            summary?.mcp_stdio_command.split("--directory ")[1]?.split(" chavanni")[0] ||
              "/path/to/chavanni",
            "chavanni",
            "mcp",
          ],
        },
      },
    },
    null,
    2
  );


  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-[20px] font-semibold tracking-tight">Settings</h1>
          <p className="text-[13px] text-[var(--cv-ink-muted)]">
            Manage family PANs, automated sync schedules, passkeys, encrypted CAS passwords, and
            AI MCP access.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-1 border border-[var(--cv-rule)] rounded-[2px] bg-[var(--cv-surface-raised)] p-1 shadow-[var(--cv-shadow-card)]">
          {(
            [
              ["family", "Family & PANs", Users],
              ["system", "Sync & Backups", Database],
              ["extensions", "Extensions", Puzzle],
              ["security", "Security & Secrets", Lock],
              ["mcp", "Connected apps & AI", Network],
            ] as const
          ).map(([id, lbl, Icon]) => (
            <button
              key={id}
              type="button"
              onClick={() => {
                setSubTab(id);
                onChangeSubTab?.(id);
                setErrMsg(null);
                setStatusMsg(null);
                setConfirmRevokeId(null);
                setConfirmPasskeyId(null);
                setConfirmSecretName(null);
                setCopiedKey(null);
                setCopyFailedKey(null);
              }}
              className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-[2px] text-[13px] transition-colors ${
                subTab === id
                  ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                  : "text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
              }`}
            >
              <Icon className="w-3.5 h-3.5" />
              <span>{lbl}</span>
            </button>
          ))}
        </div>
      </div>

      {dataMode === "sample" && (
        <div className="rounded-[2px] border border-[var(--cv-gold)]/50 bg-[var(--cv-gold-soft)] px-3 py-2 text-[12px] text-[var(--cv-ink-muted)] leading-relaxed">
          You are viewing sample data settings. Family members, preferences, secrets and backups on
          this page belong only to the disposable sample database. Sign-in, passkeys, sessions,
          recovery keys and MCP always use your real installation and are unchanged.
        </div>
      )}

      {statusMsg && (
        <div className="p-2.5 rounded-[2px] border border-[var(--cv-gain)] bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] text-[13px] font-semibold">
          {statusMsg}
        </div>
      )}
      {errMsg && (
        <div className="p-2.5 rounded-[2px] border border-[var(--cv-error)] bg-[var(--cv-error-soft)] text-[var(--cv-error)] text-[13px]">
          {errMsg}
        </div>
      )}

      {subTab === "family" && (
        <SettingsFamilyTab
          pans={pans}
          accounts={accounts}
          focusAccountId={initialAccountId}
          focusInstrumentId={initialInstrumentId}
          privacy={privacy}
          panForm={panForm}
          setPanForm={setPanForm}
          acctPanDraft={acctPanDraft}
          setAcctPanDraft={setAcctPanDraft}
          onUpsertPan={onUpsertPan}
          onReassignAccountPan={onReassignAccountPan}
          onSetAccountLink={onSetAccountLink}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}

      {subTab === "system" && (
        <SettingsSystemTab
          summary={summary}
          sampleMode={dataMode === "sample"}
          launchMode={launchMode}
          prefDraft={prefDraft}
          setPrefDraft={setPrefDraft}
          cronDraft={cronDraft}
          setCronDraft={setCronDraft}
          schedBusyJob={schedBusyJob}
          setSchedBusyJob={setSchedBusyJob}
          onUpdatePreferences={onUpdatePreferences}
          onUpdateSchedule={onUpdateSchedule}
          onRunJob={onRunJob}
          onRestoreIgnoredInstrument={onRestoreIgnoredInstrument}
          onRunBackup={onRunBackup}
          onResetNotes={onResetNotes}
          onRestored={onRestored}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}

      {subTab === "extensions" && (
        <SettingsExtensionsTab
          summary={summary}
          sampleMode={dataMode === "sample"}
          privacy={privacy}
          onUpdatePreferences={onUpdatePreferences}
          onRunJob={onRunJob}
          onOpenMcpTab={() => {
            setSubTab("mcp");
            onChangeSubTab?.("mcp");
          }}
          onRefresh={onRefresh}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}

      {subTab === "security" && (
        <SettingsSecurityTab
          launchMode={launchMode}
          currentRpId={currentRpId}
          issuedPasskeyRecoveryKey={issuedPasskeyRecoveryKey}
          setIssuedPasskeyRecoveryKey={setIssuedPasskeyRecoveryKey}
          passkeyLabel={passkeyLabel}
          setPasskeyLabel={setPasskeyLabel}
          busy={busy}
          handleRegisterExtraPasskey={handleRegisterExtraPasskey}
          passkeys={passkeys}
          confirmPasskeyId={confirmPasskeyId}
          setConfirmPasskeyId={setConfirmPasskeyId}
          onDeletePasskey={onDeletePasskey}
          secretNames={secretNames}
          secretName={secretName}
          setSecretName={setSecretName}
          secretVal={secretVal}
          setSecretVal={setSecretVal}
          onSaveSecret={onSaveSecret}
          onDeleteSecret={onDeleteSecret}
          confirmSecretName={confirmSecretName}
          setConfirmSecretName={setConfirmSecretName}
          sessions={sessions}
          confirmSignOutOthers={confirmSignOutOthers}
          setConfirmSignOutOthers={setConfirmSignOutOthers}
          onSignOutOtherSessions={onSignOutOtherSessions}
          onSignOutSession={onSignOutSession}
          recoveryKeyStatus={recoveryKeyStatus}
          newRecoveryKey={newRecoveryKey}
          setNewRecoveryKey={setNewRecoveryKey}
          confirmRecoveryKey={confirmRecoveryKey}
          setConfirmRecoveryKey={setConfirmRecoveryKey}
          onCreateRecoveryKey={onCreateRecoveryKey}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}

      {subTab === "mcp" && (
        <SettingsMcpTab
          summary={summary}
          mcpTokens={mcpTokens}
          pans={pans}
          sampleMode={dataMode === "sample"}
          tokenLabel={tokenLabel}
          setTokenLabel={setTokenLabel}
          createdToken={createdToken}
          setCreatedToken={setCreatedToken}
          tokenExpiry={tokenExpiry}
          setTokenExpiry={setTokenExpiry}
          tokenPanIds={tokenPanIds}
          setTokenPanIds={setTokenPanIds}
          confirmRevokeId={confirmRevokeId}
          setConfirmRevokeId={setConfirmRevokeId}
          copiedKey={copiedKey}
          copyFailedKey={copyFailedKey}
          copyText={copyText}
          httpConfigSnippet={httpConfigSnippet}
          stdioConfigSnippet={stdioConfigSnippet}
          onCreateMcpToken={onCreateMcpToken}
          onToggleAutoApplyCas={onToggleAutoApplyCas}
          onPauseMcpToken={onPauseMcpToken}
          onResumeMcpToken={onResumeMcpToken}
          onRevokeMcpToken={onRevokeMcpToken}
          onUpdatePreferences={onUpdatePreferences}
          setErrMsg={setErrMsg}
          setStatusMsg={setStatusMsg}
        />
      )}
    </div>
  );
};
