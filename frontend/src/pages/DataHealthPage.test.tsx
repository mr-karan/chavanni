import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { DataHealthPage } from "./DataHealthPage";

type DataHealthResponse = components["schemas"]["DataHealthResponse"];

describe("DataHealthPage", () => {
  it("renders token_expiring_soon warnings even when the ledger is empty", () => {
    const emptyWithTokenWarning: DataHealthResponse = {
      as_of: ["2026", "12", "23"].join("-"),
      scope: "Family",
      pan_id: null,
      bucket: "all",
      empty: true,
      summary: {
        holdings_count: 0,
        priced_holdings_count: 0,
        complete_holdings_count: 0,
        unpriced_count: 0,
        priced_value: null,
        complete_value: null,
        complete_pct: null,
        attention_count: 1,
        all_clear: false,
        checked: {
          holdings: 0,
          reconcile_rows: 0,
          sources: 0,
          feeds: 0,
          backup: false,
        },
      },
      items: [
        {
          key: "token_expiring_soon:1",
          category: "token",
          code: "token_expiring_soon",
          label: "Connected app token expiring soon",
          state: "incomplete",
          subject: "Email CAS",
          subject_kind: "token",
          count: 1,
          value: null,
          value_unknown: true,
          explanation: "Token 'Email CAS' is in use and expires in 10 days.",
          detail: "Expires 2027-01-02 IST (10d left)",
          link_path: "/settings?tab=mcp",
          link_label: "Open Connected apps & AI",
        },
      ],
      sources: [],
      feeds: [],
      backup: {
        last_good_date: null,
        file: null,
        kind: null,
        size_bytes: null,
        modified_at: null,
        limit_days: 7,
        age_days: null,
        stale: false,
        status: "missing",
        last_run_status: null,
        last_run_at: null,
        last_error: null,
      },
    };

    render(
      <DataHealthPage
        data={emptyWithTokenWarning}
        privacy={false}
        accounts={[]}
        onNavigate={vi.fn()}
      />
    );

    expect(screen.getByText("Nothing to check yet")).toBeTruthy();
    expect(screen.getByText("Connected app token expiring soon")).toBeTruthy();
    expect(screen.getByText("Email CAS")).toBeTruthy();
  });
});
