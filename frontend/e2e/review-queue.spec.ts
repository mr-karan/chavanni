import type { Page } from "@playwright/test";
import {
  disposeServer,
  expect,
  signInWithCreateSession,
  startServer,
  test,
  type AppServer,
} from "./fixtures";
import { addAxeFailures } from "./uiChecks";

let server: AppServer;

test.beforeAll(async () => {
  server = await startServer({ dataset: "one_pan" });
});

test.afterAll(async () => {
  if (!server) return;
  try {
    server.assertNoOutside("during the review queue browser test");
  } finally {
    await disposeServer(server);
  }
});

async function mcpCall(
  baseUrl: string,
  token: string,
  name: string,
  argumentsObj: Record<string, unknown>
): Promise<Record<string, unknown>> {
  const res = await fetch(`${baseUrl}/mcp/`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
    },
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: { name, arguments: argumentsObj },
    }),
  });
  expect(res.status).toBe(200);
  const body = (await res.json()) as {
    result: { isError?: boolean; structuredContent?: Record<string, unknown>; content?: Array<{ text: string }> };
  };
  expect(body.result.isError).toBeFalsy();
  return body.result.structuredContent ?? JSON.parse(body.result.content?.[0]?.text ?? "{}");
}

async function runAxeLightAndDark(page: Page, label: string): Promise<void> {
  const failures: string[] = [];
  await addAxeFailures(page, `${label} (light)`, failures);

  await page.evaluate(() => {
    document.documentElement.dataset.theme = "dark";
  });
  await addAxeFailures(page, `${label} (dark)`, failures);

  await page.evaluate(() => {
    document.documentElement.dataset.theme = "light";
  });
  expect(failures).toEqual([]);
}

