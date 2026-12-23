//! Chavanni Demo Plugin: Goal Projection (Rust -> wasm32-wasip1)
//!
//! Deterministic fixed-seed Monte Carlo goal projection in today's purchasing power (real INR),
//! with explicit assumptions, honest handling of empty vs all-unpriced vs partially-priced
//! portfolios, and a prominent estimate-only disclaimer.

use serde::{Deserialize, Serialize};
use std::io::{self, Read, Write};

const NUM_PATHS: usize = 600;
const DISCLAIMER: &str = "Estimate only — not financial advice. Simulated outcomes are hypothetical and exclude taxes, exit loads, and fund expenses.";

#[derive(Deserialize)]
struct PluginInput {
    #[allow(dead_code)]
    schema_version: u32,
    run_date: String,
    settings: Settings,
    views: Views,
}

#[derive(Deserialize)]
struct Settings {
    #[serde(default = "default_goal_name")]
    goal_name: String,
    #[serde(default = "default_target")]
    target_amount_inr: String,
    #[serde(default = "default_years")]
    years: i64,
    #[serde(default = "default_sip")]
    monthly_sip_inr: String,
    #[serde(default = "default_return")]
    expected_return_pct: String,
    #[serde(default = "default_vol")]
    volatility_pct: String,
    #[serde(default = "default_inflation")]
    inflation_pct: String,
}

fn default_goal_name() -> String {
    "Retirement corpus".to_string()
}
fn default_target() -> String {
    "20000000".to_string()
}
fn default_years() -> i64 {
    15
}
fn default_sip() -> String {
    "50000".to_string()
}
fn default_return() -> String {
    "10".to_string()
}
fn default_vol() -> String {
    "15".to_string()
}
fn default_inflation() -> String {
    "6".to_string()
}

#[derive(Deserialize)]
struct Views {
    overview: OverviewView,
}

#[derive(Deserialize)]
struct OverviewView {
    holdings_count: i64,
    priced_count: i64,
    unpriced_count: i64,
    total_market_value: Option<String>,
}

#[derive(Serialize)]
struct PluginOutput {
    schema_version: u32,
    cards: Vec<Card>,
    alerts: Vec<serde_json::Value>,
    proposals: Vec<serde_json::Value>,
    logs: Vec<String>,
}

#[derive(Serialize)]
struct Card {
    key: String,
    title: String,
    subtitle: String,
    badge: Badge,
    disclaimer: String,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    metrics: Vec<Metric>,
    #[serde(skip_serializing_if = "Option::is_none")]
    table: Option<CardTable>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    callouts: Vec<Callout>,
    footer: String,
}

#[derive(Serialize)]
struct Badge {
    label: String,
    tone: String,
}

#[derive(Serialize)]
struct Metric {
    label: String,
    value: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    subtext: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tone: Option<String>,
}

#[derive(Serialize)]
struct CardTable {
    columns: Vec<String>,
    rows: Vec<Vec<String>>,
}

#[derive(Serialize)]
struct Callout {
    title: String,
    body: String,
    tone: String,
}

/// Deterministic xoshiro256++ PRNG (no external crate needed).
struct Rng {
    s: [u64; 4],
}

