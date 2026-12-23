import { AlertTriangle, Clock, Info, Puzzle } from "lucide-react";
import React from "react";
import type { components } from "../../api/schema";
import type { OverviewNavigate } from "../../lib/overview";

type OverviewPluginCardDto = components["schemas"]["OverviewPluginCardDto"];
type PluginCardContentDto = components["schemas"]["PluginCardContentDto"];

const TONE_BADGE: Record<string, string> = {
  positive:
    "border-[var(--cv-gain)]/50 bg-[var(--cv-gain-soft)] text-[var(--cv-gain)]",
  warning:
    "border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)]",
  danger:
    "border-[var(--cv-error)]/60 bg-[var(--cv-error-soft)] text-[var(--cv-error)]",
  info:
    "border-[var(--cv-accent)]/50 bg-[var(--cv-accent-soft)] text-[var(--cv-accent)]",
  neutral:
    "border-[var(--cv-rule)] bg-[var(--cv-surface-sunken)] text-[var(--cv-ink-muted)]",
};

const TONE_BAR: Record<string, string> = {
  positive: "bg-[var(--cv-gain)]",
  warning: "bg-[var(--cv-warning)]",
  danger: "bg-[var(--cv-error)]",
  info: "bg-[var(--cv-accent)]",
  neutral: "bg-[var(--cv-ink-muted)]",
};

const TONE_TEXT: Record<string, string> = {
  positive: "text-[var(--cv-gain)]",
  warning: "text-[var(--cv-warning)]",
  danger: "text-[var(--cv-error)]",
  info: "text-[var(--cv-accent)]",
  neutral: "text-[var(--cv-ink)]",
};

