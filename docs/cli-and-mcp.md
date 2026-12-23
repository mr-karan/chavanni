# CLI & MCP

Run commands with `uv run chavanni ...` outside Docker, or `docker compose exec web chavanni ...` / `docker compose run --rm web chavanni ...` inside Docker.

Data commands default to real data and print `Data source: real data (...)`; pass `--sample` to use the disposable sample data set. Read-only `--sample pans`, `--sample secret list`, and `--sample mcp` do not create sample data — if none exists they print a message and create nothing. `auth` and `mcp-token` always belong to the real installation and refuse `--sample`. MCP prints its data source to stderr and includes it in the server description/HTTP header.

## CLI commands

| Command | Purpose |
| --- | --- |
| `chavanni migrate [--yes]` | Apply SQLite migrations and enable WAL mode. Existing older databases show versions and backup folder, and ask before upgrading; non-interactive runs need `--yes`. Empty data folders need no prompt. |
| `chavanni web [--host 127.0.0.1] [--port 8765] [--forwarded-allow-ips ...]` | Serve the SPA, `/api/*`, and Streamable HTTP `/mcp`; prints the local URL. Passkeys require `localhost` or a domain name. |
| `chavanni scheduler [--poll-seconds 20]` | Run the database-backed IST scheduler for sync and backup jobs. This is the only scheduler. |
| `chavanni mcp [--sample] [--read-only] [--http] [--host 127.0.0.1] [--port 8766]` | Run the MCP server over stdio (default: `read`, `submit`, `propose`; pass `--read-only` to restrict to read tools) or standalone Streamable HTTP (`--http`, plain HTTP, loopback by default). |
| `chavanni mcp-token create [--label ...] [--preset read-only\|submit-only\|ai-agent \| --permission ...] [--expires-in-days N \| --no-expiry] [--pan-id <id> ...]` | Create an MCP / Connected app Bearer token. Default preset is `read-only`; default expiry 365 days / 1 year (range 1–3650); repeat `--pan-id` to limit PANs. |
| `chavanni mcp-token list` | List tokens with permissions and status (`ACTIVE`, `PAUSED`, `EXPIRED`, `REVOKED`). Read-only; creates or upgrades nothing. |
| `chavanni mcp-token pause <token_id>` / `resume <token_id>` | Temporarily pause or resume an active token without revoking it. |
| `chavanni mcp-token revoke <token_id>` | Permanently revoke a token. |
| `chavanni pans` | List each PAN's label, opaque `pan_id`, and masked PAN. Read-only. |
| `chavanni import <file> [--source ...] [--password ...] [--pan ...] [--include-conflicts] [--unmatched-depository add\|skip] [--force-reparse] [--commit]` | Preview (default) or commit a CAS PDF, Zerodha, CDSL Easi file, CSV, `statement-v1` JSON, or Chavanni CSV. `--unmatched-depository` answers all depository questions; `--force-reparse` replaces already imported conflict rows; `--commit` prints the result and runs a foreground price refresh. |
| `chavanni run <job>` | Run one job: `sync-nav`, `sync-nps-nav`, `sync-bhavcopy`, `sync-corporate-actions`, `propose-corporate-actions`, `sync-historical-nav`, `sync-historical-equity`, `sync-equity-metadata`, `sync-mf-portfolios`, `sync-benchmark`, `sync-all`, or `backup`. |
| `chavanni backfill-corporate-actions --from YYYY-MM-DD --to YYYY-MM-DD [--delay 0.25]` | Owner-started historical backfill of NSE PR corporate-action archives (requires corporate-action data sync opt-in; refuses `--sample`). |
| `chavanni secret set <name>` / `chavanni secret list` | Store a secret from an interactive prompt (AES-256-GCM encrypted) or list secret names. `list` is read-only. |
| `chavanni auth bootstrap` / `chavanni auth create-session` | Issue a 15-minute single-use passkey bootstrap token or create a local full session ID. |
| `chavanni export-openapi --output <path>` | Write the FastAPI OpenAPI JSON schema without opening the database. |
| `chavanni seed-demo` | Seed a made-up two-PAN family portfolio into the **real** ledger unless `--sample` is passed. |
| `chavanni restore <file> [--yes]` | Replace the database with a checked backup, or restore an encrypted full backup (prompting for passphrase). Current state is saved first, and active MCP tokens with `submit` or `propose` permissions are automatically paused until you resume them. |
| `chavanni backup-encrypted <file> [--overwrite]` | Write a complete encrypted backup (database, master key, config, installation id, raw statements). Alias: `backup-full`. |

