import {
  AlertTriangle,
  Bot,
  Check,
  ExternalLink,
  RefreshCw,
  RotateCcw,
  Undo2,
  X,
} from "lucide-react";
import React, { useCallback, useEffect, useRef, useState } from "react";
import type { components } from "../../api/schema";
import { ApiError, apiJson } from "../../lib/api";
import { formatIst } from "../../lib/istDate";
import { maskPan, maskPanText } from "../../lib/pan";
import { sourceKindLabel } from "../../lib/sourceLabels";
import { Money } from "../money/Money";
import { PanText } from "../common/PanText";

type PanDto = components["schemas"]["PanDto"];
type ReviewItemSummaryDto = components["schemas"]["ReviewItemSummaryDto"];
type ReviewItemListResponse = components["schemas"]["ReviewItemListResponse"];
type ReviewItemDetailDto = components["schemas"]["ReviewItemDetailDto"];
type ReviewPreviewResponse = components["schemas"]["ReviewPreviewResponse"];
type ReviewChangeSetOpEffectDto = components["schemas"]["ReviewChangeSetOpEffectDto"];

function opStatusBadge(status: string, excluded = false): { label: string; cls: string } {
  if (status === "stale" && excluded) {
    return {
      label: "Skipped (changed)",
      cls: "border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[var(--cv-ink-muted)]",
    };
  }
  if (status === "ready") {
    return {
      label: "Ready",
      cls: "border-[var(--cv-gain)]/40 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)]",
    };
  }
  if (status === "stale") {
    return {
      label: "Changed since proposed",
      cls: "border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)]",
    };
  }
  if (status === "blocked") {
    return {
      label: "Blocked",
      cls: "border-[var(--cv-loss)]/50 bg-[var(--cv-loss-soft)] text-[var(--cv-loss)]",
    };
  }
  return {
    label: "Skipped",
    cls: "border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[var(--cv-ink-muted)]",
  };
}

function stateBadgeClass(state: string): string {
  if (state === "pending") {
    return "border-[var(--cv-accent)]/40 bg-[var(--cv-accent)]/10 text-[var(--cv-accent)]";
  }
  if (state === "applied") {
    return "border-[var(--cv-gain)]/40 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)]";
  }
  if (state === "rejected" || state === "failed") {
    return "border-[var(--cv-loss)]/40 bg-[var(--cv-loss-soft)] text-[var(--cv-loss)]";
  }
  return "border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[var(--cv-ink-muted)]";
}

function isPreviewStaleError(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 409) return false;
  const body = err.body as { code?: unknown } | undefined;
  return body?.code === "preview_stale" || /preview.*out of date/i.test(err.message);
}

