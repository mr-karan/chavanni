-- Chavanni schema v5: corporate-action exchange feed, BSE scrip registry, and NSE bhavcopy ISIN membership (issue #5).

CREATE TABLE corporate_action_feed (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL CHECK (source IN ('nse_pr_bc', 'bse_bhavcopy')),
    exchange TEXT NOT NULL CHECK (exchange IN ('NSE', 'BSE')),
    trade_date TEXT NOT NULL,          -- YYYY-MM-DD exchange file date
    ex_date TEXT NOT NULL,             -- YYYY-MM-DD (NSE EX_DT; BSE bhavcopy TradDt)
    record_date TEXT,                  -- YYYY-MM-DD, nullable
    symbol TEXT NOT NULL,
    series TEXT NOT NULL DEFAULT '',
    scrip_code TEXT,                   -- BSE FinInstrmId, nullable for NSE
    isin TEXT,                         -- Resolved 12-char ISIN (old/current ISIN)
    new_isin TEXT,                     -- Successor ISIN when scrip/symbol switched ISIN
    raw_purpose TEXT NOT NULL DEFAULT '',
    event_category TEXT NOT NULL CHECK (event_category IN (
        'split', 'bonus', 'split_and_bonus', 'demerger', 'merger',
        'rights', 'capital_reduction', 'isin_change', 'price_ratio', 'other_unparsed'
    )),
    prev_close TEXT,                   -- Published unadjusted prev close (decimal string)
    close_price TEXT,                  -- Published close price (decimal string)
    source_file TEXT NOT NULL,         -- e.g. PR211226.zip/bc211226.csv
    source_url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
) STRICT;

-- Include series, isin, and new_isin so distinct observations are never collapsed before resolution.
CREATE UNIQUE INDEX uq_ca_feed_natural
    ON corporate_action_feed(
        source,
        exchange,
        ex_date,
        symbol,
        series,
        COALESCE(scrip_code, ''),
        COALESCE(isin, ''),
        COALESCE(new_isin, ''),
        raw_purpose
    );

CREATE INDEX idx_ca_feed_isin_ex_date
    ON corporate_action_feed(isin, ex_date DESC)
    WHERE isin IS NOT NULL;

CREATE INDEX idx_ca_feed_ex_date
    ON corporate_action_feed(ex_date DESC, id DESC);

CREATE INDEX idx_ca_feed_trade_date
    ON corporate_action_feed(trade_date DESC);

CREATE TABLE bse_scrip_registry (
    scrip_code TEXT NOT NULL,
    isin TEXT NOT NULL,
    symbol TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    first_seen_date TEXT NOT NULL,
    last_seen_date TEXT NOT NULL,
    PRIMARY KEY (scrip_code, isin)
) STRICT;

CREATE INDEX idx_bse_scrip_registry_isin ON bse_scrip_registry(isin);
CREATE INDEX idx_bse_scrip_registry_scrip_date ON bse_scrip_registry(scrip_code, last_seen_date DESC);

-- Latest successfully parsed NSE bhavcopy ISIN membership for exact BSE-only detection.
CREATE TABLE nse_bhavcopy_isins (
    isin TEXT PRIMARY KEY,
    symbol TEXT NOT NULL DEFAULT '',
    series TEXT NOT NULL DEFAULT '',
    trade_date TEXT NOT NULL
) STRICT;

CREATE INDEX idx_nse_bhavcopy_isins_trade_date ON nse_bhavcopy_isins(trade_date DESC);
