// Chavanni Demo Plugin: Asset Drift (TypeScript / AssemblyScript -> wasm32-wasip1)
//
// Uses exact integer paise (1 INR = 100 paise) and basis-point (1% = 100 bps, 100% = 10,000 bps)
// arithmetic with zero floating-point drift. Hybrid, international, other, unknown, and unpriced
// holdings are reported separately and never guessed into equity/debt/gold.

import { JSON } from "assemblyscript-json/assembly";
import { readAllStdin, writeStdout } from "./wasi";

// Parse a decimal string into a scaled i64 (scale = 100 for paise or basis points) using
// half-up rounding on any extra fractional digits.
function parseScaledI64(raw: string, scaleDigits: i32): i64 {
  const s = raw.trim();
  if (s.length == 0) return 0;

  let neg = false;
  let i = 0;
  if (s.charCodeAt(0) == 45) {
    neg = true;
    i = 1;
  } else if (s.charCodeAt(0) == 43) {
    i = 1;
  }

  let whole: i64 = 0;
  let frac: i64 = 0;
  let fracCount: i32 = 0;
  let inFrac = false;
  let roundUp = false;

  for (; i < s.length; i++) {
    const ch = s.charCodeAt(i);
    if (ch == 46) {
      if (inFrac) break;
      inFrac = true;
      continue;
    }
    if (ch < 48 || ch > 57) break;
    const digit = i64(ch - 48);
    if (!inFrac) {
      // Guard against overflow beyond 1e15.
      if (whole < 900_000_000_000_000) {
        whole = whole * 10 + digit;
      }
    } else if (fracCount < scaleDigits) {
      frac = frac * 10 + digit;
      fracCount++;
    } else if (fracCount == scaleDigits) {
      if (digit >= 5) roundUp = true;
      fracCount++;
    }
  }

  while (fracCount < scaleDigits) {
    frac *= 10;
    fracCount++;
  }

  let scale: i64 = 1;
  for (let k = 0; k < scaleDigits; k++) scale *= 10;

  let val = whole * scale + frac;
  if (roundUp) val += 1;
  return neg ? -val : val;
}

function getStringField(obj: JSON.Obj, key: string, fallback: string): string {
  const v = obj.get(key);
  if (v == null || v.isNull) return fallback;
  if (v.isString) return (v as JSON.Str).valueOf();
  return fallback;
}

function getBoolField(obj: JSON.Obj, key: string, fallback: bool): bool {
  const v = obj.get(key);
  if (v == null || v.isNull) return fallback;
  if (v.isBool) return (v as JSON.Bool).valueOf();
  return fallback;
}

function formatTenths(tenths: i64, withSign: bool): string {
  const neg = tenths < 0;
  const absVal = neg ? -tenths : tenths;
  const whole = absVal / 10;
  const rem = absVal % 10;
  const sign = neg ? "-" : (withSign && absVal > 0 ? "+" : "");
  return sign + whole.toString() + "." + rem.toString();
}

function formatBpsAsPct(bps: i64): string {
  // Round bps (1/100 %) half-up to tenths (1/10 %).
  const neg = bps < 0;
  const absVal = neg ? -bps : bps;
  const tenths = (absVal + 5) / 10;
  return formatTenths(neg ? -tenths : tenths, false);
}

// Format paise as compact Indian Rupee display (e.g. "₹12,34,567").
function formatInrPaise(paise: i64): string {
  const neg = paise < 0;
  const absPaise = neg ? -paise : paise;
  const rupees = (absPaise + 50) / 100;
  const raw = rupees.toString();
  const n = raw.length;
  let formatted = "";
  if (n <= 3) {
    formatted = raw;
  } else {
    const last3 = raw.slice(n - 3);
    let rest = raw.slice(0, n - 3);
    let grouped = "";
    while (rest.length > 2) {
      grouped = "," + rest.slice(rest.length - 2) + grouped;
      rest = rest.slice(0, rest.length - 2);
    }
    grouped = rest + grouped;
    formatted = grouped + "," + last3;
  }
  return (neg ? "-₹" : "₹") + formatted;
}