export const InboxReviewTab: React.FC<{
  pans: PanDto[];
  privacy: boolean;
  reviewQueueVersion?: string;
  onMutated?: () => Promise<void> | void;
  onQueueStatus?: (pendingCount: number, version: string) => void;
}> = ({ pans, privacy, reviewQueueVersion = "", onMutated, onQueueStatus }) => {
  const [items, setItems] = useState<ReviewItemSummaryDto[]>([]);
  const [loadingList, setLoadingList] = useState(true);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [detail, setDetail] = useState<ReviewItemDetailDto | null>(null);
  const [preview, setPreview] = useState<ReviewPreviewResponse | null>(null);
  const [ownerChoices, setOwnerChoices] = useState<Record<string, unknown>>({});
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [staleMessage, setStaleMessage] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [pdfPassword, setPdfPassword] = useState("");
  const [passwordRequired, setPasswordRequired] = useState(false);
  const detailReqSeqRef = useRef(0);

  const loadList = useCallback(async () => {
    setLoadingList(true);
    try {
      const res = await apiJson<ReviewItemListResponse>("/api/review-items?state=all");
      setItems(res.items);
      onQueueStatus?.(res.pending_count, res.review_queue_version);
      setSelectedId((prev) => {
        if (prev !== null && res.items.some((it) => it.id === prev)) return prev;
        const firstPending = res.items.find((it) => it.state === "pending");
        return firstPending ? firstPending.id : res.items[0]?.id ?? null;
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load review queue.");
    } finally {
      setLoadingList(false);
    }
  }, [onQueueStatus]);

  useEffect(() => {
    void loadList();
  }, [loadList, reviewQueueVersion]);

  const loadDetailAndPreview = useCallback(
    async (itemId: number, choicesOverride?: Record<string, unknown>) => {
      const reqId = ++detailReqSeqRef.current;
      setLoadingDetail(true);
      setError(null);
      setStaleMessage(null);
      setPasswordRequired(false);
      setPdfPassword("");
      try {
        const d = await apiJson<ReviewItemDetailDto>(`/api/review-items/${itemId}`);
        if (detailReqSeqRef.current !== reqId) return;
        setDetail(d);
        const choices = choicesOverride ?? (d.owner_choices as Record<string, unknown>) ?? {};
        setOwnerChoices(choices);
        if (d.state === "pending") {
          const p = await apiJson<ReviewPreviewResponse>(`/api/review-items/${itemId}/preview`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ owner_choices: choices }),
          });
          if (detailReqSeqRef.current !== reqId) return;
          setPreview(p);
          setOwnerChoices((p.owner_choices as Record<string, unknown>) ?? choices);
        } else {
          setPreview(null);
        }
      } catch (err) {
        if (detailReqSeqRef.current !== reqId) return;
        const msg = err instanceof Error ? err.message : "Failed to load item preview.";
        if (msg.toLowerCase().includes("password")) {
          setPasswordRequired(true);
          setPreview(null);
        }
        setError(msg);
      } finally {
        if (detailReqSeqRef.current === reqId) {
          setLoadingDetail(false);
        }
      }
    },
    []
  );

  useEffect(() => {
    if (selectedId !== null) {
      void loadDetailAndPreview(selectedId);
    } else {
      setDetail(null);
      setPreview(null);
    }
  }, [selectedId, loadDetailAndPreview]);

  const refreshPreview = async (
    nextChoices?: Record<string, unknown>,
    passwordOverride?: string
  ) => {
    if (!detail) return;
    const reqId = ++detailReqSeqRef.current;
    const choices = nextChoices ?? ownerChoices;
    const effPassword = passwordOverride !== undefined ? passwordOverride : pdfPassword;
    setBusyAction("preview");
    setError(null);
    setStaleMessage(null);
    try {
      const p = await apiJson<ReviewPreviewResponse>(`/api/review-items/${detail.id}/preview`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          owner_choices: choices,
          ...(effPassword ? { password: effPassword } : {}),
        }),
      });
      if (detailReqSeqRef.current !== reqId) return;
      setPasswordRequired(false);
      setPreview(p);
      setOwnerChoices((p.owner_choices as Record<string, unknown>) ?? choices);
    } catch (err) {
      if (detailReqSeqRef.current !== reqId) return;
      const msg = err instanceof Error ? err.message : "Failed to refresh preview.";
      if (msg.toLowerCase().includes("password")) {
        setPasswordRequired(true);
      }
      setError(msg);
    } finally {
      if (detailReqSeqRef.current === reqId) {
        setBusyAction(null);
        setLoadingDetail(false);
      }
    }
  };

  const handleApprove = async () => {
    if (!detail || !preview) return;
    setBusyAction("approve");
    setError(null);
    setStaleMessage(null);
    setStatusMessage(null);
    try {
      const updated = await apiJson<ReviewItemDetailDto>(`/api/review-items/${detail.id}/approve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          preview_revision: preview.preview_revision,
          owner_choices: ownerChoices,
          ...(pdfPassword ? { password: pdfPassword } : {}),
        }),
      });
      setDetail(updated);
      setPreview(null);
      setPdfPassword("");
      setPasswordRequired(false);
      setStatusMessage(`Approved "${updated.title}".`);
      await loadList();
      await onMutated?.();
    } catch (err) {
      if (isPreviewStaleError(err)) {
        setStaleMessage(
          err instanceof Error
            ? err.message
            : "This preview is out of date. Refresh preview to review the latest impact."
        );
      } else {
        setError(err instanceof Error ? err.message : "Failed to approve item.");
      }
    } finally {
      setBusyAction(null);
    }
  };

  const handleReject = async () => {
    if (!detail) return;
    setBusyAction("reject");
    setError(null);
    setStatusMessage(null);
    try {
      const updated = await apiJson<ReviewItemDetailDto>(`/api/review-items/${detail.id}/reject`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      setDetail(updated);
      setPreview(null);
      setStatusMessage(`Rejected "${updated.title}".`);
      await loadList();
      await onMutated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to reject item.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleReopen = async () => {
    if (!detail) return;
    setBusyAction("reopen");
    setError(null);
    setStatusMessage(null);
    try {
      const updated = await apiJson<ReviewItemDetailDto>(`/api/review-items/${detail.id}/reopen`, {
        method: "POST",
      });
      setDetail(updated);
      setStatusMessage(`Reopened "${updated.title}".`);
      await loadList();
      await loadDetailAndPreview(updated.id);
      await onMutated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to reopen item.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleUndo = async () => {
    if (!detail) return;
    setBusyAction("undo");
    setError(null);
    setStatusMessage(null);
    try {
      const updated = await apiJson<ReviewItemDetailDto>(`/api/review-items/${detail.id}/undo`, {
        method: "POST",
      });
      setDetail(updated);
      setStatusMessage(`Undid "${updated.title}".`);
      await loadList();
      await onMutated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to undo item.");
    } finally {
      setBusyAction(null);
    }
  };

  const pendingItems = items.filter((it) => it.state === "pending");
  const resolvedItems = items.filter((it) => it.state !== "pending");

  const stmtPrev = preview?.statement_preview ?? null;
  const csPrev = preview?.change_set_preview ?? null;
  const csOps: ReviewChangeSetOpEffectDto[] = csPrev?.operations ?? [];
  const isTxnChangeSet =
    detail?.change_set_kind === "transaction" ||
    csOps.some((o) => o.op === "transaction_edit" || o.op === "transaction_delete");
  const editOps = csOps.filter((o) => o.op === "transaction_edit");
  const deleteOps = csOps.filter((o) => o.op === "transaction_delete");

  const excludedIndices: number[] = Array.isArray(ownerChoices.excluded_indices)
    ? (ownerChoices.excluded_indices as number[])
    : [];
  const excludedSet = new Set(excludedIndices);
  const selectedStaleCount = csOps.filter(
    (o) => o.status === "stale" && !excludedSet.has(o.index)
  ).length;

  const toggleOpIndex = (op: ReviewChangeSetOpEffectDto) => {
    if (!detail || detail.state !== "pending") return;
    const nextSet = new Set(excludedSet);
    const shouldExclude = !nextSet.has(op.index);
    const indicesToToggle = [op.index];
    if (op.linked_group_id) {
      for (const peer of csOps) {
        if (peer.linked_group_id === op.linked_group_id && peer.index !== op.index) {
          indicesToToggle.push(peer.index);
        }
      }
    }
    for (const idx of indicesToToggle) {
      if (shouldExclude) {
        nextSet.add(idx);
      } else {
        nextSet.delete(idx);
      }
    }
    const nextChoices: Record<string, unknown> = {
      ...ownerChoices,
      excluded_indices: Array.from(nextSet).sort((a, b) => a - b),
      confirm_shortfall: false,
      confirmed_shortfalls_signature: "",
    };
    setOwnerChoices(nextChoices);
    void refreshPreview(nextChoices);
  };

  const untickAllStaleRows = () => {
    if (!detail || detail.state !== "pending") return;
    const nextSet = new Set(excludedSet);
    for (const op of csOps) {
      if (op.status === "stale") {
        nextSet.add(op.index);
        if (op.linked_group_id) {
          for (const peer of csOps) {
            if (peer.linked_group_id === op.linked_group_id) {
              nextSet.add(peer.index);
            }
          }
        }
      }
    }
    const nextChoices: Record<string, unknown> = {
      ...ownerChoices,
      excluded_indices: Array.from(nextSet).sort((a, b) => a - b),
      confirm_shortfall: false,
      confirmed_shortfalls_signature: "",
    };
    setOwnerChoices(nextChoices);
    void refreshPreview(nextChoices);
  };

  const panConfirmations =
    (ownerChoices.pan_confirmations as Record<string, string> | undefined) ?? {};
  const depositoryAnswers =
    (ownerChoices.depository_answers as Record<string, string> | undefined) ?? {};
  const conflictResolutions =
    (ownerChoices.conflict_resolutions as Record<string, string> | undefined) ?? {};
  const missingPan = Boolean(
    (stmtPrev?.unconfirmed_accounts ?? []).some(
      (u) => !u.is_secondary_joint_copy && u.pan_required && !panConfirmations[u.account_key]
    )
  );
  const missingDepository = Boolean(
    (stmtPrev?.depository_groups ?? []).some(
      (g) => g.needs_answer && !depositoryAnswers[g.group_key]
    )
  );
  const canApprove =
    detail?.state === "pending" &&
    preview !== null &&
    !loadingDetail &&
    !staleMessage &&
    busyAction === null &&
    (detail.kind === "statement" ? !missingPan && !missingDepository : Boolean(csPrev?.can_apply));

  return (
    <div className="space-y-4">
      {error && (
        <div
          role="alert"
          className="p-3 rounded-[2px] border border-[var(--cv-loss)] bg-[var(--cv-loss-soft)] text-[var(--cv-loss)] text-[13px]"
        >
          {error}
        </div>
      )}
      {statusMessage && (
        <div
          role="status"
          className="p-3 rounded-[2px] border border-[var(--cv-gain)]/40 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)] text-[13px]"
        >
          {statusMessage}
        </div>
      )}

      {loadingList && items.length === 0 ? (
        <div className="cv-card p-6 text-[13px] text-[var(--cv-ink-muted)]">
          Loading review queue…
        </div>
      ) : items.length === 0 ? (
        <div className="cv-card p-6 text-center space-y-2">
          <p className="text-[14px] font-semibold">Nothing waiting for review</p>
          <p className="text-[12.5px] text-[var(--cv-ink-muted)] max-w-lg mx-auto">
            Statements, corporate action proposals, and bulk transaction edits or deletions
            submitted by connected AI assistants appear here so you can inspect the exact impact
            before anything touches your ledger.
          </p>
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
          {/* Queue list */}
          <div className="lg:col-span-4 space-y-4">
            <section aria-label="Pending review items" className="cv-card p-3 space-y-2">
              <h2 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-ink-muted)]">
                Pending ({pendingItems.length})
              </h2>
              {pendingItems.length === 0 ? (
                <p className="text-[12px] text-[var(--cv-ink-muted)] py-2">
                  All caught up — no pending items.
                </p>
              ) : (
                <ul className="space-y-1.5">
                  {pendingItems.map((it) => (
                    <li key={it.id}>
                      <button
                        type="button"
                        onClick={() => setSelectedId(it.id)}
                        className={`w-full text-left p-2.5 rounded-[2px] border transition-colors ${
                          selectedId === it.id
                            ? "border-[var(--cv-accent)] bg-[var(--cv-accent)]/5"
                            : "border-[var(--cv-rule)] hover:border-[var(--cv-rule-strong)]"
                        }`}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <span className="text-[13px] font-semibold break-words">
                            {maskPanText(it.title)}
                          </span>
                          <span
                            className={`shrink-0 px-1.5 py-0.5 text-[10px] rounded-[2px] border font-semibold ${
                              it.needs_details || it.inferred_from_prices
                                ? "border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)]"
                                : stateBadgeClass(it.state)
                            }`}
                          >
                            {it.needs_details
                              ? "Needs details"
                              : it.inferred_from_prices
                                ? "Inferred from prices"
                                : it.kind === "statement"
                                  ? "Statement"
                                  : it.change_set_kind === "transaction"
                                    ? "Transactions"
                                    : "Change set"}
                          </span>
                        </div>
                        <div className="mt-1 text-[11.5px] text-[var(--cv-ink-muted)] flex flex-wrap items-center gap-x-2 gap-y-0.5">
                          <span>{it.producer_label}</span>
                          <span>·</span>
                          <span>{it.summary}</span>
                        </div>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </section>

            {resolvedItems.length > 0 && (
              <section aria-label="Resolved review items" className="cv-card p-3 space-y-2">
                <h2 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-ink-muted)]">
                  Resolved ({resolvedItems.length})
                </h2>
                <ul className="space-y-1.5">
                  {resolvedItems.map((it) => (
                    <li key={it.id}>
                      <button
                        type="button"
                        onClick={() => setSelectedId(it.id)}
                        className={`w-full text-left p-2.5 rounded-[2px] border transition-colors ${
                          selectedId === it.id
                            ? "border-[var(--cv-accent)] bg-[var(--cv-accent)]/5"
                            : "border-[var(--cv-rule)] hover:border-[var(--cv-rule-strong)]"
                        }`}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <span className="text-[13px] font-medium break-words">
                            {maskPanText(it.title)}
                          </span>
                          <span
                            className={`shrink-0 px-1.5 py-0.5 text-[10px] rounded-[2px] border font-semibold capitalize ${stateBadgeClass(it.state)}`}
                          >
                            {it.state}
                          </span>
                        </div>
                        <div className="mt-1 text-[11px] text-[var(--cv-ink-muted)]">
                          {it.producer_label} · {formatIst(it.resolved_at || it.updated_at)}
                        </div>
                      </button>
                    </li>
                  ))}
                </ul>
              </section>
            )}
          </div>

          {/* Detail & Preview pane */}
          <div className="lg:col-span-8">
            {!detail ? (
              <div className="cv-card p-6 text-[13px] text-[var(--cv-ink-muted)]">
                Select an item to review its preview.
              </div>
            ) : (
              <div className="cv-card p-5 space-y-4">
                <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--cv-rule)] pb-3">
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-[16px] font-semibold break-words">
                        {maskPanText(detail.title)}
                      </h2>
                      <span
                        className={`px-2 py-0.5 text-[11px] rounded-[2px] border font-semibold capitalize ${stateBadgeClass(detail.state)}`}
                      >
                        {detail.state}
                      </span>
                      {detail.transcribed_by_agent && (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 text-[11px] rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold">
                          <Bot className="w-3 h-3" aria-hidden="true" />
                          Transcribed by an agent
                        </span>
                      )}
                      {detail.needs_details && (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 text-[11px] rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold">
                          Needs details
                        </span>
                      )}
                      {detail.inferred_from_prices && (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 text-[11px] rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold">
                          Inferred from prices
                        </span>
                      )}
                    </div>
                    <p className="text-[12px] text-[var(--cv-ink-muted)]">
                      Submitted by <strong className="text-[var(--cv-ink)]">{detail.producer_label}</strong>{" "}
                      on {formatIst(detail.created_at)}
                      {detail.source_count > 1 && ` · ${detail.source_count} submissions merged`}
                    </p>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    {detail.state === "pending" && (
                      <>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void refreshPreview()}
                          className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-[2px] border border-[var(--cv-rule)] text-[12px] hover:border-[var(--cv-accent)] disabled:opacity-50"
                        >
                          <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                          <span>Refresh preview</span>
                        </button>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleReject()}
                          className="inline-flex items-center gap-1 px-3 py-1.5 rounded-[2px] border border-[var(--cv-loss)]/60 text-[var(--cv-loss)] text-[12px] font-semibold hover:bg-[var(--cv-loss-soft)] disabled:opacity-50"
                        >
                          <X className="w-3.5 h-3.5" aria-hidden="true" />
                          <span>
                            {busyAction === "reject"
                              ? "Dismissing…"
                              : detail.needs_details
                                ? "Dismiss"
                                : detail.inferred_from_prices && (detail.options?.length ?? 0) > 1
                                  ? "Neither / Dismiss"
                                  : "Reject"}
                          </span>
                        </button>
                        {!detail.needs_details && (
                          <button
                            type="button"
                            disabled={!canApprove}
                            onClick={() => void handleApprove()}
                            className="inline-flex items-center gap-1 px-3.5 py-1.5 rounded-[2px] bg-[var(--cv-accent)] hover:bg-[var(--cv-accent-hover)] text-[var(--cv-accent-ink)] text-[12px] font-semibold disabled:opacity-50"
                          >
                            <Check className="w-3.5 h-3.5" aria-hidden="true" />
                            <span>{busyAction === "approve" ? "Approving…" : "Approve"}</span>
                          </button>
                        )}
                      </>
                    )}
                    {detail.state === "applied" && (
                      <button
                        type="button"
                        disabled={busyAction !== null}
                        onClick={() => void handleUndo()}
                        className="inline-flex items-center gap-1 px-3 py-1.5 rounded-[2px] border border-[var(--cv-loss)]/60 text-[var(--cv-loss)] text-[12px] font-semibold hover:bg-[var(--cv-loss-soft)] disabled:opacity-50"
                      >
                        <Undo2 className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>{busyAction === "undo" ? "Undoing…" : "Undo"}</span>
                      </button>
                    )}
                    {(detail.state === "rejected" ||
                      detail.state === "undone" ||
                      detail.state === "failed") && (
                      <button
                        type="button"
                        disabled={busyAction !== null}
                        onClick={() => void handleReopen()}
                        className="inline-flex items-center gap-1 px-3 py-1.5 rounded-[2px] border border-[var(--cv-rule-strong)] text-[12px] font-semibold hover:border-[var(--cv-accent)] disabled:opacity-50"
                      >
                        <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>{busyAction === "reopen" ? "Reopening…" : "Reopen"}</span>
                      </button>
                    )}
                  </div>
                </div>

                {staleMessage && (
                  <div
                    role="alert"
                    className="p-3 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[12.5px] flex flex-wrap items-center justify-between gap-2"
                  >
                    <span className="flex items-center gap-2 text-[var(--cv-warning)] font-medium">
                      <AlertTriangle className="w-4 h-4 shrink-0" aria-hidden="true" />
                      <span>{staleMessage}</span>
                    </span>
                    <button
                      type="button"
                      onClick={() => void refreshPreview()}
                      className="px-3 py-1 rounded-[2px] bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] text-[12px] font-semibold"
                    >
                      Refresh preview
                    </button>
                  </div>
                )}

                {detail.out_of_scope_pan && (
                  <div
                    role="status"
                    className="p-3 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[12.5px] flex items-start gap-2"
                  >
                    <AlertTriangle className="w-4 h-4 text-[var(--cv-warning)] shrink-0 mt-0.5" aria-hidden="true" />
                    <span>
                      <strong>Out-of-scope PAN:</strong> this statement includes a PAN outside the
                      submitting token&apos;s read scope. Confirm the account owner below before
                      approving.
                    </span>
                  </div>
                )}

                {detail.needs_details && (
                  <div
                    role="status"
                    className="p-3.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12.5px] space-y-2"
                  >
                    <div className="flex items-start gap-2">
                      <AlertTriangle
                        className="w-4 h-4 text-[var(--cv-warning)] shrink-0 mt-0.5"
                        aria-hidden="true"
                      />
                      <div className="space-y-1">
                        <div className="font-semibold">
                          This corporate action needs full terms before it can be recorded
                        </div>
                        {Boolean(detail.options?.[0]?.operations?.[0]?.purpose_text) && (
                          <div className="font-mono-code text-[12px] bg-[var(--cv-surface)] px-2 py-1 rounded-[2px] border border-[var(--cv-rule)]">
                            {String(detail.options?.[0]?.operations?.[0]?.purpose_text)}
                          </div>
                        )}
                        <p className="text-[var(--cv-ink-muted)]">
                          {String(
                            detail.options?.[0]?.operations?.[0]?.guidance ??
                              "Open this holding to enter the exact terms from the official circular, or ask an AI agent connected via MCP to propose the full details."
                          )}
                        </p>
                      </div>
                    </div>
                    {(detail.target_instrument_id ?? csPrev?.target_instrument_id) && (
                      <div>
                        <a
                          href={`/holdings?instrument=${detail.target_instrument_id ?? csPrev?.target_instrument_id}`}
                          className="inline-flex items-center gap-1 px-3 py-1.5 rounded-[2px] bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] text-[12px] font-semibold hover:bg-[var(--cv-accent-hover)]"
                        >
                          <span>Open holding →</span>
                        </a>
                      </div>
                    )}
                  </div>
                )}

                {(() => {
                  const selectedOptId = String(
                    ownerChoices.selected_option_id || detail.options?.[0]?.id || ""
                  );
                  const selectedOpt = (detail.options ?? []).find((o) => o.id === selectedOptId);
                  const activeWarnings = selectedOpt
                    ? selectedOpt.warnings ?? []
                    : detail.proposal_warnings ?? [];
                  if (activeWarnings.length === 0) return null;
                  return (
                    <div
                      role="alert"
                      className="p-3 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[12.5px] space-y-1"
                    >
                      {activeWarnings.map((w, idx) => (
                        <div key={idx} className="flex items-start gap-2">
                          <AlertTriangle
                            className="w-4 h-4 text-[var(--cv-warning)] shrink-0 mt-0.5"
                            aria-hidden="true"
                          />
                          <span>{w}</span>
                        </div>
                      ))}
                    </div>
                  );
                })()}

                {loadingDetail && (
                  <div className="text-[13px] text-[var(--cv-ink-muted)] py-4">
                    Computing preview…
                  </div>
                )}

                {/* Change-set options & evidence */}
                {detail.kind === "change_set" && (detail.options?.length ?? 0) > 1 && (
                  <fieldset className="p-3 rounded-[2px] border border-[var(--cv-rule)] space-y-2">
                    <legend className="px-1 text-[12px] font-semibold text-[var(--cv-ink-muted)]">
                      Choose which proposal to apply
                    </legend>
                    {(detail.options ?? []).map((opt) => {
                      const selected =
                        String(ownerChoices.selected_option_id || detail.options?.[0]?.id) ===
                        opt.id;
                      return (
                        <label
                          key={opt.id}
                          className={`flex items-start gap-2.5 p-2 rounded-[2px] border cursor-pointer ${
                            selected
                              ? "border-[var(--cv-accent)] bg-[var(--cv-accent)]/5"
                              : "border-[var(--cv-rule)]"
                          }`}
                        >
                          <input
                            type="radio"
                            name={`review-option-${detail.id}`}
                            checked={selected}
                            disabled={detail.state !== "pending"}
                            onChange={() => {
                              const next = { ...ownerChoices, selected_option_id: opt.id };
                              setOwnerChoices(next);
                              if (detail.state === "pending") {
                                void refreshPreview(next);
                              }
                            }}
                            className="mt-0.5"
                          />
                          <div className="text-[12.5px]">
                            <div className="flex flex-wrap items-center gap-1.5 font-semibold">
                              <span>{opt.label}</span>
                              {opt.inferred_from_prices && (
                                <span className="px-1.5 py-0.5 text-[10px] rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold">
                                  Inferred from prices
                                </span>
                              )}
                            </div>
                            {opt.producer_label && (
                              <div className="text-[11px] text-[var(--cv-ink-muted)]">
                                Proposed by {opt.producer_label}
                              </div>
                            )}
                          </div>
                        </label>
                      );
                    })}
                  </fieldset>
                )}

                {detail.kind === "change_set" && (detail.evidence?.length ?? 0) > 0 && (
                  <div className="space-y-2">
                    <h3 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-ink-muted)]">
                      Evidence
                    </h3>
                    {(detail.evidence ?? []).map((ev, idx) => (
                      <blockquote
                        key={idx}
                        className="p-3 rounded-[2px] border-l-2 border-[var(--cv-accent)] bg-[var(--cv-surface)] text-[12.5px] space-y-1"
                      >
                        <div className="flex flex-wrap items-center gap-2 font-semibold">
                          <span>{ev.source}</span>
                          {ev.url && (
                            <a
                              href={ev.url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1 text-[11.5px] text-[var(--cv-accent)] hover:underline font-normal"
                            >
                              <span>Open source</span>
                              <ExternalLink className="w-3 h-3" aria-hidden="true" />
                            </a>
                          )}
                        </div>
                        {ev.quote && (
                          <p className="text-[var(--cv-ink-muted)] italic">&ldquo;{ev.quote}&rdquo;</p>
                        )}
                      </blockquote>
                    ))}
                  </div>
                )}

                {/* Resolved summary for transaction change sets */}
                {detail.state !== "pending" &&
                  detail.kind === "change_set" &&
                  detail.change_set_kind === "transaction" &&
                  detail.applied_result && (
                    <div className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[12.5px] space-y-1">
                      <div className="font-semibold">
                        Batch outcome (proposed by {detail.producer_label})
                      </div>
                      <div className="text-[var(--cv-ink-muted)]">
                        Edited {String(detail.applied_result.edited_count ?? 0)} · Deleted{" "}
                        {String(detail.applied_result.deleted_count ?? 0)} · Skipped{" "}
                        {String(detail.applied_result.skipped_count ?? 0)}
                      </div>
                    </div>
                  )}

                {/* Change-set preview */}
                {csPrev && (
                  <div className="space-y-4">
                    {(csPrev.warnings ?? []).length > 0 && (
                      <div className="p-3 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12.5px] space-y-1">
                        {(csPrev.warnings ?? []).map((w, i) => (
                          <p key={i}>{w}</p>
                        ))}
                      </div>
                    )}
                    {(csPrev.blocking_errors ?? []).length > 0 && (
                      <div
                        role="alert"
                        className="p-3 rounded-[2px] border border-[var(--cv-loss)] bg-[var(--cv-loss-soft)] text-[var(--cv-loss)] text-[12.5px] space-y-1"
                      >
                        {(csPrev.blocking_errors ?? []).map((e, i) => (
                          <p key={i}>{e}</p>
                        ))}
                      </div>
                    )}

                    {/* Overall impact KPI strip */}
                    {csPrev.overall_impact && (
                      <div className="space-y-1.5">
                        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-[12px]">
                          <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                            <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">
                              Holdings affected
                            </div>
                            <div className="text-[16px] font-semibold">
                              {csPrev.overall_impact.holdings_affected}
                            </div>
                          </div>
                          <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                            <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">
                              Cost basis
                            </div>
                            <div className="text-[12.5px] font-semibold">
                              <Money value={csPrev.overall_impact.before_cost} privacy={privacy} /> →{" "}
                              <Money value={csPrev.overall_impact.after_cost} privacy={privacy} />
                            </div>
                          </div>
                          <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                            <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">
                              Realized gains
                            </div>
                            <div className="text-[12.5px] font-semibold">
                              <Money
                                value={csPrev.overall_impact.before_realized_gain}
                                privacy={privacy}
                              />{" "}
                              →{" "}
                              <Money
                                value={csPrev.overall_impact.after_realized_gain}
                                privacy={privacy}
                              />
                            </div>
                          </div>
                          <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                            <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">
                              Estimated tax
                            </div>
                            <div className="text-[12.5px] font-semibold">
                              <Money
                                value={csPrev.overall_impact.before_estimated_tax}
                                privacy={privacy}
                              />{" "}
                              →{" "}
                              <Money
                                value={csPrev.overall_impact.after_estimated_tax}
                                privacy={privacy}
                              />
                            </div>
                          </div>
                        </div>
                        {csPrev.overall_impact.has_incomplete_gains && (
                          <p className="text-[11.5px] text-[var(--cv-warning)]">
                            Some disposals in affected FYs are incomplete (missing cost, purchase
                            date, or unmatched units), so realized gain and tax totals are partial
                            estimates.
                          </p>
                        )}
                      </div>
                    )}

                    {/* Shortfall warning banner + explicit consent */}
                    {csPrev.requires_shortfall_confirmation && (
                      <div
                        role="alert"
                        className="p-3 rounded-[2px] border border-[var(--cv-warning)] bg-[var(--cv-warning-soft)] text-[12.5px] space-y-2"
                      >
                        <div className="flex items-start gap-2 font-medium text-[var(--cv-warning)]">
                          <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" aria-hidden="true" />
                          <span>
                            {csPrev.shortfall_message ||
                              "Applying these changes creates a unit shortfall on one or more disposals."}
                          </span>
                        </div>
                        {(csPrev.shortfalls ?? []).length > 0 && (
                          <ul className="pl-6 list-disc text-[12px] space-y-0.5">
                            {(csPrev.shortfalls ?? []).map((sf, idx) => (
                              <li key={idx}>
                                {sf.trade_date} · {sf.instrument_name} ({sf.account_label}):{" "}
                                <span className="font-mono-code font-semibold">
                                  {sf.units_short}
                                </span>{" "}
                                units short
                              </li>
                            ))}
                          </ul>
                        )}
                        <label className="flex items-center gap-2 pt-1 cursor-pointer font-semibold">
                          <input
                            type="checkbox"
                            checked={Boolean(ownerChoices.confirm_shortfall)}
                            disabled={busyAction !== null}
                            onChange={(e) => {
                              const nextChoices: Record<string, unknown> = {
                                ...ownerChoices,
                                confirm_shortfall: e.target.checked,
                                confirmed_shortfalls_signature: e.target.checked
                                  ? csPrev.shortfalls_signature || ""
                                  : "",
                              };
                              setOwnerChoices(nextChoices);
                              void refreshPreview(nextChoices);
                            }}
                          />
                          <span>Confirm unit shortfall and apply anyway</span>
                        </label>
                      </div>
                    )}

                    {/* Transaction change-set sections (Proposed edits & Proposed deletions) */}
                    {isTxnChangeSet ? (
                      <div className="space-y-4">
                        {selectedStaleCount > 0 && (
                          <div className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12px]">
                            <span>
                              {selectedStaleCount} selected transaction
                              {selectedStaleCount === 1 ? "" : "s"} changed since proposed.
                            </span>
                            <button
                              type="button"
                              disabled={busyAction !== null}
                              onClick={untickAllStaleRows}
                              className="px-2.5 py-1 rounded-[2px] border border-[var(--cv-warning)] font-semibold text-[12px] hover:bg-[var(--cv-surface)] disabled:opacity-50"
                            >
                              Untick all changed rows
                            </button>
                          </div>
                        )}

                        {editOps.length > 0 && (
                          <section aria-label="Proposed edits" className="space-y-1.5">
                            <h3 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-ink-muted)]">
                              Proposed edits ({editOps.length})
                            </h3>
                            <ul className="space-y-2">
                              {editOps.map((op) => {
                                const checked = !excludedSet.has(op.index);
                                const badge = opStatusBadge(op.status, !checked);
                                return (
                                  <li
                                    key={op.index}
                                    className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] space-y-1.5 text-[12.5px]"
                                  >
                                    <div className="flex flex-wrap items-start justify-between gap-2">
                                      <label className="flex items-start gap-2 cursor-pointer">
                                        <input
                                          type="checkbox"
                                          aria-label={`Include edit for transaction #${op.event_id}`}
                                          checked={checked}
                                          disabled={detail.state !== "pending" || busyAction !== null}
                                          onChange={() => toggleOpIndex(op)}
                                          className="mt-0.5"
                                        />
                                        <div>
                                          <div className="font-semibold">
                                            <span className="font-mono-code">#{op.event_id}</span>{" "}
                                            · {op.trade_date} ·{" "}
                                            <span className="font-mono-code">{op.event_type}</span>{" "}
                                            · {op.instrument_name || "Transaction"}
                                          </div>
                                          {op.account_label && (
                                            <div className="text-[11.5px] text-[var(--cv-ink-muted)]">
                                              {op.account_label}
                                              {op.owner_pan_masked && (
                                                <>
                                                  {" · "}
                                                  <PanText
                                                    pan={op.owner_pan_masked}
                                                    privacy={privacy}
                                                  />
                                                </>
                                              )}
                                            </div>
                                          )}
                                        </div>
                                      </label>
                                      <span
                                        className={`shrink-0 px-2 py-0.5 text-[10.5px] rounded-[2px] border font-semibold ${badge.cls}`}
                                      >
                                        {badge.label}
                                      </span>
                                    </div>
                                    {(op.field_diffs ?? []).length > 0 && (
                                      <div className="pl-6 flex flex-wrap gap-2 text-[12px]">
                                        {(op.field_diffs ?? []).map((d, di) => (
                                          <span
                                            key={di}
                                            className="px-2 py-0.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-bg)] font-mono-code"
                                          >
                                            <span className="text-[var(--cv-ink-muted)]">
                                              {d.field}:
                                            </span>{" "}
                                            <span className="line-through text-[var(--cv-ink-muted)]">
                                              {d.before || "—"}
                                            </span>{" "}
                                            →{" "}
                                            <span className="font-semibold text-[var(--cv-ink)]">
                                              {d.after || "—"}
                                            </span>
                                            {d.derived && (
                                              <span className="ml-1 text-[10px] text-[var(--cv-ink-muted)]">
                                                (derived)
                                              </span>
                                            )}
                                          </span>
                                        ))}
                                      </div>
                                    )}
                                    {op.reason && (
                                      <p className="pl-6 text-[11.5px] text-[var(--cv-ink-muted)]">
                                        Reason: {op.reason}
                                      </p>
                                    )}
                                    {op.status !== "ready" && op.status !== "skipped" && (
                                      <p className="pl-6 text-[11.5px] text-[var(--cv-loss)]">
                                        {op.message}
                                      </p>
                                    )}
                                  </li>
                                );
                              })}
                            </ul>
                          </section>
                        )}

                        {deleteOps.length > 0 && (
                          <section
                            aria-label="Proposed deletions"
                            className="p-3 rounded-[2px] border border-[var(--cv-loss)]/40 bg-[var(--cv-loss-soft)]/30 space-y-2"
                          >
                            <h3 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-loss)]">
                              Proposed deletions ({deleteOps.length})
                            </h3>
                            <ul className="space-y-2">
                              {deleteOps.map((op) => {
                                const checked = !excludedSet.has(op.index);
                                const badge = opStatusBadge(op.status, !checked);
                                const cur = op.current_values as Record<string, unknown> | null;
                                return (
                                  <li
                                    key={op.index}
                                    className="p-3 rounded-[2px] border border-[var(--cv-loss)]/30 bg-[var(--cv-surface)] space-y-1.5 text-[12.5px]"
                                  >
                                    <div className="flex flex-wrap items-start justify-between gap-2">
                                      <label className="flex items-start gap-2 cursor-pointer">
                                        <input
                                          type="checkbox"
                                          aria-label={`Include deletion for transaction #${op.event_id}`}
                                          checked={checked}
                                          disabled={detail.state !== "pending" || busyAction !== null}
                                          onChange={() => toggleOpIndex(op)}
                                          className="mt-0.5"
                                        />
                                        <div>
                                          <div className="font-semibold">
                                            <span className="font-mono-code">#{op.event_id}</span>{" "}
                                            · {op.trade_date} ·{" "}
                                            <span className="font-mono-code">{op.event_type}</span>{" "}
                                            · {op.instrument_name || "Transaction"}
                                          </div>
                                          {op.account_label && (
                                            <div className="text-[11.5px] text-[var(--cv-ink-muted)]">
                                              {op.account_label}
                                              {op.owner_pan_masked && (
                                                <>
                                                  {" · "}
                                                  <PanText
                                                    pan={op.owner_pan_masked}
                                                    privacy={privacy}
                                                  />
                                                </>
                                              )}
                                            </div>
                                          )}
                                        </div>
                                      </label>
                                      <span
                                        className={`shrink-0 px-2 py-0.5 text-[10.5px] rounded-[2px] border font-semibold ${badge.cls}`}
                                      >
                                        {badge.label}
                                      </span>
                                    </div>
                                    {cur && (
                                      <div className="pl-6 flex flex-wrap gap-3 text-[11.5px] font-mono-code text-[var(--cv-ink-muted)]">
                                        <span>Qty: {String(cur.quantity ?? "0")}</span>
                                        <span>Price: {String(cur.price ?? "0")}</span>
                                        <span>Amount: {String(cur.amount ?? "0")}</span>
                                        <span>Fees: {String(cur.fees ?? "0")}</span>
                                      </div>
                                    )}
                                    {(op.linked_event_ids ?? []).length > 0 && (
                                      <p className="pl-6 text-[11.5px] text-[var(--cv-warning)]">
                                        Linked NPS scheme change: also deletes leg{" "}
                                        {(op.linked_event_ids ?? [])
                                          .map((id) => `#${id}`)
                                          .join(", ")}
                                        .
                                      </p>
                                    )}
                                    {op.reason && (
                                      <p className="pl-6 text-[11.5px] text-[var(--cv-ink-muted)]">
                                        Reason: {op.reason}
                                      </p>
                                    )}
                                    {op.status !== "ready" && op.status !== "skipped" && (
                                      <p className="pl-6 text-[11.5px] text-[var(--cv-loss)]">
                                        {op.message}
                                      </p>
                                    )}
                                  </li>
                                );
                              })}
                            </ul>
                          </section>
                        )}
                      </div>
                    ) : (
                      <div className="space-y-1.5">
                        <h3 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-ink-muted)]">
                          Proposed operations ({csOps.length})
                        </h3>
                        <ul className="space-y-1.5 text-[12.5px]">
                          {csOps.map((op) => (
                            <li
                              key={op.index}
                              className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] flex flex-wrap items-center justify-between gap-2"
                            >
                              <span className="font-medium">{op.description}</span>
                              <span
                                className={`text-[11px] font-semibold ${
                                  op.status === "ready"
                                    ? "text-[var(--cv-gain)]"
                                    : "text-[var(--cv-loss)]"
                                }`}
                              >
                                {op.message}
                              </span>
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}

                    {/* Per-FY realized gains & estimated tax impact */}
                    {(csPrev.gains_impacts ?? []).length > 0 && (
                      <div className="space-y-1.5">
                        <h3 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-ink-muted)]">
                          Realized gains &amp; estimated tax impact
                        </h3>
                        <div
                          className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto"
                          tabIndex={0}
                        >
                          <table className="cv-ledger-table text-[12px]">
                            <thead>
                              <tr>
                                <th>FY</th>
                                <th>Owner</th>
                                <th className="num">Before gain</th>
                                <th className="num">After gain</th>
                                <th className="num">Gain change</th>
                                <th className="num">Before tax</th>
                                <th className="num">After tax</th>
                                <th className="num">Tax change</th>
                              </tr>
                            </thead>
                            <tbody>
                              {(csPrev.gains_impacts ?? []).map((gi) => (
                                <tr key={`${gi.fy}-${gi.owner_pan_masked}`}>
                                  <td className="font-mono-code font-medium">{gi.fy}</td>
                                  <td>
                                    <PanText pan={gi.owner_pan_masked} privacy={privacy} />
                                  </td>
                                  <td className="num">
                                    <Money value={gi.before_realized_gain} privacy={privacy} />
                                  </td>
                                  <td className="num font-semibold">
                                    <Money value={gi.after_realized_gain} privacy={privacy} />
                                  </td>
                                  <td className="num">
                                    <Money value={gi.delta_realized_gain} privacy={privacy} />
                                  </td>
                                  <td className="num">
                                    <Money value={gi.before_estimated_tax} privacy={privacy} />
                                  </td>
                                  <td className="num font-semibold">
                                    <Money value={gi.after_estimated_tax} privacy={privacy} />
                                  </td>
                                  <td className="num">
                                    <Money value={gi.delta_estimated_tax} privacy={privacy} />
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    )}

                    {(csPrev.account_impacts ?? []).length > 0 && (
                      <div className="space-y-1.5">
                        <h3 className="text-[12px] font-semibold uppercase tracking-wider text-[var(--cv-ink-muted)]">
                          Before → After impact (as of {csPrev.as_of})
                        </h3>
                        <div className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto" tabIndex={0}>
                          <table className="cv-ledger-table text-[12px]">
                            <thead>
                              <tr>
                                <th>Account</th>
                                <th>Owner</th>
                                <th>Instrument</th>
                                <th className="num">Before units / bal</th>
                                <th className="num">After units / bal</th>
                                <th className="num">Change</th>
                                <th className="num">Before cost</th>
                                <th className="num">After cost</th>
                              </tr>
                            </thead>
                            <tbody>
                              {(csPrev.account_impacts ?? []).map((imp) => (
                                <tr key={`${imp.account_id}-${imp.instrument_id}`}>
                                  <td className="font-medium">{imp.account_label}</td>
                                  <td>
                                    {imp.owner_pan_masked ? (
                                      <PanText pan={imp.owner_pan_masked} privacy={privacy} />
                                    ) : (
                                      <span className="text-[var(--cv-ink-muted)]">Unassigned</span>
                                    )}
                                  </td>
                                  <td>
                                    <div className="font-medium">{imp.instrument_name}</div>
                                    {imp.isin && (
                                      <div className="font-mono-code text-[11px] text-[var(--cv-ink-muted)]">
                                        {imp.isin}
                                      </div>
                                    )}
                                    {imp.impact_kind === "custom" &&
                                      (imp.before_value || imp.after_value) && (
                                        <div className="text-[11px] text-[var(--cv-ink-muted)]">
                                          Stated value:{" "}
                                          <Money
                                            value={imp.before_value ?? "0.00"}
                                            privacy={privacy}
                                          />{" "}
                                          →{" "}
                                          <Money
                                            value={imp.after_value ?? "0.00"}
                                            privacy={privacy}
                                          />
                                        </div>
                                      )}
                                  </td>
                                  <td className="num font-mono-code">
                                    {imp.impact_kind === "cash" ? (
                                      <Money value={imp.before_units} privacy={privacy} />
                                    ) : (
                                      imp.before_units
                                    )}
                                  </td>
                                  <td className="num font-mono-code font-semibold">
                                    {imp.impact_kind === "cash" ? (
                                      <Money value={imp.after_units} privacy={privacy} />
                                    ) : (
                                      imp.after_units
                                    )}
                                  </td>
                                  <td className="num font-mono-code">
                                    {imp.impact_kind === "cash" ? (
                                      <Money value={imp.delta_units} privacy={privacy} />
                                    ) : (
                                      imp.delta_units
                                    )}
                                  </td>
                                  <td className="num">
                                    <Money value={imp.before_cost} privacy={privacy} />
                                  </td>
                                  <td className="num">
                                    <Money value={imp.after_cost} privacy={privacy} />
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {/* Statement preview */}
                {detail.kind === "statement" &&
                  (detail.auto_apply_reasons ?? []).length > 0 && (
                    <div
                      role="note"
                      className="p-3 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12px] space-y-1"
                    >
                      <div className="font-semibold">Waited for manual review:</div>
                      <ul className="list-disc pl-4 space-y-0.5">
                        {(detail.auto_apply_reasons ?? []).map((reason, idx) => (
                          <li key={idx}>{reason}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                {detail.kind === "statement" && detail.state === "pending" && passwordRequired && (
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      void refreshPreview(ownerChoices, pdfPassword);
                    }}
                    className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] space-y-2 text-[12px]"
                  >
                    <div className="font-semibold">This PDF is password-protected</div>
                    <p className="text-[var(--cv-ink-muted)]">
                      Enter the statement password to preview and approve it (never saved to disk).
                    </p>
                    <div className="flex flex-wrap items-center gap-2">
                      <input
                        type="password"
                        value={pdfPassword}
                        onChange={(e) => setPdfPassword(e.target.value)}
                        placeholder="Statement PDF password"
                        aria-label="Statement PDF password"
                        className="flex-1 min-w-[200px] px-2.5 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface-raised)]"
                      />
                      <button
                        type="submit"
                        disabled={!pdfPassword || busyAction !== null}
                        className="px-3 py-1 rounded-[2px] bg-[var(--cv-accent)] text-[var(--cv-accent-ink)] font-semibold disabled:opacity-50"
                      >
                        Unlock &amp; preview
                      </button>
                    </div>
                  </form>
                )}

                {stmtPrev && (
                  <div className="space-y-4">
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-[12px]">
                      <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                        <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">New rows</div>
                        <div className="text-[16px] font-semibold">{stmtPrev.new_count}</div>
                      </div>
                      <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                        <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">Duplicates</div>
                        <div className="text-[16px] font-semibold">{stmtPrev.duplicate_count}</div>
                      </div>
                      <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                        <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">Conflicts</div>
                        <div className="text-[16px] font-semibold">{stmtPrev.conflict_count}</div>
                      </div>
                      <div className="p-2.5 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]">
                        <div className="text-[10px] uppercase text-[var(--cv-ink-muted)]">Balances</div>
                        <div className="text-[16px] font-semibold">{stmtPrev.snapshot_count}</div>
                      </div>
                    </div>

                    {(stmtPrev.warnings ?? []).length > 0 && (
                      <div className="p-3 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[12px] space-y-1">
                        {(stmtPrev.warnings ?? []).map((w, i) => (
                          <p key={i}>{w}</p>
                        ))}
                      </div>
                    )}

                    {(stmtPrev.unconfirmed_accounts ?? []).some(
                      (u) => u.pan_required || Boolean(panConfirmations[u.account_key])
                    ) && (
                      <div className="p-3 rounded-[2px] border border-[var(--cv-rule)] space-y-2">
                        <h3 className="text-[12px] font-semibold">Confirm account owners</h3>
                        {(stmtPrev.unconfirmed_accounts ?? [])
                          .filter(
                            (u) => u.pan_required || Boolean(panConfirmations[u.account_key])
                          )
                          .map((u) => (
                            <div
                              key={u.account_key}
                              className="flex flex-wrap items-center justify-between gap-2 text-[12px]"
                            >
                              <div>
                                <div>
                                  <strong>{u.institution}</strong> · {u.external_id}
                                </div>
                                {u.pan_required_message && (
                                  <div className="text-[11px] text-[var(--cv-ink-muted)]">
                                    {u.pan_required_message}
                                  </div>
                                )}
                              </div>
                              <select
                                aria-label={`PAN for ${u.institution} ${u.external_id}`}
                                value={panConfirmations[u.account_key] || ""}
                                onChange={(e) => {
                                  const nextConf = {
                                    ...panConfirmations,
                                    [u.account_key]: e.target.value,
                                  };
                                  const nextChoices = {
                                    ...ownerChoices,
                                    pan_confirmations: nextConf,
                                  };
                                  setOwnerChoices(nextChoices);
                                  void refreshPreview(nextChoices);
                                }}
                                className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]"
                              >
                                <option value="">Choose PAN…</option>
                                {pans.map((p) => (
                                  <option key={p.pan_id} value={p.pan}>
                                    {maskPanText(p.label)} ({maskPan(p.pan)})
                                  </option>
                                ))}
                              </select>
                            </div>
                          ))}
                      </div>
                    )}

                    {(stmtPrev.depository_groups ?? []).some(
                      (g) => g.needs_answer || Boolean(depositoryAnswers[g.group_key])
                    ) && (
                      <div className="p-3 rounded-[2px] border border-[var(--cv-rule)] space-y-2">
                        <h3 className="text-[12px] font-semibold">
                          Depository settlement questions
                        </h3>
                        {(stmtPrev.depository_groups ?? [])
                          .filter((g) => g.needs_answer || Boolean(depositoryAnswers[g.group_key]))
                          .map((g) => (
                            <div
                              key={g.group_key}
                              className="flex flex-wrap items-center justify-between gap-2 text-[12px]"
                            >
                              <div>
                                <div className="font-medium">{g.instrument_name}</div>
                                {g.question_prompt && (
                                  <div className="text-[11px] text-[var(--cv-ink-muted)]">
                                    {g.question_prompt}
                                  </div>
                                )}
                              </div>
                              <select
                                aria-label={`Depository answer for ${g.instrument_name}`}
                                value={depositoryAnswers[g.group_key] || ""}
                                onChange={(e) => {
                                  const nextAns = {
                                    ...depositoryAnswers,
                                    [g.group_key]: e.target.value,
                                  };
                                  const nextChoices = {
                                    ...ownerChoices,
                                    depository_answers: nextAns,
                                  };
                                  setOwnerChoices(nextChoices);
                                  void refreshPreview(nextChoices);
                                }}
                                className="px-2 py-1 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]"
                              >
                                <option value="">Choose…</option>
                                <option value="add">Add units ({g.add_units})</option>
                                <option value="skip">Skip ({g.skip_units})</option>
                              </select>
                            </div>
                          ))}
                      </div>
                    )}

                    <div className="border border-[var(--cv-rule)] rounded-[2px] overflow-x-auto" tabIndex={0}>
                      <table className="cv-ledger-table text-[12px]">
                        <thead>
                          <tr>
                            <th>Status</th>
                            <th>Date</th>
                            <th>Type</th>
                            <th>Instrument</th>
                            <th>Account</th>
                            <th className="num">Qty</th>
                            <th className="num">Amount</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(stmtPrev.diff_events ?? []).slice(0, 100).map((ev) => (
                            <tr key={ev.row_index}>
                              <td className="capitalize font-semibold">
                                <div>{ev.status}</div>
                                {ev.status === "conflict" && (
                                  <select
                                    aria-label={`Conflict resolution for row ${ev.row_index}`}
                                    value={conflictResolutions[String(ev.row_index)] || "skip"}
                                    onChange={(e) => {
                                      const nextRes = {
                                        ...conflictResolutions,
                                        [String(ev.row_index)]: e.target.value,
                                      };
                                      const nextChoices = {
                                        ...ownerChoices,
                                        conflict_resolutions: nextRes,
                                      };
                                      setOwnerChoices(nextChoices);
                                      void refreshPreview(nextChoices);
                                    }}
                                    className="mt-1 px-1.5 py-0.5 text-[11px] rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)]"
                                  >
                                    <option value="skip">Skip</option>
                                    {ev.conflicting_event_id !== null &&
                                      ev.conflicting_event_id !== undefined && (
                                        <option value="replace_existing">Replace existing</option>
                                      )}
                                    <option value="keep_both">Keep both</option>
                                  </select>
                                )}
                              </td>
                              <td className="font-mono-code">{ev.trade_date}</td>
                              <td className="font-mono-code">{ev.event_type}</td>
                              <td>
                                <div className="font-medium">{ev.instrument_name}</div>
                                {ev.isin && (
                                  <div className="font-mono-code text-[11px] text-[var(--cv-ink-muted)]">
                                    {ev.isin}
                                  </div>
                                )}
                              </td>
                              <td>{ev.account_label}</td>
                              <td className="num font-mono-code">{ev.quantity}</td>
                              <td className="num">
                                <Money value={ev.amount} privacy={privacy} />
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                    <p className="text-[11.5px] text-[var(--cv-ink-muted)]">
                      Source format: {sourceKindLabel(stmtPrev.source_kind)}
                    </p>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};

export default InboxReviewTab;