function formatGeneratedAt(iso: string): string {
  try {
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return iso;
    return dt.toLocaleString("en-IN", {
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

function clampPct(raw: string): number {
  const n = Number(raw);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(100, n));
}

function formatDeltaLabel(raw: string): string {
  const n = Number(raw);
  if (!Number.isFinite(n)) return `${raw} pp`;
  if (n > 0) return `+${raw} pp`;
  return `${raw} pp`;
}

export interface PluginCardViewProps {
  card: PluginCardContentDto;
  privacy: boolean;
  pluginName?: string;
  pluginSource?: "bundled" | "unverified";
  generatedAt?: string;
  staleRefresh?: boolean;
  staleError?: string | null;
  onOpenExtensions?: () => void;
}

export const PluginCardView: React.FC<PluginCardViewProps> = ({
  card,
  privacy,
  pluginName,
  pluginSource,
  generatedAt,
  staleRefresh = false,
  staleError = null,
  onOpenExtensions,
}) => {
  // Privacy Mode treats ALL plugin-generated values as sensitive so unverified plugins cannot
  // bypass masking by omitting sensitivity flags. For unverified plugins, collapse the entire
  // card body behind a placeholder showing only the plugin name and Unverified badge.
  const maskVal = (text: string): string => (privacy ? "•••••" : text);

  if (privacy && pluginSource === "unverified") {
    return (
      <article
        className="cv-card p-5 space-y-2"
        data-testid={`plugin-card-${card.key}`}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Puzzle
              className="w-4 h-4 text-[var(--cv-accent)] shrink-0"
              aria-hidden="true"
            />
            <h3 className="text-[15px] font-semibold text-[var(--cv-ink)]">
              {pluginName ?? "Unverified plugin"}
            </h3>
            <span className="inline-flex items-center px-1.5 py-0.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] text-[10.5px] font-semibold">
              Unverified
            </span>
          </div>
          {onOpenExtensions && (
            <button
              type="button"
              onClick={onOpenExtensions}
              className="text-[11.5px] text-[var(--cv-accent)] font-semibold hover:underline"
            >
              {pluginName ? `${pluginName} · Plugin` : "Extensions"}
            </button>
          )}
        </div>
        <p className="text-[12.5px] text-[var(--cv-ink-muted)]">
          Unverified plugin content hidden in privacy mode.
        </p>
      </article>
    );
  }

  return (
    <article
      className="cv-card p-5 space-y-4"
      data-testid={`plugin-card-${card.key}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="space-y-0.5 min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Puzzle
              className="w-4 h-4 text-[var(--cv-accent)] shrink-0"
              aria-hidden="true"
            />
            <h3 className="text-[15px] font-semibold text-[var(--cv-ink)]">
              {card.title}
            </h3>
            {card.badge && (
              <span
                className={`inline-flex items-center px-2 py-0.5 rounded-[2px] border text-[11px] font-semibold ${
                  privacy ? TONE_BADGE.neutral : (TONE_BADGE[card.badge.tone] ?? TONE_BADGE.neutral)
                }`}
              >
                {maskVal(card.badge.label)}
              </span>
            )}
            {pluginSource === "unverified" && (
              <span className="inline-flex items-center px-1.5 py-0.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] text-[10.5px] font-semibold">
                Unverified
              </span>
            )}
          </div>
          {card.subtitle && (
            <p className="text-[12.5px] text-[var(--cv-ink-muted)]">
              {privacy ? "Portfolio figures hidden in privacy mode" : card.subtitle}
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2 text-[11.5px] text-[var(--cv-ink-muted)]">
          {staleRefresh && (
            <span
              title={staleError || "Last refresh failed; showing previous result."}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[2px] border border-[var(--cv-warning)]/60 bg-[var(--cv-warning-soft)] text-[var(--cv-warning)] font-semibold"
            >
              <AlertTriangle className="w-3 h-3" aria-hidden="true" />
              <span>Stale (last refresh failed)</span>
            </span>
          )}
          {generatedAt && (
            <span className="inline-flex items-center gap-1">
              <Clock className="w-3 h-3" aria-hidden="true" />
              <span>Updated {formatGeneratedAt(generatedAt)}</span>
            </span>
          )}
          {onOpenExtensions && (
            <button
              type="button"
              onClick={onOpenExtensions}
              className="text-[var(--cv-accent)] font-semibold hover:underline"
            >
              {pluginName ? `${pluginName} · Plugin` : "Extensions"}
            </button>
          )}
        </div>
      </div>

      {card.disclaimer && (
        <div className="flex items-start gap-2 px-3 py-2 rounded-[2px] border border-[var(--cv-warning)]/50 bg-[var(--cv-warning-soft)] text-[12px] text-[var(--cv-ink)] leading-relaxed">
          <AlertTriangle
            className="w-3.5 h-3.5 text-[var(--cv-warning)] shrink-0 mt-0.5"
            aria-hidden="true"
          />
          <span>{card.disclaimer}</span>
        </div>
      )}

      {card.metrics && card.metrics.length > 0 && (
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          {card.metrics.map((m, idx) => (
            <div
              key={`${m.label}-${idx}`}
              className="p-3 rounded-[2px] border border-[var(--cv-rule)] bg-[var(--cv-surface)] space-y-0.5"
            >
              <div className="text-[11px] font-semibold uppercase tracking-wide text-[var(--cv-ink-muted)]">
                {m.label}
              </div>
              <div
                className={`text-[18px] font-semibold tabular-nums ${
                  TONE_TEXT[m.tone ?? "neutral"] ?? TONE_TEXT.neutral
                }`}
              >
                {maskVal(m.value)}
              </div>
              {m.subtext && (
                <div className="text-[11.5px] text-[var(--cv-ink-muted)]">
                  {privacy ? "•••••" : m.subtext}
                </div>
              )}
            </div>
          ))}
        </div>
      )}

      {card.bars && card.bars.length > 0 && (
        <div className="space-y-3">
          {card.bars.map((bar, idx) => {
            const cur = clampPct(bar.current_pct);
            const tgt = bar.target_pct != null ? clampPct(bar.target_pct) : null;
            return (
              <div key={`${bar.label}-${idx}`} className="space-y-1">
                <div className="flex flex-wrap items-baseline justify-between gap-2 text-[12.5px]">
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-[var(--cv-ink)]">
                      {bar.label}
                    </span>
                    {bar.value_display && (
                      <span className="text-[12px] text-[var(--cv-ink-muted)] tabular-nums">
                        {maskVal(bar.value_display)}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 tabular-nums">
                    <span className="font-semibold text-[var(--cv-ink)]">
                      {maskVal(`${bar.current_pct}%`)}
                    </span>
                    {bar.target_pct != null && (
                      <span className="text-[11.5px] text-[var(--cv-ink-muted)]">
                        target {maskVal(`${bar.target_pct}%`)}
                      </span>
                    )}
                    {bar.delta_pct != null && (
                      <span
                        className={`px-1.5 py-0.5 rounded-[2px] border text-[11px] font-semibold ${
                          TONE_BADGE[bar.tone ?? "neutral"] ?? TONE_BADGE.neutral
                        }`}
                      >
                        {maskVal(formatDeltaLabel(bar.delta_pct))}
                      </span>
                    )}
                  </div>
                </div>
                <div className="relative h-2.5 rounded-[2px] bg-[var(--cv-surface-sunken)] overflow-hidden">
                  <div
                    className={`h-full rounded-[2px] ${
                      TONE_BAR[bar.tone ?? "info"] ?? TONE_BAR.info
                    }`}
                    style={{ width: privacy ? "0%" : `${cur}%` }}
                  />
                  {tgt !== null && !privacy && (
                    <div
                      aria-hidden="true"
                      className="absolute top-0 bottom-0 w-0.5 bg-[var(--cv-ink)]"
                      style={{ left: `${tgt}%` }}
                      title={`Target ${bar.target_pct}%`}
                    />
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {card.table && card.table.rows.length > 0 && (
        <div className="overflow-x-auto border border-[var(--cv-rule)] rounded-[2px]">
          <table className="w-full text-left border-collapse text-[12.5px]">
            <thead>
              <tr className="border-b border-[var(--cv-rule)] bg-[var(--cv-surface-sunken)]/60">
                {card.table.columns.map((col, ci) => (
                  <th
                    key={`${col}-${ci}`}
                    className="px-3 py-1.5 font-semibold text-[11.5px] text-[var(--cv-ink-muted)]"
                  >
                    {col}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--cv-rule)]">
              {card.table.rows.map((row, ri) => (
                <tr key={ri}>
                  {row.map((cell, ci) => (
                    <td
                      key={ci}
                      className="px-3 py-1.5 text-[var(--cv-ink)] tabular-nums"
                    >
                      {maskVal(cell)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {card.callouts && card.callouts.length > 0 && (
        <div className="space-y-2">
          {card.callouts.map((c, idx) => (
            <div
              key={`${c.title}-${idx}`}
              className={`flex items-start gap-2 p-3 rounded-[2px] border text-[12px] leading-relaxed ${
                c.tone === "warning"
                  ? "border-[var(--cv-warning)]/50 bg-[var(--cv-warning-soft)] text-[var(--cv-ink)]"
                  : "border-[var(--cv-rule)] bg-[var(--cv-surface)] text-[var(--cv-ink-muted)]"
              }`}
            >
              {c.tone === "warning" ? (
                <AlertTriangle
                  className="w-3.5 h-3.5 text-[var(--cv-warning)] shrink-0 mt-0.5"
                  aria-hidden="true"
                />
              ) : (
                <Info
                  className="w-3.5 h-3.5 text-[var(--cv-accent)] shrink-0 mt-0.5"
                  aria-hidden="true"
                />
              )}
              <div className="space-y-0.5">
                <div className="font-semibold text-[var(--cv-ink)]">
                  {privacy ? "Details hidden in privacy mode" : c.title}
                </div>
                <div>
                  {privacy ? "•••••" : c.body}
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      {card.footer && (
        <p className="text-[11.5px] text-[var(--cv-ink-muted)] border-t border-[var(--cv-rule)] pt-2.5">
          {privacy ? "•••••" : card.footer}
        </p>
      )}
    </article>
  );
};

export interface OverviewPluginCardsProps {
  cards: OverviewPluginCardDto[];
  privacy: boolean;
  onNavigate: OverviewNavigate;
}

export const OverviewPluginCards: React.FC<OverviewPluginCardsProps> = ({
  cards,
  privacy,
  onNavigate,
}) => {
  if (!cards || cards.length === 0) return null;

  return (
    <section
      className="space-y-4"
      aria-label="Plugin cards"
      data-testid="overview-plugin-cards"
    >
      {cards.map((item) => (
        <PluginCardView
          key={`${item.plugin_id}:${item.card_key}`}
          card={item.card}
          privacy={privacy}
          pluginName={item.plugin_name}
          pluginSource={item.plugin_source}
          generatedAt={item.generated_at}
          staleRefresh={item.stale_refresh}
          staleError={item.stale_error}
          onOpenExtensions={() => onNavigate("settings", { settingsTab: "extensions" })}
        />
      ))}
    </section>
  );
};
