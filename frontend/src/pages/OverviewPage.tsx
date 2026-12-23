import React from "react";
import type { components } from "../api/schema";
import type { OverviewNavigate } from "../lib/overview";
import { OverviewAllocation } from "../components/overview/OverviewAllocation";
import { OverviewAllocationTable } from "../components/overview/OverviewAllocationTable";
import { OverviewFreshness } from "../components/overview/OverviewFreshness";
import { OverviewHero } from "../components/overview/OverviewHero";
import { OverviewMarginNotes } from "../components/overview/OverviewMarginNotes";
import { OverviewMovers } from "../components/overview/OverviewMovers";
import { OverviewOnboarding } from "../components/overview/OverviewOnboarding";
import { OverviewPerformanceChart } from "../components/overview/OverviewPerformanceChart";
import { OverviewPluginCards } from "../components/overview/OverviewPluginCards";
import { OverviewRecentActivity } from "../components/overview/OverviewRecentActivity";
import { OverviewTopHoldings } from "../components/overview/OverviewTopHoldings";

type OverviewResponse = components["schemas"]["OverviewResponse"];

export interface OverviewPageProps {
  data: OverviewResponse;
  privacy: boolean;
  themeKey: string;
  selectedPeriod: string;
  onSelectPeriod: (period: string) => void;
  onNavigate: OverviewNavigate;
  onOpenManual: () => void;
  sampleMode?: boolean;
  launchMode?: "start" | "web";
  onOpenBackups?: () => void;
  onEnterSample: () => Promise<void> | void;
  onDismissNote: (noteKey: string, action: "dismiss" | "snooze") => void;
  onSyncAll: () => void;
  syncing: boolean;
}

export const OverviewPage: React.FC<OverviewPageProps> = ({
  data,
  privacy,
  themeKey,
  selectedPeriod,
  onSelectPeriod,
  onNavigate,
  onOpenManual,
  sampleMode = false,
  launchMode = "web",
  onOpenBackups,
  onEnterSample,
  onDismissNote,
  onSyncAll,
  syncing,
}) => {
  if (data.holdings_count === 0 && data.recent_events.length === 0) {
    return (
      <div className="space-y-5">
        <OverviewOnboarding
          data={data}
          syncing={syncing}
          launchMode={launchMode}
          onOpenBackups={onOpenBackups}
          onNavigate={onNavigate}
          onOpenManual={onOpenManual}
          onSyncAll={onSyncAll}
          onEnterSample={onEnterSample}
        />
        <OverviewPluginCards
          cards={data.plugin_cards ?? []}
          privacy={privacy}
          onNavigate={onNavigate}
        />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <OverviewHero
        data={data}
        privacy={privacy}
        syncing={syncing}
        sampleMode={sampleMode}
        onNavigate={onNavigate}
        onSyncAll={onSyncAll}
      />
      <OverviewFreshness data={data} onNavigate={onNavigate} />
      <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_264px] gap-7 items-start">
        <div className="space-y-5 min-w-0">
          <OverviewPerformanceChart
            series={data.twr_series}
            selectedPeriod={selectedPeriod}
            onSelectPeriod={onSelectPeriod}
            themeKey={themeKey}
            privacy={privacy}
          />
          <OverviewAllocation data={data} privacy={privacy} themeKey={themeKey} />
          <OverviewPluginCards
            cards={data.plugin_cards ?? []}
            privacy={privacy}
            onNavigate={onNavigate}
          />
          <OverviewTopHoldings data={data} privacy={privacy} themeKey={themeKey} onNavigate={onNavigate} />
          <OverviewMovers data={data} privacy={privacy} onNavigate={onNavigate} />
          <OverviewAllocationTable data={data} privacy={privacy} />
          <OverviewRecentActivity data={data} privacy={privacy} onNavigate={onNavigate} />
        </div>
        <OverviewMarginNotes
          data={data}
          privacy={privacy}
          onDismissNote={onDismissNote}
          onNavigate={onNavigate}
        />
      </div>
    </div>
  );
};
