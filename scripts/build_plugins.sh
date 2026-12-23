#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BUNDLED_DIR="$ROOT_DIR/src/chavanni/core/extensions/bundled"

echo "Building asset_drift (TypeScript / AssemblyScript)..."
(
  cd "$ROOT_DIR/plugins/asset-drift"
  pnpm install --frozen-lockfile || pnpm install
  pnpm run build
)
mkdir -p "$BUNDLED_DIR/asset_drift"
cp "$ROOT_DIR/plugins/asset-drift/manifest.toml" "$BUNDLED_DIR/asset_drift/manifest.toml"
cp "$ROOT_DIR/plugins/asset-drift/plugin.wasm" "$BUNDLED_DIR/asset_drift/plugin.wasm"

echo "Building goal_projection (Rust wasm32-wasip1)..."
(
  cd "$ROOT_DIR/plugins/goal-projection"
  cargo build --target wasm32-wasip1 --release
  cp target/wasm32-wasip1/release/chavanni-plugin-goal-projection.wasm plugin.wasm
)
mkdir -p "$BUNDLED_DIR/goal_projection"
cp "$ROOT_DIR/plugins/goal-projection/manifest.toml" "$BUNDLED_DIR/goal_projection/manifest.toml"
cp "$ROOT_DIR/plugins/goal-projection/plugin.wasm" "$BUNDLED_DIR/goal_projection/plugin.wasm"

ls -lh "$BUNDLED_DIR/asset_drift/plugin.wasm" "$BUNDLED_DIR/goal_projection/plugin.wasm"
