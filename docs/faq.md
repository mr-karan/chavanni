# FAQ

### Is Chavanni fully offline?

Your ledger, statements, and PANs stay local, and there are no paid APIs. Chavanni downloads public market data from AMFI, NSE, mfapi.in, Yahoo Finance, and GitHub. Two history backfills can request your individual fund codes or stock tickers unless per-holding lookups are turned off. The NPS bulk NAV download is off by default. Sample mode makes no network requests. See [What leaves your machine](operations.md#what-leaves-your-machine).

### Why can't I create a passkey on `127.0.0.1` or `http://192.168.x.x`?

WebAuthn allows only `localhost` or a domain name as the relying party, never an IP address. Open `http://localhost:<port>` locally, or configure a hostname and HTTPS as described in [Getting Started](getting-started.md#https-hostname-and-passkeys).

### The bootstrap token expired, or I'm locked out of recovery login.

Run `uv run chavanni auth bootstrap` (Docker: `docker compose exec web chavanni auth bootstrap`) for a new 15-minute token. If sign-in is rate-limited, create a full session from a host shell with `uv run chavanni auth create-session` (or restart the web server).

### Passkeys stopped working after a hostname change or restore.

Passkeys are tied to the WebAuthn relying party (`localhost` or the configured hostname). Sign in with the recovery key under **Settings → Security & Secrets** to register a new passkey, or create a full session with `uv run chavanni auth create-session` and register one there. Restoring at the same address keeps passkeys working.

### Which statement files can I import? My summary CAS has no dates or prices.

Supported: detailed CAMS/KFintech/MFCentral CAS PDFs (MFCentral Detailed CAS from 1 Jan 2023 onwards), NSDL/CDSL demat CAS PDFs, Zerodha Console Tradebook CSV/XLSX, CDSL Easi DPC9/UDiFF CSV, and Chavanni CSV or column-mapped files. Use the **detailed** CAS with transactions and folio dates; a summary CAS lacks dates and prices.

### A figure says "Incomplete", "Cost unknown", "Purchase date unknown", or "can't compare". What do I do?

Chavanni never guesses a missing cost or purchase date; it marks affected sales or units as unknown and excludes them from gains and tax rather than treating them as zero. Open **Quality** to see the item, amount affected, and the screen that fixes it, or **Reconcile** for statement differences. Enter missing cost/date from Holdings when known, or import an earlier statement that contains the purchase.

### Why is a sale not counted as a gain?

A sale with no earlier purchase on record (for example because an earlier statement is missing) is listed under sales needing a cost, date, price, or earlier purchase instead of being treated as a zero-cost gain. Import the missing purchase or statement, or enter it manually, then review again.

### What is the difference between Portfolio TWR and XIRR?

**Portfolio TWR** measures portfolio performance against **Nifty 50 TRI**; the difference is shown in percentage points (`pp`). **Your Money (XIRR)** reflects the timing and size of your own cashflows. Both show one decimal place, with `p.a.` when annualised.

### Why is my PAN shown as `••••••XXXX`? How do I see it?

PANs are masked by default in screens, logs, and MCP output. Each shown PAN has an eye button that reveals that one PAN; privacy mode (`P`) masks all PANs and rupee amounts. URLs and API filters use opaque `pan_id`s rather than raw PANs.

### Is the tax estimate my actual tax liability?

No. It is a worksheet estimate, not tax advice or a filed return. The Tax screen states the date rules were checked and lists what the estimate leaves out (surcharge, cess, slab-dependent gains, some loss set-off, TDS, and more). Rules and evidence are in [Tax rules](tax-rules.md); worked examples are in [Tax examples](tax-examples.md).

### Does Chavanni support NPS tax or withdrawals?

NPS withdrawals, exit/annuity tax, and Tier II sales are not supported. NPS is left out of realized gains, harvesting, and set-off; Tier I is marked **Locked**. Contributions, scheme changes, charges, and NAVs are supported. See [NPS](nps.md).

### Where is my data stored, and how do I move or back it up?

Data is in `~/.local/share/chavanni` and config in `~/.config/chavanni` by default. Use **Settings → Sync & Backups** for encrypted daily/monthly backups, a second backup folder, and encrypted full backups. Scheduled backups need your master key to restore; a complete move needs `chavanni backup-encrypted` (which includes the master key and raw statements) followed by `chavanni restore`. See [Backups and restore](operations.md#backups-and-restore).

### Leave sample data — does it touch my real portfolio?

No. Sample data lives in its own folder with its own database, master key, and backups. Click **Leave** in the sample banner; only the sample folder is deleted. CLI and MCP use real data unless `--sample` is passed.

### Why does a command say "run `chavanni migrate`"?

Only `chavanni migrate` and long-running services (`web`, `scheduler`, `mcp`) may upgrade the database schema. Other commands refuse an out-of-date database and leave it untouched. Run `uv run chavanni migrate` (or restart the services) as described in [Upgrading](getting-started.md#upgrading).

### The server fails to start because port 8765 is in use.

Choose another port with `--port <number>` and open that URL. Ensure only one web server runs against a data folder; a second refuses to start so in-memory rate limits cannot be split across workers.

### Can an AI client see every PAN?

- `chavanni mcp` over stdio runs as you and can read every PAN.
- HTTP MCP (`/mcp` or `chavanni mcp --http`) requires a Bearer token. Create one with `chavanni mcp-token create --pan-id <id>` to restrict it to selected PANs and optionally set an expiry.
- `chavanni mcp --http` serves plain HTTP; keep it on loopback or put it behind a TLS proxy.

See [CLI & MCP](cli-and-mcp.md#mcp-server).

### How do I develop or run the test suite?

Run `./scripts/check.sh`. See [Development](development.md) for individual commands.