function jsonEscape(s: string): string {
  let out = "\"";
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c == 34) out += "\\\"";
    else if (c == 92) out += "\\\\";
    else if (c == 10) out += "\\n";
    else if (c == 13) out += "\\r";
    else if (c == 9) out += "\\t";
    else out += s.charAt(i);
  }
  return out + "\"";
}

// Compute current tenths-of-percent (half-up) safely avoiding i64 overflow.
function computeCurrentTenths(partPaise: i64, denomPaise: i64): i64 {
  if (denomPaise <= 0 || partPaise <= 0) return 0;
  let p = partPaise;
  let d = denomPaise;
  // Keep p * 1000 < i64.MAX (~9.2e18).
  while (d > 9_000_000_000_000) {
    p = (p + 50) / 100;
    d = (d + 50) / 100;
  }
  if (d <= 0) return 0;
  return (p * 1000 + d / 2) / d;
}

// Compute signed delta tenths = round_half_away_from_zero(part/denom * 1000 - targetBps / 10).
function computeDeltaTenths(partPaise: i64, denomPaise: i64, targetBps: i64): i64 {
  if (denomPaise <= 0) return -((targetBps + 5) / 10);
  let p = partPaise;
  let d = denomPaise;
  while (d > 800_000_000_000_000) {
    p = (p + 50) / 100;
    d = (d + 50) / 100;
  }
  if (d <= 0) return 0;
  // Exact numerator in units of 1/10000: diff = p * 10000 - targetBps * d
  const diff = p * 10000 - targetBps * d;
  const neg = diff < 0;
  const absDiff = neg ? -diff : diff;
  const scaleDenom = d * 10;
  const tenths = (absDiff + scaleDenom / 2) / scaleDenom;
  return neg ? -tenths : tenths;
}

// Exact unrounded check: |part/denom - targetBps/10000| >= thresholdBps/10000.
function exceedsThresholdExact(
  partPaise: i64,
  denomPaise: i64,
  targetBps: i64,
  thresholdBps: i64
): bool {
  if (denomPaise <= 0) return false;
  let p = partPaise;
  let d = denomPaise;
  while (d > 800_000_000_000_000) {
    p = (p + 50) / 100;
    d = (d + 50) / 100;
  }
  if (d <= 0) return false;
  const diff = p * 10000 - targetBps * d;
  const absDiff = diff < 0 ? -diff : diff;
  return absDiff >= thresholdBps * d;
}

function buildBarJson(
  label: string,
  partPaise: i64,
  denomPaise: i64,
  targetBps: i64,
  thresholdBps: i64
): string {
  const curTenths = computeCurrentTenths(partPaise, denomPaise);
  const deltaTenths = computeDeltaTenths(partPaise, denomPaise, targetBps);
  const over = exceedsThresholdExact(partPaise, denomPaise, targetBps, thresholdBps);
  const tone = over ? "warning" : "positive";

  return (
    "{" +
    "\"label\":" + jsonEscape(label) + "," +
    "\"current_pct\":" + jsonEscape(formatTenths(curTenths, false)) + "," +
    "\"target_pct\":" + jsonEscape(formatBpsAsPct(targetBps)) + "," +
    "\"delta_pct\":" + jsonEscape(formatTenths(deltaTenths, false)) + "," +
    "\"value_display\":" + jsonEscape(formatInrPaise(partPaise)) + "," +
    "\"tone\":" + jsonEscape(tone) +
    "}"
  );
}