**Schema upgrades:** only `migrate` and long-running services (`web`, `scheduler`, `mcp`) upgrade the schema on start. Other commands refuse an out-of-date existing database, exit non-zero, and point to `chavanni migrate`. See [Getting Started](getting-started.md#upgrading).

`pans`, `secret list`, and `mcp-token list` read only an existing current-schema database and create nothing when missing or older. On a writable folder they may create SQLite `-shm`/`-wal` sidecars beside a current WAL database; on a read-only folder they use immutable reads only when no sidecars exist. `restore` is the explicit recovery path for older backups.

## MCP server

### Read tools (strictly read-only, require `read` permission)

Chavanni exposes 14 strictly read-only tools backed by `connect_ro` (`?mode=ro` + `PRAGMA query_only=ON`):

| Tool | Returns |
| --- | --- |
| `list_pans` | Labels, masked PANs, and opaque `pan_id`s visible to the token |
| `get_overview` | Net worth, invested, gains, TWR and XIRR; TWR covers history to `as_of` and reports `twr_period_start`, `twr_period_end`, `twr_period_note` |
| `get_data_health` | Feed and data quality issues |
| `get_holdings` | Current holdings with quality flags |
| `get_unmatched_sales` | Sales needing cost, date, price, or earlier purchase |
| `get_lots` | Open FIFO lots with cost and purchase-date quality |
| `list_events` | Ledger events in scope (includes both rounded display values and exact stored `exact_quantity`, `exact_price`, `exact_amount`, `exact_fees`, `instrument_kind`, `cost_known`, `acquired_known`, `acquired_on`, EPF/NPS detail amounts, and NPS flags) |
| `get_reconcile_status` | Statement reconciliation comparisons |
| `get_job_status` | Recent feed/job status (no PAN data; available to any valid token) |
| `get_realized_gains` | Realized gains for a PAN and financial year |
| `get_tax_harvesting` | Harvesting candidates and headroom |
| `get_look_through` | Look-through company exposure and coverage |
| `get_income_summary` | Dividends and interest for a PAN and financial year |
| `get_corporate_action_feed` | Stored NSE PR and conditional BSE bhavcopy corporate-action observations, coverage summary, and feed status (PAN-scoped) |

### Schema & proposal tools (wait in Inbox → To review)

AI agents can never mutate your ledger directly. Write tools only queue items in **Inbox → To review**, where you inspect the exact preview and click **Approve**, **Reject**, or **Undo**:

| Tool | Permission | Purpose |
| --- | --- | --- |
| `get_statement_schema` | `read` or `submit` | Returns the machine-readable `statement-v1` JSON Schema and 4 runnable examples (equity/MF, EPF, PPF, NPS). |
| `submit_statement` | `submit` | Validates and queues a `statement-v1` JSON payload (up to 5 MiB; decimal strings only; supports explicit closing `snapshots`). Returns an opaque `{submission_id, state: "queued", deduplicated}` receipt. |
| `propose_corporate_action` | `propose` | Validates and queues one or more corporate actions (`SPLIT`, `BONUS`, `DEMERGER`, `MERGER`, `ISIN_CHANGE`, including multi-op sets like `SPLIT` + `ISIN_CHANGE` and optional `evidence` / `choices`). Returns an opaque `{submission_id, state: "queued", deduplicated}` receipt. |
| `propose_transaction_changes` | `propose` | Validates and queues up to **200** bulk transaction edits (`"transaction_edit"`) or deletions (`"transaction_delete"`). Each entry requires `event_id` and `expected` (`event_type`, `trade_date`, `quantity`, `price`, `amount`, `fees` from `list_events` `exact_*` fields); edits include a non-empty `changes` subset of the 12 editable fields (`""` or `null` clears clearable fields). Returns an opaque `{submission_id, state: "queued", deduplicated}` receipt. |

### Permission presets & restore safety

- **`read_only`** (`read`): query portfolio data only. Note: any token with `read` can send portfolio figures to whatever external AI provider your client uses.
- **`submit_only`** (`submit`): can call `get_statement_schema` and `submit_statement`, without being able to read your portfolio.
- **`ai_agent`** (`read`, `submit`, `propose`): full assistant workflow — reads your portfolio, submits transcribed statements, and proposes corporate actions or bulk transaction edits and deletions. Every write waits in **Inbox → To review**.
- **Restore auto-pause:** whenever you restore a SQLite or encrypted full backup (via CLI `chavanni restore` or Settings), Chavanni automatically pauses every active MCP token that has `submit` or `propose` permission so agents don't replay stale proposals against a restored database. Read-only tokens remain active. Paused tokens return HTTP `403` until you resume them in **Settings → Connected apps & AI** or via `chavanni mcp-token resume <id>`.

### stdio vs HTTP

- **stdio (`chavanni mcp`):** runs as your user and defaults to `read, submit, propose` (pass `--read-only` to restrict to `read`). It has no token or PAN restriction and sees the whole household.
- **HTTP (`/mcp` on `chavanni web`, or `chavanni mcp --http`):** requires `Authorization: Bearer chv_...`. Tokens can expire, be paused/resumed, be scoped to selected PANs, and be restricted by permission preset. Expired and revoked tokens return `401`; paused tokens return `403`.
- `chavanni mcp --http` binds `127.0.0.1` by default and speaks plain HTTP. Binding it elsewhere sends Bearer tokens and portfolio data unencrypted and prints a warning; put a TLS proxy in front or serve `/mcp` through `chavanni web` behind Caddy.

Token management is in **Settings → Connected apps & AI** or via `chavanni mcp-token`. Find `pan_id`s with `chavanni pans` or `list_pans`. Labels and names are length-limited and reject invisible/control characters. Tokens are masked to `chv_***` in logs, and raw statement/proposal payloads are never logged.

### Example prompts

- **Turn an unsupported broker/EPF/PPF/NPS statement into `statement-v1`:**
  > Call `get_statement_schema` on Chavanni, transcribe this PDF/CSV into a valid `statement-v1` JSON object (using decimal strings for all amounts, quantities, prices, and closing-balance `snapshots`), and submit it with `submit_statement` using a deterministic `retry_key`.
- **Propose a corporate action with evidence:**
  > Check my holdings via `get_holdings` and `get_reconcile_status`. If a stock split or ISIN change explains a unit mismatch, call `propose_corporate_action` with the exact ratio, ex-date, and exchange announcement URL/quote so I can review the before/after impact in Inbox.

- **Bulk transaction fixes or duplicate cleanup (via `propose_transaction_changes`)**:
  > List my FY 2024-25 equity trades via `list_events`. For every trade missing brokerage fees, match it against my contract note and call `propose_transaction_changes` with `op: "transaction_edit"`, exact `expected` values from `exact_*`, and the updated `fees` so I can review each diff, untick any row I want to skip, and approve or undo the whole batch in Inbox.

### Use your own agent for corporate actions

Chavanni separates **core exchange data ingestion** (`sync-corporate-actions`) from the **built-in proposer** (`builtin:corporate_actions`). You can replace the built-in proposer with your own AI agent at any time:

1. Keep **Corporate-action data (NSE & BSE)** enabled in **Settings → Sync & Backups** so Chavanni keeps downloading daily exchange facts into `corporate_action_feed`.
2. Turn **Corporate-action proposer** off in **Settings → Extensions**. Waiting items, applied corporate actions, and core exchange data sync are unaffected.
3. Issue a least-privilege token with only `read` and `propose` permissions (no `submit` needed):
   ```bash
   uv run chavanni mcp-token create --label "Corporate Actions Agent" --permission read --permission propose
   ```
4. Prompt your agent to inspect the feed and propose exact terms (including demerger cost splits from official circulars such as Jio Financial / ITC Hotels):
   > Call `get_corporate_action_feed` (with `held_only=true`) and `get_holdings`. For any split, bonus, ISIN change, or demerger affecting my holdings, verify the official exchange circular (including the statutory cost-of-acquisition split percentage for demergers) and call `propose_corporate_action` with the exact operations and evidence URL/quote so I can inspect the before/after impact and approve in Inbox → To review.

## Connected apps REST API (`/api/ext/*`)

Connected apps share the same Bearer tokens (`Authorization: Bearer chv_...`), PAN scope, permission presets, and single `mcp_http_enabled` switch in **Settings → Connected apps & AI**. `/api/ext/*` never accepts browser session cookies or `?pan=` query parameters (pass opaque `?pan_id=<id>` from `GET /api/ext/pans`), and refuses writes in Sample Data mode.

### Read endpoints (`read` permission, `connect_ro` only)

Every MCP read tool has a 1:1 REST mirror:

- `GET /api/ext/pans`
- `GET /api/ext/overview` (`pan_id`, `bucket`, `as_of`)
- `GET /api/ext/data-health` (`pan_id`, `bucket`, `as_of`)
- `GET /api/ext/holdings` (`pan_id`, `bucket`, `as_of`)
- `GET /api/ext/unmatched-sales` (`pan_id`, `bucket`, `as_of`)
- `GET /api/ext/lots` (`pan_id`, `instrument_id`, `bucket`, `as_of`)
- `GET /api/ext/events` (`pan_id`, `instrument_id`, `event_type`, `from_date`, `to_date`, `limit`, `offset`)
- `GET /api/ext/reconcile` (`pan_id`, `bucket`)
- `GET /api/ext/jobs` (`limit`)
- `GET /api/ext/realized-gains` (`pan_id`, `fy`, `include_rows`, `limit`)
- `GET /api/ext/tax-harvesting` (`pan_id`, `fy`, `bucket`, `limit`)
- `GET /api/ext/look-through` (`pan_id`, `bucket`, `as_of`, `top_n`, `min_overlap_pct`)
- `GET /api/ext/income` (`pan_id`, `fy`)
- `GET /api/ext/corporate-action-feed` (`isin`, `symbol`, `exchange`, `category`, `from_date`, `to_date`, `held_only`, `limit`)

### Write & operational endpoints

| Endpoint | Permission | Purpose |
| --- | --- | --- |
| `GET /api/ext/statement-schema` | `read` or `submit` | Returns the `statement-v1` JSON Schema and examples. |
| `POST /api/ext/submit/statement` | `submit` | Queues a `statement-v1` JSON payload in Inbox (shares retry-key namespace with MCP). |
| `POST /api/ext/submit/file` | `submit` | Multipart upload of a `.pdf`, `.csv`, or `.xlsx` file (≤ 20 MiB). Rejects any `password` field; returns uniform `{submission_id, state: "queued", deduplicated}`. |
| `POST /api/ext/propose/corporate-action` | `propose` | Queues corporate action proposals in Inbox. |
| `POST /api/ext/propose/transaction-changes` | `propose` | Queues bulk transaction edit/delete proposals in Inbox. |
| `POST /api/ext/app-runs` | Any active token | Records a bounded run summary (coverage, counts, predefined error codes) shown as `Last seen ...` in Settings. |

### Opt-in CAS auto-apply & DKIM trust boundary

By default, every file uploaded to `POST /api/ext/submit/file` waits in **Inbox → To review**. You can explicitly turn on **Auto-apply CAS** per `submit`-capable token in **Settings → Connected apps & AI**. Even when enabled, a file auto-applies **only** when all 6 checks pass:

1. Parsed by a core CAS PDF parser (`cas_cams`, `cas_kfintech`, `cas_mfcentral`, `cas_nsdl`, `cas_cdsl`).
2. The PDF is password-protected (`FPDF_ERR_PASSWORD` on empty password) AND unlocked by a saved `cas_password*` secret in Chavanni Settings.
3. All accounts are already known, every transaction row is `new`, zero depository questions, and zero blocking warnings.
4. Every parsed holder PAN and matched account owner PAN is known and within the token's PAN scope.
5. The token is active, unpaused, unexpired, has `submit` permission, and `auto_apply_cas` is ON at commit time.
6. `channel="email"` (explicit `channel` is required on every upload; `channel="direct"` never auto-applies), DKIM passed, and `email_from_domain` + `email_sender_domain` align and match a verified Indian CAS issuer domain (`camsonline.com`, `kfintech.com`, `mfcentral.com`, `nsdl.co.in`, `nsdl.com`, `cdslindia.com`, `cdslindia.co.in`). Note: DKIM is verified by the email app while Chavanni enforces the other 5 checks server-side.

If any check fails, the file waits safely in **Inbox → To review** with the exact reasons shown to you. Auto-applied imports appear in **Inbox → History** with an **Auto-applied** badge and can be undone normally.

### Official companion app: `chavanni-imap-cas`

See [apps/imap-cas/README.md](../apps/imap-cas/README.md) for the standalone read-only IMAP CAS statement fetcher with cryptographic DKIM verification, Docker Compose, cron, and systemd examples.
