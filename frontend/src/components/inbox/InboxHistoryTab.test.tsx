import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../../lib/api";
import type { InboxImportState } from "../../hooks/useInboxImport";
import { InboxHistoryTab } from "./InboxHistoryTab";

const imports = [
  {
    id: 7,
    filename: "statement.csv",
    source_kind: "zerodha_tradebook",
    parser_version: "zerodha-v2",
    imported_at: new Date(2026, 0, 5).toISOString(),
    status: "committed",
    event_count: 2,
    transcribed_by_agent: false,
    auto_applied: false,
    producer_label: null,
  },
];

function state(overrides: Partial<InboxImportState> = {}): InboxImportState {
  return {
    error: null,
    setError: () => {},
    confirmReverseId: null,
    setConfirmReverseId: () => {},
    undoResult: null,
    setUndoResult: () => {},
    startReread: vi.fn().mockResolvedValue({
      preview_token: "t",
      filename: "statement.csv",
    }),
    ...overrides,
  } as unknown as InboxImportState;
}

describe("InboxHistoryTab", () => {
  it("shows what an undo did and that accounts and instruments stay", async () => {
    const onReverseImport = vi.fn().mockResolvedValue({
      reversed_events: 3,
      restored_events: 1,
      decisions: [
        {
          import_file_id: 7,
          filename: "statement.csv",
          instrument: "Reliance Industries",
          kind: "units_added",
          what_was_done: "Added 5 units with cost unknown.",
          if_wrong: "Edit or delete the row in Holdings → Ledger events.",
        },
      ],
    });
    let current = state({ confirmReverseId: 7 });
    const { rerender } = render(
      <InboxHistoryTab s={current} imports={imports} onReverseImport={onReverseImport} />
    );
    fireEvent.click(screen.getAllByRole("button", { name: "Reverse import" })[0]);
    await waitFor(() => expect(onReverseImport).toHaveBeenCalledWith(7));
    const result = await onReverseImport.mock.results[0].value;
    current = state({ undoResult: result });
    rerender(
      <InboxHistoryTab s={current} imports={imports} onReverseImport={onReverseImport} />
    );
    const status = screen.getByRole("status");
    expect(status.textContent).toContain("3 events reversed");
    expect(status.textContent).toContain("1 event restored");
    expect(status.textContent).toContain("Added 5 units with cost unknown.");
    expect(status.textContent).toContain("People, accounts and instruments");
    expect(status.textContent).toContain("stay");
  });

  it("offers Read this file again and asks for a locked PDF password", async () => {
    const passwordError = new ApiError(
      400,
      "Incorrect or missing CAS PDF password. Enter the password or save it in Settings.",
      "Incorrect or missing CAS PDF password. Enter the password or save it in Settings.",
      null
    );
    const startReread = vi
      .fn()
      .mockRejectedValueOnce(passwordError)
      .mockResolvedValueOnce({ preview_token: "t", filename: "statement.csv" });
    const onShowUpload = vi.fn();
    render(
      <InboxHistoryTab
        s={state({ startReread })}
        imports={imports}
        onReverseImport={vi.fn()}
        onShowUpload={onShowUpload}
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Read this file again" }));
    await waitFor(() => expect(startReread).toHaveBeenCalledWith(7, undefined));
    const input = await screen.findByLabelText("PDF password for statement.csv");
    fireEvent.change(input, { target: { value: "SECRET123" } });
    fireEvent.click(screen.getByRole("button", { name: "Read with password" }));
    await waitFor(() => expect(startReread).toHaveBeenCalledWith(7, "SECRET123"));
    await waitFor(() => expect(onShowUpload).toHaveBeenCalled());
  });

  it("says when the saved file is missing and does not open a preview", async () => {
    const missing = new ApiError(
      400,
      "The saved file for import #7 (statement.csv) is no longer in the imports folder.",
      "The saved file for import #7 (statement.csv) is no longer in the imports folder.",
      null
    );
    const startReread = vi.fn().mockRejectedValueOnce(missing);
    const setError = vi.fn();
    render(
      <InboxHistoryTab
        s={state({ startReread, setError })}
        imports={imports}
        onReverseImport={vi.fn()}
      />
    );
    fireEvent.click(screen.getByRole("button", { name: "Read this file again" }));
    await waitFor(() => expect(setError).toHaveBeenCalledWith(missing.message));
  });

  it("shows Auto-applied badge with producer label for auto-applied CAS imports", () => {
    render(
      <InboxHistoryTab
        s={state()}
        imports={[
          {
            ...imports[0],
            id: 9,
            filename: "cams_cas.pdf",
            source_kind: "cas_cams",
            auto_applied: true,
            producer_label: "Email CAS",
          },
        ]}
        onReverseImport={vi.fn()}
      />
    );
    expect(screen.getByText("Auto-applied · Email CAS")).toBeTruthy();
  });
});
