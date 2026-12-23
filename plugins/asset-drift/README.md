# Asset Drift (TypeScript / AssemblyScript Demo Plugin)

A copyable Chavanni WASM plugin template written in TypeScript (compiled with AssemblyScript to `wasm32-wasip1`).

## What it does
- Reads only the privacy-safe `holdings` view.
- Computes current vs target percentages for **Equity**, **Debt**, and **Gold** using exact integer paise and basis-point math (zero float rounding drift).
- Separates **Hybrid**, **International**, **Other**, **Unknown**, and **Unpriced** holdings honestly without guessing them into equity or debt.
- Emits an Overview card and an Inbox warning alert when valuation is complete and drift reaches the configured threshold.

## Build & test locally
```bash
pnpm install --frozen-lockfile
pnpm run build
chavanni ext test .
```
