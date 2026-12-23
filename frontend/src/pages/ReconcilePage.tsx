import { AlertTriangle, CheckCircle2, Upload } from "lucide-react";
import React, { useMemo, useState } from "react";
import type { components } from "../api/schema";
import { EmptyState } from "../components/common/EmptyState";
import { Money } from "../components/money/Money";
import { sourceKindLabel } from "../lib/sourceLabels";

type ReconcileRowDto = components["schemas"]["ReconcileRowDto"];
type PossibleDoubleCountDto = components["schemas"]["PossibleDoubleCountDto"];

export interface ReconcilePageProps {
  rows: ReconcileRowDto[];
  doubleCounts?: PossibleDoubleCountDto[];
  privacy: boolean;
  onFixOpeningLot: (row: ReconcileRowDto) => void;
}

export const ReconcilePage: React.FC<ReconcilePageProps> = ({
  rows,
  doubleCounts = [],
  privacy,
  onFixOpeningLot,
}) => {
  const [filter, setFilter] = useState<"all" | "mismatch" | "ok" | "compare">("all");
  const mismatchCount = rows.filter((r) => r.status === "mismatch").length;
  const compareCount = rows.filter((r) => r.status === "can't compare").length;
  const matchedCount = rows.filter((r) => r.status === "match").length;
  const nothingChecked = rows.length === 0;

  const filteredRows = useMemo(() => {
    if (filter === "mismatch") return rows.filter((r) => r.status === "mismatch");
    if (filter === "ok") return rows.filter((r) => r.status === "match");
    if (filter === "compare") return rows.filter((r) => r.status === "can't compare");
    return rows;
  }, [rows, filter]);

  const badgeClass = nothingChecked
    ? "border-[var(--cv-rule-strong)] bg-[var(--cv-surface-sunken)] text-[var(--cv-ink-muted)]"
    : mismatchCount > 0
    ? "border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[var(--cv-warning)]"
    : compareCount > 0
    ? "border-[var(--cv-rule-strong)] bg-[var(--cv-surface-sunken)] text-[var(--cv-ink-muted)]"
    : "border-[var(--cv-gain)] bg-[var(--cv-gain-soft)] text-[var(--cv-gain)]";

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-[20px] font-semibold tracking-tight">
            Reconcile statements vs computed ledger
          </h1>
          <p className="text-[13px] text-[var(--cv-ink-muted)]">
            Closing units on CAMS/KFintech/MFCentral and CDSL statements, against the units your transactions
            add up to on that date.
          </p>
        </div>
        <span
          className={`px-3 py-1 rounded-[2px] border text-[12px] font-semibold whitespace-nowrap ${badgeClass}`}
        >
          {nothingChecked
            ? "Nothing checked yet"
            : mismatchCount > 0
            ? `${mismatchCount} mismatch${mismatchCount > 1 ? "es" : ""} found`
            : compareCount > 0
            ? `${compareCount} can't compare`
            : "All statements match"}
        </span>
      </div>

      {nothingChecked ? (
        <EmptyState
          title="Nothing checked yet"
          action={
            <a
              href="#inbox"
              className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[13px] font-semibold"
            >
              <Upload className="w-3.5 h-3.5" />
              <span>Import statements</span>
            </a>
          }
        >
          <p>
            Statement closing balances will be compared here with the units your transactions add
            up to, one row per instrument and statement date, with any difference and the value the
            statement reported.
          </p>
          <p className="mt-2">
            Import a CAMS/KFintech/MFCentral mutual fund statement or a CDSL depository statement in Inbox &amp;
            Sync to start checking. Nothing has been checked yet, so no result is good or bad.
          </p>
        </EmptyState>
      ) : (
        <>
          {/* Summary Strip + Filter */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 w-full sm:w-auto">
              <div className="cv-card px-3.5 py-2.5">
                <div className="text-[10px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                  Checked
                </div>
                <div className="text-[17px] font-semibold">{rows.length}</div>
              </div>
              <div className="cv-card px-3.5 py-2.5">
                <div className="text-[10px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                  Matched ✓
                </div>
                <div
                  className={`text-[17px] font-semibold ${
                    matchedCount > 0 ? "text-[var(--cv-gain)]" : "text-[var(--cv-ink-muted)]"
                  }`}
                >
                  {matchedCount}
                </div>
              </div>
              <div className="cv-card px-3.5 py-2.5">
                <div className="text-[10px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                  Mismatches
                </div>
                <div
                  className={`text-[17px] font-semibold ${
                    mismatchCount > 0 ? "text-[var(--cv-warning)]" : "text-[var(--cv-ink-muted)]"
                  }`}
                >
                  {mismatchCount}
                </div>
              </div>
              <div className="cv-card px-3.5 py-2.5">
                <div className="text-[10px] uppercase tracking-wider font-semibold text-[var(--cv-ink-muted)]">
                  Can&apos;t compare
                </div>
                <div
                  className={`text-[17px] font-semibold ${
                    compareCount > 0 ? "text-[var(--cv-warning)]" : "text-[var(--cv-ink-muted)]"
                  }`}
                >
                  {compareCount}
                </div>
              </div>
            </div>

            <div className="inline-flex flex-wrap items-center border border-[var(--cv-rule)] rounded-[2px] bg-[var(--cv-surface-raised)] p-1 text-[12px] shadow-[var(--cv-shadow-card)]">
              {(
                [
                  ["all", `All (${rows.length})`],
                  ["mismatch", `Mismatches (${mismatchCount})`],
                  ["ok", `Matched (${matchedCount})`],
                  ["compare", `Can't compare (${compareCount})`],
                ] as const
              ).map(([id, lbl]) => (
                <button
                  key={id}
                  type="button"
                  onClick={() => setFilter(id)}
                  className={`px-2.5 py-1 rounded-[2px] ${
                    filter === id
                      ? "bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold"
                      : "text-[var(--cv-ink-muted)] hover:text-[var(--cv-ink)]"
                  }`}
                >
                  {lbl}
                </button>
              ))}
            </div>
          </div>

          {doubleCounts.length > 0 && (
            <div
              role="alert"
              className="cv-card p-3.5 border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)]/50 text-[12.5px] text-[var(--cv-ink)] space-y-2"
            >
              <div className="flex items-start gap-2.5">
                <AlertTriangle className="w-4 h-4 text-[var(--cv-warning)] shrink-0 mt-0.5" />
                <span>
                  <strong>
                    {doubleCounts.length} holding{doubleCounts.length === 1 ? " may" : "s may"} be
                    counted twice.
                  </strong>{" "}
                  The same shares appear as your broker&apos;s trades and again as a depository
                  row. To fix it, undo the depository import (Inbox &amp; Sync → Import history),
                  then import the file again: it will settle the broker trades instead of adding
                  units. Chavanni does not change your ledger by itself.
                </span>
              </div>
              <ul className="pl-6 space-y-1">
                {doubleCounts.map((d) => (
                  <li key={`${d.instrument_id}-${d.depository_event_ids.join("-")}`}>
                    <span className="font-semibold">{d.instrument_name}</span>:{" "}
                    {Number(d.units).toFixed(4)} units · depository import
                    {d.depository_import_ids.length === 1 ? "" : "s"}{" "}
                    {d.depository_import_ids.map((i) => `#${i}`).join(", ") || "—"} ·{" "}
                    {d.depository_accounts.join(", ")} vs {d.broker_accounts.join(", ")}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {mismatchCount > 0 && (
            <div className="cv-card p-3.5 border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)]/50 text-[12.5px] text-[var(--cv-ink)] flex items-start gap-2.5">
              <AlertTriangle className="w-4 h-4 text-[var(--cv-warning)] shrink-0 mt-0.5" />
              <span>
                Mismatches usually indicate a missing opening lot prior to your earliest uploaded
                statement, or an unrecorded stock split/bonus. Click <strong>Inspect / fix →</strong>{" "}
                on any mismatched row to review its lots and transactions.
              </span>
            </div>
          )}

          <div className="cv-card overflow-x-auto" tabIndex={0} aria-label="Reconcile statement balances">
            <table className="cv-ledger-table cv-ledger-table-compact text-[12px]">
              <thead>
                <tr>
                  <th>Status</th>
                  <th>Instrument</th>
                  <th>Account</th>
                  <th>As of</th>
                  <th className="num">Statement units</th>
                  <th className="num">Computed units</th>
                  <th className="num">Difference</th>
                  <th className="num">Statement value</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {filteredRows.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="text-center py-8 text-[var(--cv-ink-muted)]">
                      {rows.length === 0
                        ? "No statements checked yet. Import a CAMS/KFintech/MFCentral mutual fund statement or a CDSL depository statement in Inbox."
                        : "No rows match this filter."}
                    </td>
                  </tr>
                ) : (
                  filteredRows.map((r) => {
                    const diff = Number(r.diff_units);
                    const isMismatch = r.status === "mismatch";
                    const isCompare = r.status === "can't compare";
                    return (
                      <tr
                        key={`${r.account_id}-${r.instrument_id}-${r.as_of}-${r.status}`}
                        className={isMismatch ? "bg-[var(--cv-warning-soft)]/35" : ""}
                      >
                        <td>
                          {isMismatch ? (
                            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] text-[11px] font-semibold whitespace-nowrap">
                              <AlertTriangle className="w-3 h-3" />
                              Mismatch
                            </span>
                          ) : isCompare ? (
                            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule-strong)] bg-[var(--cv-surface-sunken)] text-[var(--cv-ink-muted)] text-[11px] font-semibold whitespace-nowrap">
                              <AlertTriangle className="w-3 h-3" />
                              Can&apos;t compare
                            </span>
                          ) : (
                            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[2px] border border-[var(--cv-gain)]/40 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] text-[11px] font-semibold whitespace-nowrap">
                              <CheckCircle2 className="w-3 h-3" />✓ Matches
                            </span>
                          )}
                        </td>
                        <td className="max-w-[170px]">
                          <div className="font-semibold break-words">{r.instrument_name}</div>
                          <div className="font-mono-code text-[11px] text-[var(--cv-ink-muted)]">
                            {r.isin || sourceKindLabel(r.source_kind)}
                          </div>
                          {r.transcribed_by_agent && (
                            <span className="inline-block mt-1 px-1.5 py-0.5 text-[10px] rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold">
                              Transcribed by an agent
                            </span>
                          )}
                          {r.corporate_action_hint && (
                            <div
                              role="note"
                              className="mt-1.5 p-1.5 rounded-[2px] border border-[var(--cv-accent)]/40 bg-[var(--cv-accent)]/5 text-[11px] text-[var(--cv-ink)] leading-snug"
                            >
                              {r.corporate_action_hint}
                            </div>
                          )}
                        </td>
                        <td className="text-[12px] max-w-[220px] break-words">
                          <div>{r.account_label}</div>
                          {((r.breakdown ?? []).length > 0 || r.note) && (
                            <details className="text-[11px] text-[var(--cv-ink-muted)] mt-0.5">
                              <summary className="cursor-pointer text-[var(--cv-accent)] font-semibold whitespace-nowrap">
                                Details
                              </summary>
                              {(r.breakdown ?? []).length > 0 && (
                                <div className="mt-0.5">
                                  {(r.breakdown ?? [])
                                    .map(
                                      (b) =>
                                        `${b.account_label}${b.as_of ? ` (${b.as_of})` : ""}: ${
                                          b.reported_units != null
                                            ? `${Number(b.reported_units).toFixed(4)} statement, `
                                            : ""
                                        }${Number(b.computed_units).toFixed(4)} ledger`
                                    )
                                    .join(" · ")}
                                </div>
                              )}
                              {r.note && <div className="mt-0.5">{r.note}</div>}
                            </details>
                          )}
                        </td>
                        <td className="font-mono-code text-[12px] whitespace-nowrap">{r.as_of}</td>
                        <td className="num">{Number(r.reported_units).toFixed(4)}</td>
                        <td className="num">{Number(r.computed_units).toFixed(4)}</td>
                        <td
                          className={`num font-semibold whitespace-nowrap ${
                            isMismatch ? "text-[var(--cv-loss)]" : "text-[var(--cv-ink-muted)]"
                          }`}
                        >
                          {isCompare
                            ? "—"
                            : isMismatch
                            ? `${diff > 0 ? "▲ +" : "▼ −"}${Math.abs(diff).toFixed(4)}`
                            : "0.0000"}
                        </td>
                        <td className="num">
                          <Money value={r.reported_value} privacy={privacy} />
                        </td>
                        <td className="whitespace-nowrap pr-2">
                          {isMismatch && (
                            <button
                              type="button"
                              onClick={() => onFixOpeningLot(r)}
                              className="text-[12px] text-[var(--cv-accent)] font-semibold hover:underline whitespace-nowrap"
                            >
                              Inspect / fix →
                            </button>
                          )}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
};
