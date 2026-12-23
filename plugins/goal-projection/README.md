# Goal Projection (Rust Demo Plugin)

A copyable Chavanni WASM plugin template written in Rust (compiled to `wasm32-wasip1`).

## What it does
- Reads only the privacy-safe `overview` view.
- Runs a deterministic fixed-seed Monte Carlo simulation (600 paths) over a 1–40 year horizon.
- Reports P10, P50, and P90 outcomes in today's purchasing power (inflation-adjusted INR) plus nominal P50.
- Explicitly distinguishes an empty portfolio (₹0) from an all-unpriced portfolio (unknown corpus -> SIP-only or unavailable), lists all assumptions, and includes a prominent estimate-only disclaimer.

## Build & test locally
```bash
cargo build --target wasm32-wasip1 --release
cp target/wasm32-wasip1/release/chavanni-plugin-goal-projection.wasm plugin.wasm
chavanni ext test .
```