function main(): void {
  const rawInput = readAllStdin();
  const root = JSON.parse(rawInput) as JSON.Obj;
  const runDate = getStringField(root, "run_date", "2026-01-01");

  const settings = root.getObj("settings");
  const targetEqBps = settings != null ? parseScaledI64(getStringField(settings, "target_equity_pct", "60"), 2) : 6000;
  const targetDebtBps = settings != null ? parseScaledI64(getStringField(settings, "target_debt_pct", "30"), 2) : 3000;
  const targetGoldBps = settings != null ? parseScaledI64(getStringField(settings, "target_gold_pct", "10"), 2) : 1000;
  const thresholdBps = settings != null ? parseScaledI64(getStringField(settings, "drift_alert_threshold_pct", "5"), 2) : 500;

  const views = root.getObj("views");
  const holdingsView = views != null ? views.getObj("holdings") : null;
  const itemsArr = holdingsView != null ? holdingsView.getArr("items") : null;

  let eqPaise: i64 = 0;
  let debtPaise: i64 = 0;
  let goldPaise: i64 = 0;
  let hybridPaise: i64 = 0;
  let intlPaise: i64 = 0;
  let otherPaise: i64 = 0;
  let unknownPaise: i64 = 0;

  let eqCount: i32 = 0;
  let debtCount: i32 = 0;
  let goldCount: i32 = 0;
  let hybridCount: i32 = 0;
  let intlCount: i32 = 0;
  let otherCount: i32 = 0;
  let unknownCount: i32 = 0;
  let unpricedCount: i32 = 0;

  if (itemsArr != null) {
    const list = itemsArr.valueOf();
    for (let i = 0; i < list.length; i++) {
      const entry = list[i];
      if (!entry.isObj) continue;
      const item = entry as JSON.Obj;
      const isPriced = getBoolField(item, "is_priced", false);
      const mvRaw = getStringField(item, "market_value", "");
      if (!isPriced || mvRaw.length == 0) {
        unpricedCount++;
        continue;
      }
      const paise = parseScaledI64(mvRaw, 2);
      const ac = getStringField(item, "asset_class", "unknown");
      if (ac == "equity") {
        eqPaise += paise;
        eqCount++;
      } else if (ac == "debt") {
        debtPaise += paise;
        debtCount++;
      } else if (ac == "gold") {
        goldPaise += paise;
        goldCount++;
      } else if (ac == "hybrid") {
        hybridPaise += paise;
        hybridCount++;
      } else if (ac == "international") {
        intlPaise += paise;
        intlCount++;
      } else if (ac == "other") {
        otherPaise += paise;
        otherCount++;
      } else {
        unknownPaise += paise;
        unknownCount++;
      }
    }
  }

  const corePaise = eqPaise + debtPaise + goldPaise;
  const targetSumBps = targetEqBps + targetDebtBps + targetGoldBps;
  const validTargetSum = targetSumBps == 10000;

  const callouts = new Array<string>();
  const alerts = new Array<string>();
  const logs = new Array<string>();
  logs.push(
    "Classified holdings: core=" +
      (eqCount + debtCount + goldCount).toString() +
      ", hybrid=" + hybridCount.toString() +
      ", intl=" + intlCount.toString() +
      ", other=" + otherCount.toString() +
      ", unknown=" + unknownCount.toString() +
      ", unpriced=" + unpricedCount.toString()
  );

  if (!validTargetSum) {
    callouts.push(
      "{" +
        "\"title\":\"Target percentages do not sum to 100%\"," +
        "\"body\":" +
        jsonEscape(
          "Current targets add up to " +
            formatBpsAsPct(targetSumBps) +
            "%. Update targets in Settings → Extensions to total 100%."
        ) +
        ",\"tone\":\"warning\"}"
    );
  }

  // Build separate Hybrid / International / Other / Unknown / Unpriced summary rows & callout.
  const exclParts = new Array<string>();
  const exclRows = new Array<string>();
  if (hybridCount > 0) {
    exclParts.push("Hybrid: " + hybridCount.toString() + " (" + formatInrPaise(hybridPaise) + ")");
    exclRows.push("[\"Hybrid\"," + jsonEscape(hybridCount.toString()) + "," + jsonEscape(formatInrPaise(hybridPaise)) + "]");
  }
  if (intlCount > 0) {
    exclParts.push("International: " + intlCount.toString() + " (" + formatInrPaise(intlPaise) + ")");
    exclRows.push("[\"International\"," + jsonEscape(intlCount.toString()) + "," + jsonEscape(formatInrPaise(intlPaise)) + "]");
  }
  if (otherCount > 0) {
    exclParts.push("Other: " + otherCount.toString() + " (" + formatInrPaise(otherPaise) + ")");
    exclRows.push("[\"Other\"," + jsonEscape(otherCount.toString()) + "," + jsonEscape(formatInrPaise(otherPaise)) + "]");
  }
  if (unknownCount > 0) {
    exclParts.push("Unknown class: " + unknownCount.toString() + " (" + formatInrPaise(unknownPaise) + ")");
    exclRows.push("[\"Unknown class\"," + jsonEscape(unknownCount.toString()) + "," + jsonEscape(formatInrPaise(unknownPaise)) + "]");
  }
  if (unpricedCount > 0) {
    exclParts.push("Unpriced: " + unpricedCount.toString() + " (no latest price)");
    exclRows.push("[\"Unpriced\"," + jsonEscape(unpricedCount.toString()) + ",\"No price\"]");
  }

  if (exclParts.length > 0) {
    let body = "Kept separate from core drift targets (never guessed into equity or debt): " + exclParts.join("; ") + ".";
    if (unpricedCount > 0) {
      body += " Drift alerts are paused until all holdings have prices.";
    }
    callouts.push(
      "{" +
        "\"title\":\"Excluded from core drift targets\"," +
        "\"body\":" + jsonEscape(body) + "," +
        "\"tone\":" + jsonEscape(unpricedCount > 0 ? "warning" : "info") +
        "}"
    );
  }

  let cardJson = "";
  if (corePaise <= 0) {
    const emptyBody =
      unpricedCount > 0
        ? "All holdings are currently unpriced, or none belong to equity, debt, or gold yet."
        : "No priced equity, debt, or gold holdings yet. Import a statement or update prices to measure drift.";
    cardJson =
      "{" +
      "\"key\":\"asset_drift\"," +
      "\"title\":\"Asset drift\"," +
      "\"subtitle\":\"Core mix across priced equity, debt, and gold\"," +
      "\"badge\":{\"label\":\"No core holdings\",\"tone\":\"neutral\"}," +
      "\"callouts\":[" +
      (callouts.length > 0
        ? callouts.join(",")
        : "{\"title\":\"Waiting for priced core holdings\",\"body\":" + jsonEscape(emptyBody) + ",\"tone\":\"info\"}") +
      "]," +
      "\"footer\":" + jsonEscape("Targets: " + formatBpsAsPct(targetEqBps) + "% Eq / " + formatBpsAsPct(targetDebtBps) + "% Debt / " + formatBpsAsPct(targetGoldBps) + "% Gold") +
      "}";
  } else {
    const eqOver = exceedsThresholdExact(eqPaise, corePaise, targetEqBps, thresholdBps);
    const debtOver = exceedsThresholdExact(debtPaise, corePaise, targetDebtBps, thresholdBps);
    const goldOver = exceedsThresholdExact(goldPaise, corePaise, targetGoldBps, thresholdBps);
    const anyOver = eqOver || debtOver || goldOver;

    const eqDelta = computeDeltaTenths(eqPaise, corePaise, targetEqBps);
    const debtDelta = computeDeltaTenths(debtPaise, corePaise, targetDebtBps);
    const goldDelta = computeDeltaTenths(goldPaise, corePaise, targetGoldBps);

    // Compare exact unrounded |part * 10000 - targetBps * denom| so ties break on true drift, not rounded tenths.
    let sEq = eqPaise;
    let sDebt = debtPaise;
    let sGold = goldPaise;
    let sDenom = corePaise;
    while (sDenom > 800_000_000_000_000) {
      sEq = (sEq + 50) / 100;
      sDebt = (sDebt + 50) / 100;
      sGold = (sGold + 50) / 100;
      sDenom = (sDenom + 50) / 100;
    }
    const eqRaw = sEq * 10000 - targetEqBps * sDenom;
    const debtRaw = sDebt * 10000 - targetDebtBps * sDenom;
    const goldRaw = sGold * 10000 - targetGoldBps * sDenom;
    const absEq = eqRaw < 0 ? -eqRaw : eqRaw;
    const absDebt = debtRaw < 0 ? -debtRaw : debtRaw;
    const absGold = goldRaw < 0 ? -goldRaw : goldRaw;
    let maxLabel = "Equity";
    let maxDelta = eqDelta;
    let maxAbs = absEq;
    if (absDebt > maxAbs) {
      maxLabel = "Debt";
      maxDelta = debtDelta;
      maxAbs = absDebt;
    }
    if (absGold > maxAbs) {
      maxLabel = "Gold";
      maxDelta = goldDelta;
      maxAbs = absGold;
    }

    const badgeLabel = !validTargetSum
      ? "Check targets"
      : unpricedCount > 0
      ? "Partial prices"
      : anyOver
      ? "Rebalance check"
      : "On target";
    const badgeTone = !validTargetSum || unpricedCount > 0 || anyOver ? "warning" : "positive";

    const barsJson =
      "[" +
      buildBarJson("Equity", eqPaise, corePaise, targetEqBps, thresholdBps) + "," +
      buildBarJson("Debt", debtPaise, corePaise, targetDebtBps, thresholdBps) + "," +
      buildBarJson("Gold", goldPaise, corePaise, targetGoldBps, thresholdBps) +
      "]";

    const metricsJson =
      "[" +
      "{\"label\":\"Core priced total\",\"value\":" + jsonEscape(formatInrPaise(corePaise)) + ",\"subtext\":\"Equity + debt + gold\"}," +
      "{\"label\":\"Largest drift\",\"value\":" + jsonEscape(formatTenths(maxDelta, true) + " pp") + ",\"subtext\":" + jsonEscape(maxLabel + " vs target") + ",\"tone\":" + jsonEscape(anyOver ? "warning" : "positive") + "}" +
      "]";

    let tablePart = "";
    if (exclRows.length > 0) {
      tablePart =
        ",\"table\":{\"columns\":[\"Excluded bucket\",\"Holdings\",\"Priced value\"],\"rows\":[" +
        exclRows.join(",") +
        "]}";
    }

    let calloutPart = "";
    if (callouts.length > 0) {
      calloutPart = ",\"callouts\":[" + callouts.join(",") + "]";
    }

    cardJson =
      "{" +
      "\"key\":\"asset_drift\"," +
      "\"title\":\"Asset drift\"," +
      "\"subtitle\":" + jsonEscape("Core mix across " + formatInrPaise(corePaise) + " priced equity, debt, and gold") + "," +
      "\"badge\":{\"label\":" + jsonEscape(badgeLabel) + ",\"tone\":" + jsonEscape(badgeTone) + "}," +
      "\"metrics\":" + metricsJson + "," +
      "\"bars\":" + barsJson +
      tablePart +
      calloutPart +
      ",\"footer\":" + jsonEscape("Threshold: " + formatBpsAsPct(thresholdBps) + " pp · Calculated with exact integer basis-point math") +
      "}";

    // Emit drift alert ONLY when targets sum to 100%, valuation is complete, and drift >= threshold.
    if (validTargetSum && unpricedCount == 0 && anyOver) {
      const monthKey = runDate.length >= 7 ? runDate.slice(0, 7) : runDate;
      const alertBody =
        maxLabel +
        " drifted " +
        formatTenths(maxDelta, true) +
        " percentage points from its target (alert threshold: " +
        formatBpsAsPct(thresholdBps) +
        " pp). Core priced total: " +
        formatInrPaise(corePaise) +
        ".";
      alerts.push(
        "{" +
          "\"dedup_key\":" + jsonEscape("drift:" + monthKey) + "," +
          "\"severity\":\"warning\"," +
          "\"title\":" + jsonEscape("Asset mix drifted past " + formatBpsAsPct(thresholdBps) + "% threshold") + "," +
          "\"body\":" + jsonEscape(alertBody) + "," +
          "\"link_path\":\"/overview\"" +
          "}"
      );
    }
  }

  const logsJson = logs.map<string>((l) => jsonEscape(l)).join(",");
  const output =
    "{" +
    "\"schema_version\":1," +
    "\"cards\":[" + cardJson + "]," +
    "\"alerts\":[" + alerts.join(",") + "]," +
    "\"proposals\":[]," +
    "\"logs\":[" + logsJson + "]" +
    "}";
  writeStdout(output);
}

main();
