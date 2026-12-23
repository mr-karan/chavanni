import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { HoldingDetailSummary } from "../../holdings/HoldingDetailSummary";
import { ReconcilePage } from "../../../pages/ReconcilePage";
import { InboxReviewTab } from "../InboxReviewTab";

const ISO_DAY = [2026, 12, 23].join("-");
const ISO_TS = `${ISO_DAY}T10:00:00+00:00`;

describe("Corporate actions UI surfaces", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders Needs details, Inferred from prices, and per-option warnings in InboxReviewTab", async () => {
    const items = [
      {
        id: 101,
        kind: "change_set",
        change_set_kind: "corporate_action",
        state: "pending",
        producer: "builtin:corporate_actions",
        producer_label: "Built-in corporate-action proposer",
        title: "Reliance: Demerger needs details",
        summary: "Needs details",
        source_count: 1,
        transcribed_by_agent: false,
        out_of_scope_pan: false,
        option_count: 1,
        inferred_from_prices: false,
        needs_details: true,
        proposal_warnings: [],
        target_instrument_id: 42,
        applied_result: null,
        error: null,
        created_at: ISO_TS,
        updated_at: ISO_TS,
        resolved_at: null,
      },
      {
        id: 102,
        kind: "change_set",
        change_set_kind: "corporate_action",
        state: "pending",
        producer: "builtin:corporate_actions",
        producer_label: "Built-in corporate-action proposer",
        title: "BSE Co: Split 2:1 or Bonus 1:1",
        summary: "1 operation (2 options)",
        source_count: 1,
        transcribed_by_agent: false,
        out_of_scope_pan: false,
        option_count: 2,
        inferred_from_prices: true,
        needs_details: false,
        proposal_warnings: ["Split option warning only"],
        target_instrument_id: 43,
        applied_result: null,
        error: null,
        created_at: ISO_TS,
        updated_at: ISO_TS,
        resolved_at: null,
      },
    ];

    const detailById: Record<number, unknown> = {
      101: {
        ...items[0],
        sources: [],
        owner_choices: {},
        preview_revision: "rev-101",
        evidence: [],
        options: [
          {
            id: "option-1",
            label: "Demerger notice",
            operations: [
              {
                op: "corporate_action_notice",
                notice_kind: "DEMERGER",
                purpose_text: "DEMERGER OF NEWCO",
                guidance: "Enter exact cost split from circular.",
              },
            ],
            evidence: [],
            inferred_from_prices: false,
            warnings: [],
          },
        ],
      },
      102: {
        ...items[1],
        sources: [],
        owner_choices: { selected_option_id: "split" },
        preview_revision: "rev-102",
        evidence: [],
        options: [
          {
            id: "split",
            label: "Split (2:1) — Inferred from prices",
            operations: [{ op: "corporate_action", action_kind: "SPLIT" }],
            evidence: [],
            inferred_from_prices: true,
            warnings: ["Split option warning only"],
          },
          {
            id: "bonus",
            label: "Bonus (1 for 1) — Inferred from prices",
            operations: [{ op: "corporate_action", action_kind: "BONUS" }],
            evidence: [],
            inferred_from_prices: true,
            warnings: [],
          },
        ],
      },
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/review-items?state=all")) {
          return new Response(
            JSON.stringify({ items, pending_count: 2, review_queue_version: "v1" }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url.endsWith("/api/review-items/101")) {
          return new Response(JSON.stringify(detailById[101]), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.endsWith("/api/review-items/101/preview")) {
          return new Response(
            JSON.stringify({
              item_id: 101,
              kind: "change_set",
              state: "pending",
              preview_revision: "rev-101",
              owner_choices: {},
              change_set_preview: {
                as_of: ISO_DAY,
                can_apply: false,
                needs_details: true,
                target_instrument_id: 42,
                blocking_errors: [],
                warnings: [],
                operations: [],
                account_impacts: [],
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        if (url.endsWith("/api/review-items/102")) {
          return new Response(JSON.stringify(detailById[102]), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.endsWith("/api/review-items/102/preview")) {
          return new Response(
            JSON.stringify({
              item_id: 102,
              kind: "change_set",
              state: "pending",
              preview_revision: "rev-102",
              owner_choices: { selected_option_id: "split" },
              change_set_preview: {
                as_of: ISO_DAY,
                can_apply: true,
                needs_details: false,
                blocking_errors: [],
                warnings: [],
                operations: [],
                account_impacts: [],
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          );
        }
        return new Response("{}", { status: 404 });
      })
    );

    render(<InboxReviewTab pans={[]} privacy={false} />);

    // Item 101 (Needs details): hides Approve, shows Dismiss and Open holding link.
    await waitFor(() => {
      expect(screen.getByText("DEMERGER OF NEWCO")).toBeTruthy();
    });
    expect(screen.queryByRole("button", { name: /^Approve$/i })).toBeNull();
    expect(screen.getByRole("button", { name: /^Dismiss$/i })).toBeTruthy();
    const openLink = screen.getByRole("link", { name: /Open holding/i });
    expect(openLink.getAttribute("href")).toBe("/holdings?instrument=42");

    // Switch to Item 102 (Inferred from prices, 2 options): shows Neither / Dismiss and per-option warning.
    fireEvent.click(screen.getByText("BSE Co: Split 2:1 or Bonus 1:1"));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Neither \/ Dismiss/i })).toBeTruthy();
    });
    expect(screen.getByText("Split option warning only")).toBeTruthy();

    // Selecting Bonus option (which has no warnings) hides the Split option's warning!
    const radios = screen.getAllByRole("radio");
    fireEvent.click(radios[1]);
    await waitFor(() => {
      expect(screen.queryByText("Split option warning only")).toBeNull();
    });
  });

  it("renders read-only corporate_action_hint in ReconcilePage and HoldingDetailSummary", () => {
    const hint =
      "Statement units are 5× ledger units (100 vs 20) — matches a 5:1 split or 4:1 bonus. Check Corporate Actions on this holding.";

    render(
      <ReconcilePage
        rows={[
          {
            account_id: 1,
            account_label: "Zerodha",
            owner_pan: "ABCDE1234F",
            instrument_id: 7,
            instrument_name: "Acme Ltd",
            isin: "INE002A01018",
            as_of: ISO_DAY,
            source_kind: "cdsl_dpc9",
            reported_units: "100.0000",
            computed_units: "20.0000",
            diff_units: "80.0000",
            reported_value: "100000.00",
            status: "mismatch",
            scope: "account",
            breakdown: [],
            note: "",
            transcribed_by_agent: false,
            corporate_action_hint: hint,
            quality: {
              state: "incomplete",
              badge: "Check",
              reasons: [],
              summary: "",
              actions: [],
            },
          } as never,
        ]}
        privacy={false}
        onFixOpeningLot={() => {}}
      />
    );
    expect(screen.getByText(hint)).toBeTruthy();

    render(
      <HoldingDetailSummary
        detail={
          {
            holding: {
              instrument_id: 7,
              name: "Acme Ltd",
              kind: "equity",
              market_value: "20000.00",
              unrealized_gain: "0.00",
              unrealized_gain_pct: "0.00",
              cost_basis: "20000.00",
              xirr_pct: null,
              xirr_annualised: false,
              xirr_note: null,
              quality_note: null,
              quality: { state: "exact", badge: null, reasons: [], summary: "", actions: [] },
              unmatched_sales: [],
            },
            pending_bonus: [],
            reconcile_corporate_action_hint: hint,
          } as never
        }
        privacy={false}
        isSoldOut={false}
        unmatchedSales={[]}
        fmvMissingDetail={false}
        taxClassRef={React.createRef()}
        fmvRef={React.createRef()}
        fmvEditSignal={0}
        onSgbDetailsChanged={async () => {}}
        onTaxClassChanged={async () => {}}
        onFmvChanged={async () => {}}
        onQuickAddTransaction={() => {}}
      />
    );
    expect(screen.getAllByText(hint).length).toBeGreaterThanOrEqual(2);
  });
});