test("agent submits statement & corporate action via MCP, owner reviews, approves, undoes, and manages tokens", async ({
  page,
}) => {
  await signInWithCreateSession(server, page.context());
  await page.goto(`${server.url}/#settings?tab=mcp`);

  // 1) Create an AI agent token in Settings -> Connected apps & AI
  await expect(page.getByRole("button", { name: "Connected apps & AI" })).toBeVisible();
  await page.getByPlaceholder(/Client name/i).fill("E2E AI Agent");
  await page.getByLabel(/AI agent/).check();
  await page.getByRole("button", { name: "Create token" }).click();
  const tokenBox = page.locator("div.font-mono-code.select-all");
  await expect(tokenBox).toBeVisible();
  const rawToken = (await tokenBox.innerText()).trim();
  expect(rawToken).toMatch(/^chv_/);

  // 2) Submit a statement-v1 with closing snapshot via HTTP MCP
  const receipt = await mcpCall(server.url, rawToken, "submit_statement", {
    title: "E2E Agent PPFAS",
    retry_key: "e2e-stmt-1",
    statement: {
      format: "statement-v1",
      events: [
        {
          account: "E2E-CUSTOM-1",
          institution: "Vault",
          kind: "custom",
          name: "E2E Custom Asset",
          event_type: "BUY",
          trade_date: "2024-06-15",
          quantity: "100",
          price: "75.00",
          amount: "7500.00",
        },
      ],
      snapshots: [
        {
          account: "E2E-CUSTOM-1",
          institution: "Vault",
          kind: "custom",
          name: "E2E Custom Asset",
          as_of: "2024-06-30",
          reported_units: "100",
          reported_value: "7600.00",
        },
      ],
    },
  });
  expect(receipt.state).toBe("queued");

  // 3) Open Inbox -> defaults to To review (1) AND left-rail Inbox badge shows 1 item to review
  await page.goto(`${server.url}/#inbox`);
  await expect(page.getByRole("heading", { name: "Inbox" })).toBeVisible();
  await expect(page.getByRole("button", { name: /To review \(1\)/ })).toBeVisible();
  const inboxNavBtn = page
    .getByRole("navigation", { name: "Primary" })
    .getByRole("button", { name: /Inbox/ });
  await expect(inboxNavBtn).toHaveAttribute("title", /1 item to review/);
  await expect(page.getByText("E2E Agent PPFAS").first()).toBeVisible();
  await expect(page.getByText("Transcribed by an agent")).toBeVisible();

  await runAxeLightAndDark(page, "Inbox To review");

  // Confirm account owner PAN if requested, then approve the statement
  const panSelect = page.getByLabel(/PAN for /);
  if (await panSelect.isVisible()) {
    await panSelect.selectOption({ index: 1 });
  }
  const approveBtn = page.getByRole("button", { name: "Approve" });
  await expect(approveBtn).toBeEnabled();
  await approveBtn.click();
  await expect(page.getByRole("status").filter({ hasText: /Approved/ })).toBeVisible();
  await expect(inboxNavBtn).not.toHaveAttribute("title", /to review/);

  // Check History shows Transcribed by an agent badge
  await page.getByRole("button", { name: /^History \(/ }).click();
  await expect(page.getByText("Transcribed by an agent")).toBeVisible();

  // Check Reconcile shows Transcribed by an agent badge
  await page.goto(`${server.url}/#reconcile`);
  await expect(page.getByText("Transcribed by an agent")).toBeVisible();

  // Legacy #inbox?tab=jobs AND cold-load /inbox?tab=jobs redirect cleanly to Settings -> Sync & Backups and survive reload
  await page.goto(`${server.url}/#inbox?tab=jobs`);
  await expect(page.getByRole("heading", { name: "Settings" })).toBeVisible();
  await expect(page).toHaveURL(/#settings\?tab=system/);

  await page.goto(`${server.url}/inbox?tab=jobs&job=sync-mf-portfolios`);
  await expect(page.getByRole("heading", { name: "Settings" })).toBeVisible();
  await expect(page).toHaveURL(/#settings\?tab=system&job=sync-mf-portfolios/);
  await page.reload();
  await expect(page).toHaveURL(/#settings\?tab=system&job=sync-mf-portfolios/);

  // Switching to Connected apps & AI clears job= and persists #settings?tab=mcp across reload
  await page.getByRole("button", { name: "Connected apps & AI" }).click();
  await expect(page).toHaveURL(/#settings\?tab=mcp$/);
  await page.reload();
  await expect(page).toHaveURL(/#settings\?tab=mcp$/);

  await page.getByRole("button", { name: "Pause" }).first().click();
  await expect(page.getByText("Paused", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Resume" }).first().click();
  await expect(page.getByText("Active", { exact: true })).toBeVisible();

  // 4) Bulk transaction edits & deletions via MCP -> Review in Inbox -> untick -> approve -> undo
  const eventsRes = await mcpCall(server.url, rawToken, "list_events", { limit: 20 });
  const eventsList = (Array.isArray(eventsRes) ? eventsRes : (eventsRes.result as Array<Record<string, unknown>>)) ?? [];
  const buyEvents = eventsList.filter((e) => e.event_type === "BUY");
  expect(buyEvents.length).toBeGreaterThanOrEqual(2);
  const ev1 = buyEvents[0];
  const ev2 = buyEvents[1];

  const bulkReceipt = await mcpCall(server.url, rawToken, "propose_transaction_changes", {
    title: "E2E Bulk Fee Fix",
    retry_key: "e2e-bulk-1",
    changes: [
      {
        op: "transaction_edit",
        event_id: ev1.id,
        expected: {
          event_type: ev1.event_type,
          trade_date: ev1.trade_date,
          quantity: ev1.exact_quantity,
          price: ev1.exact_price,
          amount: ev1.exact_amount,
          fees: ev1.exact_fees,
        },
        changes: { fees: "19.50" },
        reason: "Add contract note brokerage",
      },
      {
        op: "transaction_edit",
        event_id: ev2.id,
        expected: {
          event_type: ev2.event_type,
          trade_date: ev2.trade_date,
          quantity: ev2.exact_quantity,
          price: ev2.exact_price,
          amount: ev2.exact_amount,
          fees: ev2.exact_fees,
        },
        changes: { fees: "15.00" },
        reason: "Add contract note brokerage",
      },
    ],
  });
  expect(bulkReceipt.state).toBe("queued");

  await page.goto(`${server.url}/#inbox`);
  await expect(page.getByText("E2E Bulk Fee Fix").first()).toBeVisible();
  await expect(page.getByText("Proposed edits (2)")).toBeVisible();
  await runAxeLightAndDark(page, "Inbox Bulk Transaction Review");

  // Untick second row, approve first row, then undo cleanly
  await page.getByLabel(`Include edit for transaction #${ev2.id}`).uncheck();
  await expect(page.getByText("Skipped")).toBeVisible();
  await page.getByRole("button", { name: "Approve" }).click();
  await expect(page.getByRole("status").filter({ hasText: /Approved/ })).toBeVisible();
  await expect(page.getByText(/Edited 1 · Deleted 0 · Skipped 1/)).toBeVisible();

  await page.getByRole("button", { name: "Undo" }).click();
  await expect(page.getByRole("status").filter({ hasText: /Undid/ })).toBeVisible();
});
