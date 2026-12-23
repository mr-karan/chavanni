#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "==> Running ruff lint..."
uv run ruff check src tests apps/imap-cas

echo "==> Scanning tracked files for PANs, home-folder paths and private hostnames..."
uv run python scripts/check_private_data.py

echo "==> Running pytest..."
./scripts/pytest.sh

echo "==> Running apps/imap-cas tests..."
uv --directory apps/imap-cas run --extra dev pytest -q

echo "==> Checking OpenAPI TypeScript schema drift..."
TMP_OPENAPI="$(mktemp)"
TMP_TYPES="$(mktemp)"
trap 'rm -f "$TMP_OPENAPI" "$TMP_TYPES"' EXIT

uv run chavanni export-openapi --output "$TMP_OPENAPI"
./frontend/node_modules/.bin/openapi-typescript "$TMP_OPENAPI" -o "$TMP_TYPES"

if [ ! -f frontend/src/api/schema.d.ts ]; then
  echo "ERROR: frontend/src/api/schema.d.ts missing"
  exit 1
fi

if ! diff -u frontend/src/api/schema.d.ts "$TMP_TYPES"; then
  echo "ERROR: OpenAPI TypeScript types drifted. Run:"
  echo "  uv run chavanni export-openapi --output /tmp/openapi.json && pnpm --dir frontend exec openapi-typescript /tmp/openapi.json -o frontend/src/api/schema.d.ts"
  exit 1
fi

echo "==> Running frontend typecheck, component tests and build..."
pnpm --dir frontend typecheck
pnpm --dir frontend test
pnpm --dir frontend build

echo "==> Checking first-page JavaScript size..."
node scripts/check_frontend_size.mjs

echo "==> Running browser tests..."
pnpm --dir frontend exec playwright test

echo "==> All checks passed!"