impl Rng {
    fn from_seed(seed: u64) -> Self {
        let mut z = seed;
        let mut s = [0u64; 4];
        for slot in &mut s {
            z = z.wrapping_add(0x9e3779b97f4a7c15);
            let mut x = z;
            x = (x ^ (x >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
            x = (x ^ (x >> 27)).wrapping_mul(0x94d049bb133111eb);
            *slot = x ^ (x >> 31);
        }
        Self { s }
    }

    fn next_u64(&mut self) -> u64 {
        let res = self.s[0]
            .wrapping_add(self.s[3])
            .rotate_left(23)
            .wrapping_add(self.s[0]);
        let t = self.s[1] << 17;
        self.s[2] ^= self.s[0];
        self.s[3] ^= self.s[1];
        self.s[1] ^= self.s[2];
        self.s[0] ^= self.s[3];
        self.s[2] ^= t;
        self.s[3] = self.s[3].rotate_left(45);
        res
    }

    /// Uniform in (0, 1).
    fn next_open01(&mut self) -> f64 {
        let u = (self.next_u64() >> 11) as f64 * (1.0 / ((1u64 << 53) as f64));
        if u <= 1e-12 {
            1e-12
        } else {
            u
        }
    }

    fn next_normal(&mut self) -> f64 {
        let u1 = self.next_open01();
        let u2 = self.next_open01();
        (-2.0 * u1.ln()).sqrt() * (2.0 * std::f64::consts::PI * u2).cos()
    }
}

fn parse_f64(raw: &str, fallback: f64) -> f64 {
    let v = raw.trim().parse::<f64>().unwrap_or(fallback);
    if v.is_finite() && v >= 0.0 {
        v
    } else {
        fallback
    }
}

fn format_inr_compact(amount: f64) -> String {
    if !amount.is_finite() || amount <= 0.0 {
        return "₹0".to_string();
    }
    if amount >= 1e7 {
        return format!("₹{:.2} Cr", amount / 1e7);
    }
    if amount >= 1e5 {
        return format!("₹{:.2} L", amount / 1e5);
    }
    let rounded = amount.round() as i64;
    let raw = rounded.to_string();
    let n = raw.len();
    if n <= 3 {
        return format!("₹{}", raw);
    }
    let last3 = &raw[n - 3..];
    let mut rest = &raw[..n - 3];
    let mut parts = Vec::new();
    while rest.len() > 2 {
        parts.push(&rest[rest.len() - 2..]);
        rest = &rest[..rest.len() - 2];
    }
    if !rest.is_empty() {
        parts.push(rest);
    }
    parts.reverse();
    format!("₹{},{}", parts.join(","), last3)
}

fn percentile(sorted: &[f64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = ((sorted.len() - 1) as f64 * p).round() as usize;
    sorted[idx.min(sorted.len() - 1)]
}

fn main() {
    let mut raw = String::new();
    io::stdin().read_to_string(&mut raw).expect("stdin read");
    let input: PluginInput = serde_json::from_str(&raw).expect("valid plugin input");

    let goal_name = {
        let trimmed = input.settings.goal_name.trim();
        if trimmed.is_empty() {
            "Goal projection".to_string()
        } else {
            trimmed.chars().take(60).collect()
        }
    };
    let target_real = parse_f64(&input.settings.target_amount_inr, 20_000_000.0).max(1.0);
    let years = input.settings.years.clamp(1, 40) as usize;
    let monthly_sip = parse_f64(&input.settings.monthly_sip_inr, 50_000.0);
    let exp_ret = parse_f64(&input.settings.expected_return_pct, 10.0) / 100.0;
    let vol = parse_f64(&input.settings.volatility_pct, 15.0) / 100.0;
    let inflation = parse_f64(&input.settings.inflation_pct, 6.0) / 100.0;

    let ov = &input.views.overview;
    let is_empty_portfolio = ov.holdings_count == 0;
    let all_unpriced = ov.holdings_count > 0 && (ov.priced_count == 0 || ov.total_market_value.is_none());

    let starting_corpus: f64 = if all_unpriced {
        0.0
    } else if is_empty_portfolio {
        0.0
    } else {
        ov.total_market_value
            .as_deref()
            .map(|s| parse_f64(s, 0.0))
            .unwrap_or(0.0)
    };

    let mut callouts: Vec<Callout> = Vec::new();
    let mut logs: Vec<String> = Vec::new();

    // Handle all-unpriced with no SIP OR empty portfolio with no SIP honestly.
    if (all_unpriced && monthly_sip <= 0.0) || (!all_unpriced && starting_corpus <= 0.0 && monthly_sip <= 0.0) {
        let title = if all_unpriced {
            "Starting corpus unknown (all holdings unpriced)"
        } else {
            "No starting corpus or monthly SIP set"
        };
        let body = if all_unpriced {
            format!(
                "All {} holding(s) have no latest price, so the current corpus is unknown and cannot be assumed to be ₹0. Update prices or set a monthly SIP to view a SIP-only estimate.",
                ov.unpriced_count
            )
        } else {
            "Add holdings or set a monthly SIP amount in Settings → Extensions to run the projection."
                .to_string()
        };
        callouts.push(Callout {
            title: title.to_string(),
            body,
            tone: "warning".to_string(),
        });
        logs.push(format!(
            "Skipped simulation: holdings={}, priced={}, unpriced={}, sip={:.0}",
            ov.holdings_count, ov.priced_count, ov.unpriced_count, monthly_sip
        ));
        let card = Card {
            key: "goal_projection".to_string(),
            title: format!("Goal projection · {}", goal_name),
            subtitle: format!("{}y horizon · target {} (today's INR)", years, format_inr_compact(target_real)),
            badge: Badge {
                label: if all_unpriced { "Corpus unknown" } else { "Needs input" }.to_string(),
                tone: "warning".to_string(),
            },
            disclaimer: DISCLAIMER.to_string(),
            metrics: Vec::new(),
            table: None,
            callouts,
            footer: format!("Run date: {} · Fixed-seed simulation", input.run_date),
        };
        let out = PluginOutput {
            schema_version: 1,
            cards: vec![card],
            alerts: Vec::new(),
            proposals: Vec::new(),
            logs,
        };
        let encoded = serde_json::to_string(&out).expect("serialize");
        io::stdout().write_all(encoded.as_bytes()).expect("stdout write");
        return;
    }

    if all_unpriced {
        callouts.push(Callout {
            title: "SIP-only estimate (current corpus unknown)".to_string(),
            body: format!(
                "All {} holding(s) are currently unpriced, so your existing portfolio is excluded rather than assumed to be ₹0. Figures below reflect only the {} monthly SIP.",
                ov.unpriced_count,
                format_inr_compact(monthly_sip)
            ),
            tone: "warning".to_string(),
        });
    } else if ov.unpriced_count > 0 {
        callouts.push(Callout {
            title: "Partially priced starting corpus".to_string(),
            body: format!(
                "{} unpriced holding(s) are excluded from the {} starting corpus.",
                ov.unpriced_count,
                format_inr_compact(starting_corpus)
            ),
            tone: "warning".to_string(),
        });
    }

    // Deterministic fixed-seed simulation.
    let months = years * 12;
    let mu_m = (1.0 + exp_ret).ln() / 12.0;
    let sigma_m = vol / 12.0_f64.sqrt();
    let drift = mu_m - 0.5 * sigma_m * sigma_m;
    let deflator = (1.0 + inflation).powi(years as i32);

    let mut nominal_terminals = Vec::with_capacity(NUM_PATHS);
    let mut real_terminals = Vec::with_capacity(NUM_PATHS);
    let mut reached_count: usize = 0;

    if vol <= 0.0 {
        let monthly_growth = drift.exp();
        let mut corpus = starting_corpus;
        for _ in 0..months {
            corpus = corpus * monthly_growth + monthly_sip;
        }
        let real_val = corpus / deflator;
        for _ in 0..NUM_PATHS {
            nominal_terminals.push(corpus);
            real_terminals.push(real_val);
            if real_val >= target_real {
                reached_count += 1;
            }
        }
    } else {
        // Fixed deterministic seed (reproducible across runs and platforms).
        let seed: u64 = 0x4348_4156_414E_4E49 ^ (years as u64).wrapping_mul(0x9E37_79B9);
        let mut rng = Rng::from_seed(seed);
        for _ in 0..NUM_PATHS {
            let mut corpus = starting_corpus;
            for _ in 0..months {
                let z = rng.next_normal();
                let growth = (drift + sigma_m * z).exp();
                corpus = corpus * growth + monthly_sip;
            }
            let real_val = corpus / deflator;
            if real_val >= target_real {
                reached_count += 1;
            }
            nominal_terminals.push(corpus);
            real_terminals.push(real_val);
        }
    }

    real_terminals.sort_by(|a, b| a.total_cmp(b));
    nominal_terminals.sort_by(|a, b| a.total_cmp(b));

    let p10_real = percentile(&real_terminals, 0.10);
    let p50_real = percentile(&real_terminals, 0.50);
    let p90_real = percentile(&real_terminals, 0.90);
    let p50_nom = percentile(&nominal_terminals, 0.50);
    let success_pct = (reached_count as f64 * 100.0) / (NUM_PATHS as f64);

    let (badge_label, badge_tone) = if success_pct >= 75.0 {
        (format!("{:.0}% on track", success_pct), "positive")
    } else if success_pct >= 50.0 {
        (format!("{:.0}% chance", success_pct), "warning")
    } else {
        (format!("{:.0}% chance", success_pct), "danger")
    };

    let corpus_note = if all_unpriced {
        "SIP-only (existing holdings unpriced)".to_string()
    } else if is_empty_portfolio {
        "₹0 (empty portfolio, SIP-only)".to_string()
    } else {
        format_inr_compact(starting_corpus)
    };

    callouts.push(Callout {
        title: "Assumptions (all figures in today's purchasing power unless noted)".to_string(),
        body: format!(
            "Start: {}; SIP: {}/mo (end of month); Horizon: {}y; Expected nominal return: {:.1}%/yr; Volatility: {:.1}%/yr; Inflation: {:.1}%/yr; {} fixed-seed paths. Taxes & fees excluded.",
            corpus_note,
            format_inr_compact(monthly_sip),
            years,
            exp_ret * 100.0,
            vol * 100.0,
            inflation * 100.0,
            NUM_PATHS
        ),
        tone: "info".to_string(),
    });

    let metrics = vec![
        Metric {
            label: "P50 median (today's ₹)".to_string(),
            value: format_inr_compact(p50_real),
            subtext: Some(format!("Target {}", format_inr_compact(target_real))),
            tone: Some(if p50_real >= target_real { "positive" } else { "warning" }.to_string()),
        },
        Metric {
            label: "Reaching target".to_string(),
            value: format!("{:.0}%", success_pct),
            subtext: Some(format!("{} of {} paths", reached_count, NUM_PATHS)),
            tone: Some(badge_tone.to_string()),
        },
        Metric {
            label: "P50 nominal (future ₹)".to_string(),
            value: format_inr_compact(p50_nom),
            subtext: Some(format!("After {}y before inflation", years)),
            tone: Some("neutral".to_string()),
        },
    ];

    let table = CardTable {
        columns: vec![
            "Scenario".to_string(),
            "Today's ₹ (real)".to_string(),
            "Future ₹ (nominal)".to_string(),
        ],
        rows: vec![
            vec![
                "P10 (pessimistic)".to_string(),
                format_inr_compact(p10_real),
                format_inr_compact(percentile(&nominal_terminals, 0.10)),
            ],
            vec![
                "P50 (median)".to_string(),
                format_inr_compact(p50_real),
                format_inr_compact(p50_nom),
            ],
            vec![
                "P90 (optimistic)".to_string(),
                format_inr_compact(p90_real),
                format_inr_compact(percentile(&nominal_terminals, 0.90)),
            ],
        ],
    };

    logs.push(format!(
        "Simulated {} paths x {} months: P10={}, P50={}, P90={} (real INR), hit={:.1}%",
        NUM_PATHS,
        months,
        format_inr_compact(p10_real),
        format_inr_compact(p50_real),
        format_inr_compact(p90_real),
        success_pct
    ));

    let card = Card {
        key: "goal_projection".to_string(),
        title: format!("Goal projection · {}", goal_name),
        subtitle: format!(
            "{}y horizon · target {} in today's INR{}",
            years,
            format_inr_compact(target_real),
            if all_unpriced { " (SIP-only)" } else { "" }
        ),
        badge: Badge {
            label: badge_label,
            tone: badge_tone.to_string(),
        },
        disclaimer: DISCLAIMER.to_string(),
        metrics,
        table: Some(table),
        callouts,
        footer: format!("Basis: inflation-adjusted today's INR · {} fixed-seed paths", NUM_PATHS),
    };

    let out = PluginOutput {
        schema_version: 1,
        cards: vec![card],
        alerts: Vec::new(),
        proposals: Vec::new(),
        logs,
    };
    let encoded = serde_json::to_string(&out).expect("serialize");
    io::stdout().write_all(encoded.as_bytes()).expect("stdout write");
}
