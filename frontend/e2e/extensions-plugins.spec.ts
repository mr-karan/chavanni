import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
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
  server = await startServer({ dataset: "demo" });
});

test.afterAll(async () => {
  if (!server) return;
  try {
    server.assertNoOutside("during the WASM plugins E2E test");
  } finally {
    await disposeServer(server);
  }
});

async function openSignedIn(page: Page, targetPath: string): Promise<void> {
  await signInWithCreateSession(server, page.context());
  await page.goto(`${server.url}${targetPath}`);
}

function buildUnverifiedPluginZip(): Buffer {
  // Re-package bundled goal_projection.wasm under a custom ID so the ZIP is a real valid WASM plugin.
  const repoRoot = path.resolve(process.cwd(), "..");
  const wasmPath = path.join(
    repoRoot,
    "src/chavanni/core/extensions/bundled/goal_projection/plugin.wasm"
  );
  const b64 = execFileSync(
    "python3",
    [
      "-c",
      `
import base64, io, sys, zipfile
manifest = '''schema_version = 1
id = "e2e_custom_goal"
name = "E2E Custom Goal"
version = "1.0.0"
description = "Uploaded unverified plugin for E2E verification"
views = ["overview"]
outputs = ["cards"]
'''
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("manifest.toml", manifest)
    zf.writestr("plugin.wasm", open(sys.argv[1], "rb").read())
sys.stdout.write(base64.b64encode(buf.getvalue()).decode("ascii"))
`,
      wasmPath,
    ],
    { encoding: "utf-8" }
  );
  expect(fs.existsSync(wasmPath)).toBe(true);
  return Buffer.from(b64, "base64");
}

test("Settings Extensions: preview on sample, enable, Overview drift card, settings edit, kill switch, ZIP upload/remove, and axe light/dark", async ({
  page,
}) => {
  const axeFailures: string[] = [];

  await openSignedIn(page, "/settings?tab=extensions");
  await expect(page.getByRole("heading", { name: "Sandboxed WASM plugins" })).toBeVisible();
  await expect(page.getByTestId("plugin-row-asset_drift")).toBeVisible();
  await expect(page.getByTestId("plugin-row-goal_projection")).toBeVisible();

  // 1. Preview Asset drift on sample data BEFORE enabling.
  await page
    .getByTestId("plugin-row-asset_drift")
    .getByRole("button", { name: /Preview on sample data/ })
    .click();
  await expect(page.getByTestId("plugin-preview-output")).toBeVisible({ timeout: 15_000 });
  await page.getByRole("button", { name: "Close", exact: true }).click();

  // 2. Enable Asset drift via consent modal -> Enable & run now.
  await page
    .getByTestId("plugin-toggle-asset_drift")
    .getByRole("switch")
    .click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("button", { name: "Enable & run now" }).click();
  await expect(page.getByText(/Asset drift enabled and ran successfully/)).toBeVisible({
    timeout: 15_000,
  });

  // Axe check on Extensions tab (light mode).
  await addAxeFailures(page, "settings-extensions-light", axeFailures);

  // 3. Navigate to Overview and verify the drift card renders.
  await page.goto(`${server.url}/overview`);
  await expect(page.getByTestId("overview-plugin-cards")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("plugin-card-asset_drift")).toBeVisible();

  // Axe check on Overview with plugin card (light + dark).
  await addAxeFailures(page, "overview-plugin-card-light", axeFailures);
  await page.evaluate(() => {
    document.documentElement.dataset.theme = "dark";
  });
  await page.waitForTimeout(300);
  await addAxeFailures(page, "overview-plugin-card-dark", axeFailures);
  await page.evaluate(() => {
    document.documentElement.dataset.theme = "light";
  });

  // 4. Edit Asset drift settings (70/20/10) and save.
  await page.goto(`${server.url}/settings?tab=extensions`);
  await page
    .getByTestId("plugin-row-asset_drift")
    .getByRole("button", { name: /^Settings$/ })
    .click();
  await page.locator("#plugin-asset_drift-target_equity_pct").fill("70");
  await page.locator("#plugin-asset_drift-target_debt_pct").fill("20");
  await page.locator("#plugin-asset_drift-target_gold_pct").fill("10");
  await page
    .getByTestId("plugin-settings-asset_drift")
    .getByRole("button", { name: "Save settings" })
    .click();
  await expect(page.getByText(/Saved Asset drift settings/)).toBeVisible({ timeout: 15_000 });

  // 5. Global kill switch off -> Overview card immediately disappears.
  await page.getByTestId("plugins-global-toggle").getByRole("switch").click();
  await expect(page.getByTestId("plugins-global-off-banner")).toBeVisible();
  await page.goto(`${server.url}/overview`);
  await expect(page.getByTestId("overview-plugin-cards")).toHaveCount(0);

  // Turn global switch back on.
  await page.goto(`${server.url}/settings?tab=extensions`);
  await page.getByTestId("plugins-global-toggle").getByRole("switch").click();
  await expect(page.getByTestId("plugins-global-off-banner")).toHaveCount(0);

  // 6. Upload local .zip -> appears as Unverified and starts Off -> Remove it.
  const zipBuf = buildUnverifiedPluginZip();
  await page.getByTestId("plugin-zip-upload").setInputFiles({
    name: "e2e_custom_goal.zip",
    mimeType: "application/zip",
    buffer: zipBuf,
  });
  const customRow = page.getByTestId("plugin-row-e2e_custom_goal");
  await expect(customRow).toBeVisible({ timeout: 15_000 });
  await expect(customRow.getByText("Unverified", { exact: true })).toBeVisible();
  await expect(customRow.getByText("Off", { exact: true }).first()).toBeVisible();

  await customRow.getByRole("button", { name: /Remove/ }).click();
  await expect(customRow).toHaveCount(0);

  // Dark mode axe check on Settings -> Extensions.
  await page.evaluate(() => {
    document.documentElement.dataset.theme = "dark";
  });
  await page.waitForTimeout(300);
  await addAxeFailures(page, "settings-extensions-dark", axeFailures);
  await page.evaluate(() => {
    document.documentElement.dataset.theme = "light";
  });

  expect(axeFailures, axeFailures.join("\n")).toEqual([]);
});
