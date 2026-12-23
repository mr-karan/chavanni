import { RotateCcw } from "lucide-react";
import React, { useState } from "react";
import { formatIst } from "../../lib/istDate";
import { ApiError } from "../../lib/api";
import type { ImportFileDto, UndoResult } from "../../lib/inbox";
import type { InboxImportState } from "../../hooks/useInboxImport";
import { InboxErrorBanner } from "./InboxErrorBanner";
import { sourceKindLabel } from "../../lib/sourceLabels";
import { maskPanText } from "../../lib/pan";

function isPasswordRequired(err: unknown): boolean {
  return (
    err instanceof ApiError &&
    err.status === 400 &&
    /password/i.test(err.message)
  );
}

export const InboxHistoryTab: React.FC<{
  s: InboxImportState;
  imports: ImportFileDto[];
  onReverseImport: (importId: number) => Promise<UndoResult>;
  onShowUpload?: () => void;
}> = ({ s, imports, onReverseImport, onShowUpload }) => {
  const {
    error,
    setError,
    confirmReverseId,
    setConfirmReverseId,
    undoResult,
    setUndoResult,
    startReread,
  } = s;
  const [rereadPromptId, setRereadPromptId] = useState<number | null>(null);
  const [rereadPassword, setRereadPassword] = useState("");
  const [rereadBusy, setRereadBusy] = useState(false);

  const doReread = async (impId: number, password?: string) => {
    setError(null);
    setRereadBusy(true);
    try {
      await startReread(impId, password);
      setRereadPromptId(null);
      setRereadPassword("");
      onShowUpload?.();
    } catch (err) {
      if (isPasswordRequired(err)) {
        setRereadPromptId(impId);
      } else {
        setError(err instanceof Error ? err.message : "Could not read the saved file again");
      }
    } finally {
      setRereadBusy(false);
    }
  };

  return (
    <div className="space-y-3">
      <InboxErrorBanner error={error} />
      {undoResult && (
        <div
          role="status"
          className="p-3 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[13px] space-y-2"
        >
          <p className="font-semibold">
            The import was undone: {undoResult.reversed_events} event
            {undoResult.reversed_events === 1 ? "" : "s"} reversed, {undoResult.restored_events} event
            {undoResult.restored_events === 1 ? "" : "s"} restored.
          </p>
          <p className="text-[var(--cv-ink-muted)]">
            Undo reverses only the import's ledger rows. People, accounts and instruments created
            by the import stay.
          </p>
          {undoResult.decisions.length > 0 ? (
            <>
              <p className="font-semibold">
                {undoResult.decisions.length === 1
                  ? "One thing was decided for you, because nobody was asked about it:"
                  : `${undoResult.decisions.length} things were decided for you, because nobody was asked about them:`}
              </p>
              <ul className="space-y-2">
                {undoResult.decisions.map((d, i) => (
                  <li key={`${d.import_file_id}-${i}`} className="break-words">
                    <span>{maskPanText(d.what_was_done)}</span>{" "}
                    <span className="text-[var(--cv-ink-muted)]">{maskPanText(d.if_wrong)}</span>
                  </li>
                ))}
              </ul>
            </>
          ) : (
            <p className="text-[var(--cv-ink-muted)]">No other decisions were needed.</p>
          )}
          <button
            type="button"
            onClick={() => setUndoResult(null)}
            className="px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule)] text-[12px]"
          >
            Dismiss
          </button>
        </div>
      )}
      {imports.length === 0 ? (
        <div className="cv-card p-5 text-center text-[12.5px] text-[var(--cv-ink-muted)] leading-relaxed">
          No statements imported yet. Import a CAS PDF or broker tradebook above and it will be
          listed here with what it added and an option to reverse it.
        </div>
      ) : (
        <div className="cv-card overflow-x-auto" tabIndex={0}>
          <table className="cv-ledger-table">
            <thead>
              <tr>
                <th>ID</th>
                <th>Filename</th>
                <th>Source</th>
                <th>Imported at</th>
                <th className="num">Events</th>
                <th>Status</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {imports.map((imp) => (
                <tr key={imp.id}>
                  <td className="font-mono-code">#{imp.id}</td>
                  <td className="font-semibold">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span>{maskPanText(imp.filename)}</span>
                      {imp.auto_applied && (
                        <span className="px-1.5 py-0.5 text-[10px] rounded-[2px] border border-[var(--cv-gain)]/40 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] font-semibold">
                          Auto-applied{imp.producer_label ? ` · ${imp.producer_label}` : ""}
                        </span>
                      )}
                      {imp.transcribed_by_agent && (
                        <span className="px-1.5 py-0.5 text-[10px] rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold">
                          Transcribed by an agent
                        </span>
                      )}
                    </div>
                  </td>
                  <td>{sourceKindLabel(imp.source_kind)}</td>
                  <td className="font-mono-code text-[12px]">
                    {formatIst(imp.imported_at)}
                  </td>
                  <td className="num">{imp.event_count}</td>
                  <td>
                    <span
                      className={`px-1.5 py-0.5 text-[11px] rounded-[2px] border font-semibold ${
                        imp.status === "committed"
                          ? "border-[var(--cv-gain)]/40 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)]"
                          : "border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[var(--cv-ink-muted)]"
                      }`}
                    >
                      {imp.status}
                    </span>
                  </td>
                  <td>
                    <div className="space-y-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {imp.status === "committed" &&
                          (confirmReverseId === imp.id ? (
                            <span className="inline-flex items-center gap-1.5 text-[11px]">
                              <button
                                type="button"
                                onClick={async () => {
                                  setError(null);
                                  setUndoResult(null);
                                  try {
                                    setUndoResult(await onReverseImport(imp.id));
                                  } catch (err) {
                                    setError(
                                      err instanceof Error ? err.message : "Failed to reverse import"
                                    );
                                  } finally {
                                    setConfirmReverseId(null);
                                  }
                                }}
                                className="px-2 py-0.5 rounded-[2px] bg-[var(--cv-loss)] text-[var(--cv-loss-ink)] font-semibold"
                              >
                                Reverse import
                              </button>
                              <button
                                type="button"
                                onClick={() => setConfirmReverseId(null)}
                                className="px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule)]"
                              >
                                Cancel
                              </button>
                            </span>
                          ) : (
                            <button
                              type="button"
                              onClick={() => setConfirmReverseId(imp.id)}
                              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule)] text-[12px] hover:border-[var(--cv-loss)] hover:text-[var(--cv-loss)]"
                            >
                              <RotateCcw className="w-3 h-3" />
                              <span>Reverse</span>
                            </button>
                          ))}
                        <button
                          type="button"
                          disabled={rereadBusy}
                          onClick={() => void doReread(imp.id)}
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule)] text-[12px] hover:border-[var(--cv-accent)] hover:text-[var(--cv-accent)] disabled:opacity-50"
                        >
                          Read this file again
                        </button>
                      </div>
                      {rereadPromptId === imp.id && (
                        <div className="p-2 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[11px] space-y-1">
                          <div>This PDF is locked. Enter its password to read it again.</div>
                          <div className="flex items-center gap-1.5">
                            <input
                              type="password"
                              aria-label={`PDF password for ${maskPanText(imp.filename)}`}
                              value={rereadPassword}
                              onChange={(e) => setRereadPassword(e.target.value)}
                              className="w-36 px-1.5 py-0.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]"
                            />
                            <button
                              type="button"
                              disabled={rereadBusy}
                              onClick={() => void doReread(imp.id, rereadPassword)}
                              className="px-2 py-0.5 rounded-[2px] bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                            >
                              Read with password
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setRereadPromptId(null);
                                setRereadPassword("");
                              }}
                              className="px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule)]"
                            >
                              Cancel
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
};
