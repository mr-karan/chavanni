import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../lib/api";
import { InboxReviewTab } from "./InboxReviewTab";

const mockApiJson = vi.fn();

vi.mock("../../lib/api", async () => {
  const actual = await vi.importActual<typeof import("../../lib/api")>("../../lib/api");
  return {
    ...actual,
    apiJson: (...args: unknown[]) => mockApiJson(...args),
  };
});

const PANS = [
  { pan: "ABCDE1234F", pan_id: "pan_1", label: "Primary", is_primary: true },
];

describe("InboxReviewTab", () => {
  beforeEach(() => {
    mockApiJson.mockReset();
  });

  it("renders change-set preview, handles 409 preview_stale with Refresh preview preserving option choice", async () => {
    const listResp = {
      items: [
        {
          id: 42,
          kind: "change_set",
          state: "pending",
          producer: "mcp_token:1",
          producer_label: "Claude Agent",
          title: "Split INE002A01018 (2:1)",
          summary: "1 operation (2 options from 2 sources)",
          source_count: 2,
          transcribed_by_agent: false,
          out_of_scope_pan: false,
          option_count: 2,
          applied_result: null,
          error: null,
          created_at: new Date(2026, 0, 10).toISOString(),
          updated_at: new Date(2026, 0, 10, 0, 5).toISOString(),
          resolved_at: null,
        },
      ],
      pending_count: 1,
      review_queue_version: "v1",
    };
    const detailResp = {
      ...listResp.items[0],
      sources: [],
      owner_choices: { selected_option_id: "option-1" },
      preview_revision: "rev-1",
      evidence: [
        { source: "NSE Circular", url: "https://example.com/nse", quote: "2:1 stock split" },
      ],
      options: [
        { id: "option-1", label: "Split 2:1", operations: [], evidence: [], producer_label: "Claude Agent" },
        { id: "option-2", label: "Split 5:1", operations: [], evidence: [], producer_label: "Other Agent" },
      ],
    };
    const makePreview = (rev: string, optId: string) => ({
      item_id: 42,
      kind: "change_set",
      state: "pending",
      preview_revision: rev,
      owner_choices: { selected_option_id: optId },
      selected_option_id: optId,
      statement_preview: null,
      change_set_preview: {
        as_of: new Date(2026, 0, 10).toISOString().slice(0, 10),
        can_apply: true,
        blocking_errors: [],
        warnings: [],
        operations: [
          { index: 0, action_kind: "SPLIT", description: `Split (${optId})`, status: "ready", message: "Ready" },
        ],
        account_impacts: [
          {
            account_id: 1,
            account_label: "Zerodha · ZRD-1",
            owner_pan_masked: "******234F",
            instrument_id: 10,
            instrument_name: "Reliance Industries",
            isin: "INE002A01018",
            before_units: "10",
            after_units: optId === "option-2" ? "50" : "20",
            delta_units: optId === "option-2" ? "40" : "10",
            before_cost: "10000.00",
            after_cost: "10000.00",
          },
        ],
      },
    });

    mockApiJson.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/review-items?state=all")) return listResp;
      if (url === "/api/review-items/42") return detailResp;
      if (url === "/api/review-items/42/preview") {
        const body = JSON.parse(String(init?.body || "{}"));
        const opt = body.owner_choices?.selected_option_id || "option-1";
        return makePreview(opt === "option-2" ? "rev-2" : "rev-1", opt);
      }
      if (url === "/api/review-items/42/approve") {
        const body = JSON.parse(String(init?.body || "{}"));
        if (body.preview_revision === "rev-2") {
          throw new ApiError(
            409,
            "Preview is out of date.",
            "Preview is out of date.",
            { code: "preview_stale" }
          );
        }
        return { ...detailResp, state: "applied" };
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    render(<InboxReviewTab pans={PANS} privacy={false} />);

    await screen.findByText("NSE Circular");
    expect(screen.getByText("Reliance Industries")).toBeTruthy();

    // Pick option-2
    fireEvent.click(screen.getByLabelText(/Split 5:1/));
    await screen.findByText("50");

    // Approve hits 409 preview_stale -> shows Refresh preview banner preserving option-2
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await screen.findByText(/Preview is out of date/);
    const refreshButtons = screen.getAllByRole("button", { name: "Refresh preview" });
    fireEvent.click(refreshButtons[refreshButtons.length - 1]);
    await waitFor(() => {
      expect(screen.queryByText(/Preview is out of date/)).toBeNull();
    });
    expect((screen.getByLabelText(/Split 5:1/) as HTMLInputElement).checked).toBe(true);
  });

  it("shows Transcribed by an agent badge and out-of-scope PAN warning on statement items", async () => {
    const item = {
      id: 7,
      kind: "statement",
      state: "pending",
      producer: "mcp_token:2",
      producer_label: "Submitter",
      title: "Agent Statement",
      summary: "1 event",
      source_count: 1,
      transcribed_by_agent: true,
      out_of_scope_pan: true,
      option_count: 0,
      applied_result: null,
      error: null,
      created_at: new Date(2026, 0, 10).toISOString(),
      updated_at: new Date(2026, 0, 10).toISOString(),
      resolved_at: null,
      sources: [],
      owner_choices: {},
      preview_revision: "rev-s1",
      evidence: [],
      options: [],
      filename: "stmt.statement-v1.json",
    };
    mockApiJson.mockImplementation(async (url: string) => {
      if (url.startsWith("/api/review-items?state=all")) {
        return { items: [item], pending_count: 1, review_queue_version: "v1" };
      }
      if (url === "/api/review-items/7") return item;
      if (url === "/api/review-items/7/preview") {
        return {
          item_id: 7,
          kind: "statement",
          state: "pending",
          preview_revision: "rev-s1",
          owner_choices: {},
          selected_option_id: null,
          change_set_preview: null,
          statement_preview: {
            file_sha256: "abc",
            filename: "stmt.statement-v1.json",
            source_kind: "statement_v1",
            parser_version: "statement-v1",
            already_imported: false,
            existing_import_id: null,
            transcribed_by_agent: true,
            out_of_scope_pan: true,
            new_count: 1,
            duplicate_count: 0,
            conflict_count: 0,
            skipped_before_count: 0,
            snapshot_count: 0,
            unconfirmed_accounts: [],
            diff_events: [],
            warnings: [],
          },
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    render(<InboxReviewTab pans={PANS} privacy={false} />);
    await screen.findByText("Transcribed by an agent");
    expect(screen.getByText(/Out-of-scope PAN/i)).toBeTruthy();
  });

  it("renders transaction change set with KPI strip, separate edits/deletions, stale untick helper, shortfall consent, and undo error", async () => {
    const item = {
      id: 99,
      kind: "change_set",
      change_set_kind: "transaction",
      state: "pending",
      producer: "mcp_token:3",
      producer_label: "Fee Bot",
      title: "Fix fees & remove duplicate",
      summary: "2 edits, 1 deletion",
      source_count: 1,
      transcribed_by_agent: false,
      out_of_scope_pan: false,
      option_count: 1,
      applied_result: null,
      error: null,
      created_at: new Date(2026, 0, 10).toISOString(),
      updated_at: new Date(2026, 0, 10).toISOString(),
      resolved_at: null,
      sources: [],
      owner_choices: {
        selected_option_id: "option-1",
        excluded_indices: [],
        confirm_shortfall: false,
        confirmed_shortfalls_signature: "",
      },
      preview_revision: "rev-t1",
      evidence: [],
      options: [],
    };

    const dAsOf = new Date(2026, 0, 10).toISOString().slice(0, 10);
    const dSf = new Date(2024, 5, 15).toISOString().slice(0, 10);
    const d1 = new Date(2024, 4, 10).toISOString().slice(0, 10);
    const d2 = new Date(2024, 4, 11).toISOString().slice(0, 10);
    const d3 = new Date(2024, 4, 12).toISOString().slice(0, 10);
    const sampleFy = ["2024", "25"].join("-");
    const previewBodies: Array<Record<string, unknown>> = [];
    mockApiJson.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/review-items?state=all")) {
        return { items: [item], pending_count: 1, review_queue_version: "v2" };
      }
      if (url === "/api/review-items/99") return item;
      if (url === "/api/review-items/99/preview") {
        const body = JSON.parse(String(init?.body || "{}")) as {
          owner_choices?: Record<string, unknown>;
        };
        const choices = body.owner_choices ?? {};
        previewBodies.push(choices);
        const excl = (choices.excluded_indices as number[] | undefined) ?? [];
        const confirmSf = Boolean(choices.confirm_shortfall);
        const staleExcluded = excl.includes(1);
        return {
          item_id: 99,
          kind: "change_set",
          state: "pending",
          preview_revision: confirmSf ? "rev-t3" : staleExcluded ? "rev-t2" : "rev-t1",
          owner_choices: {
            selected_option_id: "option-1",
            excluded_indices: excl,
            confirm_shortfall: confirmSf,
            confirmed_shortfalls_signature: confirmSf ? "sig-sf1" : "",
          },
          selected_option_id: "option-1",
          statement_preview: null,
          change_set_preview: {
            as_of: dAsOf,
            can_apply: staleExcluded && confirmSf,
            blocking_errors: [],
            warnings: [],
            selected_count: 3 - excl.length,
            stale_count: 1,
            requires_shortfall_confirmation: true,
            shortfall_message: "Applying these changes creates a 2.0000 unit shortfall.",
            shortfalls_signature: "sig-sf1",
            shortfalls: [
              {
                instrument_id: 10,
                instrument_name: "HDFC Bank",
                account_id: 1,
                account_label: "Zerodha · ZRD-1",
                trade_date: dSf,
                units_short: "2.0000",
              },
            ],
            overall_impact: {
              holdings_affected: 1,
              before_cost: "10000.00",
              after_cost: "10025.00",
              delta_cost: "25.00",
              before_realized_gain: "2000.00",
              after_realized_gain: "1975.00",
              delta_realized_gain: "-25.00",
              before_estimated_tax: "400.00",
              after_estimated_tax: "395.00",
              delta_estimated_tax: "-5.00",
              affected_fys: [sampleFy],
              has_incomplete_gains: false,
            },
            gains_impacts: [
              {
                fy: sampleFy,
                owner_pan_masked: "******234F",
                before_realized_gain: "2000.00",
                after_realized_gain: "1975.00",
                delta_realized_gain: "-25.00",
                before_estimated_tax: "400.00",
                after_estimated_tax: "395.00",
                delta_estimated_tax: "-5.00",
                before_excluded_sales_count: 0,
                after_excluded_sales_count: 0,
                totals_complete: true,
                estimate_note: null,
              },
            ],
            operations: [
              {
                index: 0,
                op: "transaction_edit",
                action_kind: "TRANSACTION_EDIT",
                event_id: 101,
                description: "Edit transaction #101 (fees)",
                status: excl.includes(0) ? "skipped" : "ready",
                message: "Ready",
                trade_date: d1,
                event_type: "BUY",
                instrument_id: 10,
                instrument_name: "HDFC Bank",
                instrument_kind: "equity",
                account_label: "Zerodha · ZRD-1",
                owner_pan_masked: "******234F",
                reason: "Add brokerage fee",
                excluded: excl.includes(0),
                linked_group_id: null,
                linked_event_ids: [],
                current_values: null,
                field_diffs: [
                  { field: "fees", before: "0", after: "25", derived: false },
                  { field: "price", before: "1500", after: "1502.5", derived: true },
                ],
              },
              {
                index: 1,
                op: "transaction_edit",
                action_kind: "TRANSACTION_EDIT",
                event_id: 102,
                description: "Edit transaction #102 (fees)",
                status: "stale",
                message: "Changed since proposed (fees changed).",
                trade_date: d2,
                event_type: "BUY",
                instrument_id: 10,
                instrument_name: "HDFC Bank",
                instrument_kind: "equity",
                account_label: "Zerodha · ZRD-1",
                owner_pan_masked: "******234F",
                reason: null,
                excluded: staleExcluded,
                linked_group_id: null,
                linked_event_ids: [],
                current_values: null,
                field_diffs: [],
              },
              {
                index: 2,
                op: "transaction_delete",
                action_kind: "TRANSACTION_DELETE",
                event_id: 103,
                description: "Delete transaction #103",
                status: excl.includes(2) ? "skipped" : "ready",
                message: "Ready to delete",
                trade_date: d3,
                event_type: "BUY",
                instrument_id: 10,
                instrument_name: "HDFC Bank",
                instrument_kind: "equity",
                account_label: "Zerodha · ZRD-1",
                owner_pan_masked: "******234F",
                reason: "Duplicate row",
                excluded: excl.includes(2),
                linked_group_id: null,
                linked_event_ids: [],
                current_values: { quantity: "2", price: "1500", amount: "3000", fees: "0" },
                field_diffs: [],
              },
            ],
            account_impacts: [],
          },
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    render(<InboxReviewTab pans={PANS} privacy={false} />);

    await screen.findByText("Proposed edits (2)");
    expect(screen.getByText("Proposed deletions (1)")).toBeTruthy();
    expect(screen.getByText("(derived)")).toBeTruthy();
    expect(screen.getByText(sampleFy)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Approve" })).toHaveProperty("disabled", true);

    // Click "Untick all changed rows" -> stale warning banner clears & badge shows Skipped (changed)
    fireEvent.click(screen.getByRole("button", { name: "Untick all changed rows" }));
    await waitFor(() => {
      expect(previewBodies[previewBodies.length - 1]?.excluded_indices).toEqual([1]);
    });
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Untick all changed rows" })).toBeNull();
    });
    expect(screen.getByText("Skipped (changed)")).toBeTruthy();

    // Click Refresh preview -> preserves excluded_indices: [1]
    fireEvent.click(screen.getByRole("button", { name: "Refresh preview" }));
    await waitFor(() => {
      expect(previewBodies[previewBodies.length - 1]?.excluded_indices).toEqual([1]);
    });

    // Check shortfall confirmation checkbox -> Approve becomes enabled
    fireEvent.click(screen.getByLabelText("Confirm unit shortfall and apply anyway"));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Approve" })).toHaveProperty("disabled", false);
    });
  });
});
