"""Issue #153: manual entries follow the same account rule as files.

All names, PANs, PRANs and statements here are made up.
"""

from __future__ import annotations

import contextlib
import random
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from casparser.enums import CASFileType, FileType
from casparser.types import (
    CASData,
    DematAccount,
    DematOwner,
    Equity,
    Folio,
    InvestorInfo,
    MutualFund,
    NSDLCASData,
    Scheme,
    SchemeValuation,
    StatementPeriod,
)
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.chavanni_csv import parse_chavanni_csv
from chavanni.core.ingest.pipeline import (
    commit_import,
    commit_reread_import,
    preview_import,
    reread_import_preview,
    reverse_import,
)
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots
from chavanni.core.ledger_export import export_ledger_archive
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "ABCDE1234F"
OTHER_PAN = "QQQQQ1111Q"
SAME_LAST_PAN = "QQQQQ1234F"  # privacy-scan: allow
SAME_LAST_PAN_2 = "ZZZZZ1234F"  # privacy-scan: allow
PRAN = "110000000041"
OTHER_PRAN = "220000000087"
HDFC = "INE040A01034"
FUND_ISIN = "INF879O01027"
HDFC_FUND_ISIN = "INF179K01XQ0"
ORIGIN = {"Origin": "https://localhost"}
CHAVANNI_HEADER = "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"


def setup(path: Path) -> tuple[Config, object]:
    cfg = Config.load(data_dir=path / "data", config_dir=path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)


def client_for(cfg: Config, conn) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def chavanni(*rows: tuple[str, ...], header: str = CHAVANNI_HEADER) -> bytes:
    return header.encode() + b"".join(
        (",".join(str(x) for x in row) + "\n").encode() for row in rows
    )


def equity_row(
    account: str,
    pan: str,
    quantity: str,
    day: str,
    *,
    institution: str | None = None,
    kind: str = "equity",
    isin: str = HDFC,
    ticker: str = "HDFCBANK",
    name: str = "HDFC Bank Ltd",
    event_type: str = "BUY",
) -> tuple[str, ...]:
    amount = str(Decimal(quantity) * Decimal("100"))
    row = [account, pan, kind, isin, ticker, name, event_type, day, quantity, "100", amount, "0"]
    if institution is not None:
        row.append(institution)
    return tuple(row)


def csv_header(institution: bool = False) -> str:
    return CHAVANNI_HEADER.strip() + (",institution\n" if institution else "\n")


def import_file(conn, cfg, raw: bytes, name: str, *, pan: str | None = None, cas_model=None):
    ctx = (
        patch(
            "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
            return_value=cas_model,
        )
        if cas_model is not None
        else contextlib.nullcontext()
    )
    with ctx:
        prev = preview_import(conn, raw, name)
        confirmations: dict[str, str] = {}
        for u in prev.unconfirmed_accounts:
            if pan:
                confirmations[u.account_key] = pan
        answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
        result = commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations=confirmations,
            depository_answers=answers or None,
        )
    return prev, result


def units(conn, isin: str = HDFC, pan: str | None = None) -> Decimal:
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    return sum(
        (h.units for h in compute_holdings(ledger, rep, pan=pan) if h.isin == isin),
        Decimal("0"),
    )


def active_accounts(conn) -> list[tuple[int, str, str, str, str | None]]:
    from chavanni.core.pans import decrypt_pan_value

    return [
        (
            int(r["id"]),
            r["kind"],
            r["institution"],
            r["external_id"],
            decrypt_pan_value(conn, r["owner_pan"]) if r["owner_pan"] else None,
        )
        for r in conn.execute(
            "SELECT id, kind, institution, external_id, owner_pan FROM accounts "
            "WHERE status = 'active' ORDER BY id"
        )
    ]


def counts(conn) -> tuple[int, int, int]:
    return (
        conn.execute("SELECT count(*) FROM accounts").fetchone()[0],
        conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0],
        conn.execute("SELECT count(*) FROM import_files").fetchone()[0],
    )


def manual(client: TestClient, **overrides: object):
    body: dict[str, object] = {
        "pan": PAN,
        "account_external_id": "HOME-1",
        "kind": "equity",
        "isin": HDFC,
        "ticker": "HDFCBANK",
        "name": "HDFC Bank Ltd",
        "event_type": "BUY",
        "trade_date": "2026-04-10",
        "quantity": "10",
        "price": "100",
        "amount": "1000.00",
        "fees": "0",
    }
    body.update(overrides)
    for key in list(body):
        if body[key] is None:
            body.pop(key)
    return client.post("/api/manual-events", json=body, headers=ORIGIN)


def _summary_cas(day: str, folio: str, units_qty: int, *, pan: str, isin: str = FUND_ISIN) -> CASData:
    close = Decimal(units_qty)
    scheme = Scheme(
        scheme="Made Up Fund - Direct Plan - Growth",
        rta_code="PP001",
        rta="CAMS",
        isin=isin,
        amfi="122639",
        open=Decimal("0"),
        close=close,
        close_calculated=close,
        valuation=SchemeValuation(
            date=day,
            nav=Decimal("88"),
            cost=Decimal(units_qty * 80),
            value=close * Decimal("88"),
        ),
        transactions=[],
    )
    return CASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        cas_type=CASFileType.SUMMARY,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio=folio,
                amc="PPFAS Mutual Fund",
                name="Aarav Sharma",
                PAN=pan,
                schemes=[scheme],
            )
        ],
    )


def _demat_cas(day: str, *, bo_id: str, owners: list[DematOwner], shares: int) -> NSDLCASData:
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        file_type=FileType.CDSL,
        accounts=[
            DematAccount(
                name="Zerodha Broking",
                type="CDSL Demat Account",
                dp_id=bo_id[:8],
                client_id=bo_id[8:],
                folios=1,
                balance=Decimal(shares) * Decimal("1780"),
                owners=owners,
                equities=[
                    Equity(
                        name="HDFC Bank Ltd",
                        isin=HDFC,
                        num_shares=Decimal(shares),
                        price=Decimal("1780"),
                        value=Decimal(shares) * Decimal("1780"),
                        symbol="HDFCBANK",
                        exchange="NSE",
                    )
                ],
                mutual_funds=[],
                bonds=[],
            )
        ],
    )


def _mf_pseudo_cas(
    day: str,
    folio: str | None,
    units_qty: int,
    *,
    pan: str,
    isin: str,
) -> NSDLCASData:
    mf = MutualFund(
        name=f"Made Up {isin[3:7]} Fund - Direct Plan - Growth",
        isin=isin,
        amfi=isin[3:9],
        type="Equity Scheme",
        balance=Decimal(units_qty),
        nav=Decimal("88"),
        value=Decimal(units_qty) * Decimal("88"),
        **({"folio": folio} if folio is not None else {}),
    )
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        file_type=FileType.CDSL,
        accounts=[
            DematAccount(
                name="Mutual Fund Folios",
                type="Mutual Fund Folios",
                dp_id="",
                client_id="",
                folios=1,
                balance=Decimal(units_qty) * Decimal("88"),
                owners=[DematOwner(name="Aarav Sharma", PAN=pan)],
                equities=[],
                mutual_funds=[mf],
                bonds=[],
            )
        ],
    )


# --------------------------------------------------------------------------------------
# The issue example and the same last four characters
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_manual_entry_same_account_name_gives_each_person_their_own(
    tmp_path: Path, order: tuple[int, int]
) -> None:
    cfg, conn = setup(tmp_path)
    entries = [
        ("pan-1", {"pan": PAN, "quantity": "10", "amount": "1000"}),
        ("pan-2", {"pan": OTHER_PAN, "quantity": "4", "amount": "400"}),
    ]
    with client_for(cfg, conn) as client:
        answers = []
        for idx in order:
            _, body = entries[idx]
            r = manual(client, **body)
            assert r.status_code == 200, r.text
            answers.append((idx, r.json()))
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    accs = active_accounts(conn)
    assert len(accs) == 2
    first_pan = entries[order[0]][1]["pan"]
    second_pan = entries[order[1]][1]["pan"]
    assert any(a[3] == "HOME-1" and a[4] == first_pan for a in accs)
    assert any(a[3] == f"HOME-1-{second_pan[-4:]}" and a[4] == second_pan for a in accs)
    # The answer says which account was used, including the second person's own account.
    second = next(body for idx, body in answers if idx == order[1])
    assert second["account_external_id"] == f"HOME-1-{second_pan[-4:]}"
    assert "HTTP" not in str(second.get("account_label", ""))
    assert str(second["account_label"]).endswith(f"HOME-1-{second_pan[-4:]}")
    conn.close()


def test_manual_entry_same_last_four_chars_gets_two_accounts(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r1 = manual(client, pan=PAN, quantity="10", amount="1000")
        r2 = manual(client, pan=SAME_LAST_PAN, quantity="4", amount="400")
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        b1, b2 = r1.json(), r2.json()
    assert b1["account_id"] != b2["account_id"]
    assert b1["account_external_id"] != b2["account_external_id"]
    assert b2["account_external_id"] == "HOME-1-234F"
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, SAME_LAST_PAN) == Decimal("4")
    assert len(active_accounts(conn)) == 2
    owners = {a[4] for a in active_accounts(conn)}
    assert owners == {PAN, SAME_LAST_PAN}
    conn.close()


def test_manual_entry_without_account_name_default_is_per_person(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r1 = manual(client, pan=PAN, account_external_id=None, quantity="10", amount="1000")
        r2 = manual(
            client, pan=SAME_LAST_PAN, account_external_id=None, quantity="4", amount="400"
        )
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        b1, b2 = r1.json(), r2.json()
    assert b1["account_id"] != b2["account_id"]
    assert b1["account_external_id"] == "MANUAL-234F"
    assert b2["account_external_id"] != b1["account_external_id"]
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, SAME_LAST_PAN) == Decimal("4")
    assert len(active_accounts(conn)) == 2
    conn.close()


# --------------------------------------------------------------------------------------
# Every kind of manual entry
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("equity", {"event_type": "BUY", "quantity": "10", "amount": "1000"}),
        ("etf", {"event_type": "BUY", "isin": "INF204KB17I5", "ticker": "GOLDBEES", "name": "Gold ETF", "quantity": "10", "amount": "1000"}),
        ("mutual_fund", {"event_type": "BUY", "isin": FUND_ISIN, "ticker": "PPFAS", "name": "Made Up Fund", "quantity": "10", "amount": "1000"}),
        ("sgb", {"event_type": "SGB_ISSUE", "isin": "IN0020200195", "ticker": "SGBSEP28VI", "name": "Sovereign Gold Bond", "quantity": "10", "price": "5000", "amount": "50000"}),
        ("epf", {"event_type": "CONTRIBUTION", "ticker": "", "isin": None, "name": "Employees Provident Fund", "quantity": "1", "price": "1", "amount": "1000"}),
        ("ppf", {"event_type": "CONTRIBUTION", "ticker": "", "isin": None, "name": "Public Provident Fund", "quantity": "1", "price": "1", "amount": "1000"}),
        ("custom", {"event_type": "BUY", "ticker": "", "isin": None, "name": "Made Up Bond", "quantity": "10", "amount": "1000"}),
    ],
)
def test_each_manual_kind_uses_resolve_account(tmp_path: Path, kind: str, extra: dict) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        base = {"kind": kind, **extra}
        r1 = manual(client, **{**base, "pan": PAN, "quantity": extra["quantity"], "amount": extra["amount"]})
        assert r1.status_code == 200, r1.text
        r2 = manual(
            client,
            **{
                **base,
                "pan": OTHER_PAN,
                "quantity": "4" if extra["quantity"] != "1" else "1",
                "amount": str(Decimal(extra["amount"]) * Decimal("0.4")),
            },
        )
        assert r2.status_code == 200, r2.text
        b1, b2 = r1.json(), r2.json()
    assert b1["account_id"] != b2["account_id"]
    assert b2["account_external_id"] == f"HOME-1-{OTHER_PAN[-4:]}"
    owners = {a[4] for a in active_accounts(conn)}
    assert owners == {PAN, OTHER_PAN}
    # Each person's rows sit on their own account.
    for pan, account_id in ((PAN, b1["account_id"]), (OTHER_PAN, b2["account_id"])):
        rows = conn.execute(
            "SELECT le.account_id FROM ledger_events le JOIN accounts a ON a.id = le.account_id "
            "WHERE le.event_type != 'REVERSAL' AND a.owner_pan = ?",
            (__import__("chavanni.core.pans", fromlist=["pan_db_value"]).pan_db_value(conn, pan),),
        ).fetchall()
        assert rows and {int(r[0]) for r in rows} == {int(account_id)}
    conn.close()


def test_manual_nps_entries_follow_pran_owner_rule(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    nps_body = {
        "kind": "nps",
        "name": "SBI NPS Scheme E Tier I",
        "event_type": "BUY",
        "isin": None,
        "ticker": None,
        "scheme_code": "SM001003",
        "pension_fund_manager": "SBI Pension Funds",
        "asset_class": "E",
        "nps_tier": "I",
        "quantity": "10",
        "price": "20",
        "amount": "200",
    }
    with client_for(cfg, conn) as client:
        r1 = manual(client, pan=PAN, pran=PRAN, **nps_body)
        assert r1.status_code == 200, r1.text
        before = counts(conn)
        # Another PAN cannot post to the same PRAN, and gets a masked refusal.
        r2 = manual(client, pan=OTHER_PAN, pran=PRAN, **nps_body)
        assert r2.status_code == 400, r2.text
        detail = r2.json()["detail"]
        assert "******0041" in detail and "******111Q" in detail
        assert PRAN not in detail and OTHER_PAN not in detail and PAN not in detail
        assert counts(conn) == before
        # A second PRAN for the other person gets their own account.
        r3 = manual(client, pan=OTHER_PAN, pran=OTHER_PRAN, **nps_body)
        assert r3.status_code == 200, r3.text
        assert r3.json()["account_id"] != r1.json()["account_id"]
        # The NPS endpoints use the same owner check and masked refusal.
        r4 = client.post(
            "/api/nps/accounts",
            json={"pan": OTHER_PAN, "pran": PRAN, "tier": "II"},
            headers=ORIGIN,
        )
        assert r4.status_code == 400, r4.text
        assert "******0041" in r4.json()["detail"]
        assert PRAN not in r4.text
        # Account id from a list: another PAN is refused with a plain message.
        acc_id = r1.json()["account_id"]
        r5 = client.post(
            "/api/nps/contributions",
            json={
                "pan": OTHER_PAN,
                "account_id": acc_id,
                "scheme_code": "SM001003",
                "pension_fund_manager": "SBI Pension Funds",
                "asset_class": "E",
                "trade_date": "2025-04-10",
                "quantity": "1",
                "price": "20",
                "amount": "20",
            },
            headers=ORIGIN,
        )
        assert r5.status_code == 400, r5.text
        assert "belongs to another PAN" in r5.json()["detail"]
        # Owner was never changed as a side effect.
        owner = conn.execute("SELECT owner_pan FROM accounts WHERE id = ?", (acc_id,)).fetchone()[0]
        assert __import__("chavanni.core.pans", fromlist=["decrypt_pan_value"]).decrypt_pan_value(conn, owner) == PAN
    conn.close()


# --------------------------------------------------------------------------------------
# Joint account and real numbers of another person
# --------------------------------------------------------------------------------------


def test_manual_entry_of_joint_holder_goes_into_joint_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    joint = _demat_cas(
        "2026-04-30",
        bo_id="1208160012345678",
        owners=[
            DematOwner(name="Aarav Sharma", PAN=PAN),
            DematOwner(name="Meera Sharma", PAN=OTHER_PAN),
        ],
        shares=10,
    )
    raw = b"%PDF-1.4 joint-manual"
    import_file(conn, cfg, raw, "joint.pdf", pan=PAN, cas_model=joint)
    before = active_accounts(conn)
    assert len(before) == 1
    with client_for(cfg, conn) as client:
        r = manual(
            client,
            pan=OTHER_PAN,
            account_institution="CDSL",
            account_external_id="1208160012345678",
            quantity="4",
            amount="400",
            trade_date="2026-05-10",
        )
        assert r.status_code == 200, r.text
    assert active_accounts(conn) == before
    assert active_accounts(conn)[0][4] == PAN
    assert units(conn, HDFC, PAN) == Decimal("14")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("0")
    conn.close()


@pytest.mark.parametrize("kind", ["demat", "folio", "pran"])
def test_manual_entry_real_number_of_another_single_holder_is_refused(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn = setup(tmp_path)
    if kind == "demat":
        with write_tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, '2026-01-01')",
                (PAN,),
            )
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, owner_confirmed_at, status, created_at) "
                "VALUES ('demat', 'CDSL', '1208160012345678', ?, 'single', '2026-01-01', 'active', '2026-01-01')",
                (PAN,),
            )
        body = {
            "kind": "equity",
            "account_institution": "CDSL",
            "account_external_id": "1208160012345678",
        }
        expected_label = "CDSL · 1208160012345678"
    elif kind == "folio":
        raw = b"%PDF-1.4 folio-manual"
        model = _summary_cas("2026-04-30", "12345678/90", 10, pan=PAN)
        import_file(conn, cfg, raw, "folio.pdf", pan=PAN, cas_model=model)
        body = {
            "kind": "mutual_fund",
            "isin": FUND_ISIN,
            "ticker": "PPFAS",
            "name": "Made Up Fund",
            "account_institution": "PPFAS Mutual Fund",
            "account_external_id": "12345678/90",
        }
        expected_label = "PPFAS Mutual Fund · 12345678/90"
    else:
        with write_tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, '2026-01-01')",
                (PAN,),
            )
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, owner_confirmed_at, status, created_at) "
                "VALUES ('nps', 'NPS Tier I', ?, ?, 'single', '2026-01-01', 'active', '2026-01-01')",
                (PRAN, PAN),
            )
        body = {
            "kind": "nps",
            "pran": PRAN,
            "name": "SBI NPS Scheme E Tier I",
            "event_type": "BUY",
            "isin": None,
            "ticker": None,
            "scheme_code": "SM001003",
            "pension_fund_manager": "SBI Pension Funds",
            "asset_class": "E",
            "nps_tier": "I",
            "quantity": "4",
            "price": "20",
            "amount": "80",
        }
        expected_label = "NPS Tier I · ******0041"
    before = counts(conn)
    with client_for(cfg, conn) as client:
        payload: dict[str, object] = {
            "pan": OTHER_PAN,
            "quantity": "4",
            "price": "100",
            "amount": "400",
            **body,
        }
        r = manual(client, **payload)
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert f"Account {expected_label} belongs to PAN ******234F" in detail
        assert "******111Q" in detail
        assert PAN not in detail and OTHER_PAN not in detail
        assert PRAN not in detail
    assert counts(conn) == before
    accounts = active_accounts(conn)
    assert len(accounts) == 1 and accounts[0][4] == PAN
    conn.close()


NPS_ENTRY: dict[str, object] = {
    "kind": "nps",
    "pran": PRAN,
    "name": "SBI NPS Scheme E Tier I",
    "isin": None,
    "ticker": None,
    "account_external_id": None,
    "scheme_code": "SM001003",
    "pension_fund_manager": "SBI Pension Funds",
    "asset_class": "E",
    "nps_tier": "I",
    "price": "20",
    "amount": "80",
}


@pytest.mark.parametrize("kind", ["demat", "folio", "pran"])
def test_manual_entry_is_refused_after_the_account_went_to_another_person(
    tmp_path: Path, kind: str
) -> None:
    """The chosen PAN counts, not the PAN an earlier file named for the account."""
    cfg, conn = setup(tmp_path)
    raw = b"%PDF-1.4 owner-change"
    body: dict[str, object]
    if kind == "demat":
        model = _demat_cas(
            "2026-04-30",
            bo_id="1208160012345678",
            owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
            shares=10,
        )
        import_file(conn, cfg, raw, "demat.pdf", pan=PAN, cas_model=model)
        body, isin = {"account_external_id": "1208160012345678", "amount": "400"}, HDFC
    elif kind == "folio":
        model = _summary_cas("2026-04-30", "12345678/90", 10, pan=PAN)
        import_file(conn, cfg, raw, "folio.pdf", pan=PAN, cas_model=model)
        body, isin = (
            {
                "kind": "mutual_fund",
                "isin": FUND_ISIN,
                "ticker": "PPFAS",
                "name": "Made Up Fund",
                "account_external_id": "12345678/90",
                "amount": "400",
            },
            FUND_ISIN,
        )
    else:
        header = (
            "account,pan,kind,scheme_code,name,event_type,trade_date,quantity,price,amount,"
            "fees,nps_tier,pension_fund_manager,asset_class\n"
        )
        row = (
            f"{PRAN},{PAN},nps,SM001003,SBI NPS Scheme E Tier I,BUY,2026-04-01,10,20,200,"
            "0,I,SBI Pension Funds,E\n"
        )
        import_file(conn, cfg, (header + row).encode(), "nps.csv", pan=PAN)
        body, isin = dict(NPS_ENTRY), ""

    (account_id, *_rest, owner), = active_accounts(conn)
    assert owner == PAN
    with client_for(cfg, conn) as client:
        moved = client.post(
            f"/api/settings/accounts/{account_id}/reassign-pan",
            json={"owner_pan": OTHER_PAN},
            headers=ORIGIN,
        )
        assert moved.status_code == 200, moved.text
        accounts, before = active_accounts(conn), counts(conn)
        refused = manual(client, pan=PAN, quantity="4", trade_date="2026-05-10", **body)
        assert refused.status_code == 400, refused.text
        detail = refused.json()["detail"]
        assert "belongs to PAN ******111Q, but this entry is for PAN ******234F" in detail
        assert "file" not in detail
        assert PAN not in detail and OTHER_PAN not in detail and PRAN not in detail
        assert counts(conn) == before and active_accounts(conn) == accounts
        # The present owner can still add to it.
        added = manual(client, pan=OTHER_PAN, quantity="4", trade_date="2026-05-10", **body)
        assert added.status_code == 200, added.text
    assert active_accounts(conn) == accounts
    if isin:
        assert units(conn, isin, OTHER_PAN) == Decimal("14")
        assert units(conn, isin, PAN) == Decimal("0")
    conn.close()


@pytest.mark.parametrize("typed", ["1208160012345678", " 12081600 12345678 "])
def test_depository_number_is_recognised_without_the_depository(
    tmp_path: Path, typed: str
) -> None:
    cfg, conn = setup(tmp_path)
    model = _demat_cas(
        "2026-04-30",
        bo_id="1208160012345678",
        owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
        shares=10,
    )
    import_file(conn, cfg, b"%PDF-1.4 number", "demat.pdf", pan=PAN, cas_model=model)
    accounts, before = active_accounts(conn), counts(conn)
    with client_for(cfg, conn) as client:
        other = manual(
            client, pan=OTHER_PAN, account_external_id=typed, quantity="4", amount="400",
            trade_date="2026-05-10",
        )
        assert other.status_code == 400, other.text
        assert counts(conn) == before
        own = manual(
            client, pan=PAN, account_external_id=typed, quantity="4", amount="400",
            trade_date="2026-05-10",
        )
        assert own.status_code == 200, own.text
    assert active_accounts(conn) == accounts
    assert units(conn, HDFC, PAN) == Decimal("14")
    conn.close()


@pytest.mark.parametrize("institution", [None, "Made Up Broking"])
def test_typed_name_finds_this_persons_account_of_a_file(
    tmp_path: Path, institution: str | None
) -> None:
    """Review of PR #157: the entry went to a new account and the gain was wrong."""
    cfg, conn = setup(tmp_path)
    raw = chavanni(
        equity_row("HOME-1", PAN, "10", "2024-04-10", institution=institution),
        equity_row("HOME-1", PAN, "10", "2025-06-10", institution=institution, event_type="SELL"),
        header=csv_header(institution=institution is not None),
    )
    import_file(conn, cfg, raw, "a.csv", pan=PAN)
    accounts = active_accounts(conn)
    with client_for(cfg, conn) as client:
        r = manual(
            client, account_external_id="home-1", price="50", amount="500", trade_date="2023-04-10"
        )
        assert r.status_code == 200, r.text
    assert active_accounts(conn) == accounts
    rep = replay_lots(load_ledger(conn))
    assert [lot.acq_date.isoformat() for lot in rep.open_lots] == ["2024-04-10"]
    conn.close()


def test_file_after_manual_entry_uses_the_same_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        assert manual(client).status_code == 200
        assert manual(client, pan=OTHER_PAN, quantity="4", amount="400").status_code == 200
    accounts = active_accounts(conn)
    raw = chavanni(
        equity_row("HOME-1", PAN, "2", "2026-05-10"),
        equity_row("HOME-1", OTHER_PAN, "3", "2026-05-10"),
    )
    import_file(conn, cfg, raw, "both.csv")
    assert active_accounts(conn) == accounts
    assert units(conn, HDFC, PAN) == Decimal("12")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("7")
    conn.close()


def test_two_own_accounts_with_one_name_are_chosen_from_the_list(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    for number, institution in enumerate(("Broking A", "Broking B"), start=1):
        raw = chavanni(
            equity_row("HOME-1", PAN, "10", f"2026-04-1{number}", institution=institution),
            header=csv_header(institution=True),
        )
        import_file(conn, cfg, raw, f"{number}.csv", pan=PAN)
    accounts, before = active_accounts(conn), counts(conn)
    with client_for(cfg, conn) as client:
        unclear = manual(client, quantity="4", amount="400", trade_date="2026-05-10")
        assert unclear.status_code == 400, unclear.text
        assert "Broking A · HOME-1, Broking B · HOME-1" in unclear.json()["detail"]
        assert PAN not in unclear.json()["detail"]
        assert counts(conn) == before
        picked = manual(
            client, quantity="4", amount="400", trade_date="2026-05-10",
            account_external_id=None, account_id=str(accounts[1][0]),
        )
        assert picked.status_code == 200, picked.text
        assert picked.json()["account_id"] == accounts[1][0]
    assert active_accounts(conn) == accounts
    conn.close()


FUND_ENTRY: dict[str, object] = {
    "kind": "mutual_fund", "isin": FUND_ISIN, "ticker": None, "name": "Made Up Fund",
    "price": "50", "amount": "500", "trade_date": "2023-04-10",
}


@pytest.mark.parametrize("number", ["12345678", "12345678/90"])
def test_folio_number_of_several_own_accounts_is_chosen_from_the_list(
    tmp_path: Path, number: str
) -> None:
    """Fix check of PR #157: the entry went into the folio although a broker account held it."""
    cfg, conn = setup(tmp_path)
    # An equity row under the same number makes the broker account; a mutual-fund CSV row with
    # a folio number now goes to a folio account, the same as a hand entry.
    raw = chavanni(
        equity_row(number, PAN, "10", "2024-04-10", kind="equity", isin=FUND_ISIN, ticker="",
                   name="Made Up Fund"),
    )
    import_file(conn, cfg, raw, "broker.csv", pan=PAN)
    model = _summary_cas("2026-04-30", number, 7, pan=PAN, isin=HDFC_FUND_ISIN)
    import_file(conn, cfg, b"%PDF-1.4 same-number", "cas.pdf", pan=PAN, cas_model=model)
    accounts = active_accounts(conn)
    assert len(accounts) == 2
    with client_for(cfg, conn) as client:
        # Only the broker account holds funds of this fund house.
        r = manual(client, **{**FUND_ENTRY, "account_external_id": number})
        assert r.status_code == 200, r.text
        assert r.json()["account_kind"] == "demat"
        r = manual(client, **{**FUND_ENTRY, "account_external_id": number, "isin": HDFC_FUND_ISIN})
        assert r.status_code == 200, r.text
        assert r.json()["account_kind"] == "mf_folio"
        before = counts(conn)
        for isin in (None, "INF200K01234"):
            r = manual(client, **{**FUND_ENTRY, "account_external_id": number, "isin": isin})
            assert r.status_code == 400, r.text
            assert "more than one account called" in r.json()["detail"]
        assert counts(conn) == before
    assert active_accounts(conn) == accounts
    conn.close()


def test_folio_number_at_two_fund_houses_follows_the_isin(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'A', 1, '2026-01-01')",
            (PAN,),
        )
        for institution in ("HDFC Mutual Fund", "PPFAS Mutual Fund"):
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, "
                "owner_confirmed_at, status, created_at) VALUES "
                "('mf_folio', ?, '12345678', ?, 'single', '2026-01-01', 'active', '2026-01-01')",
                (institution, PAN),
            )
    hdfc, ppfas = (a[0] for a in active_accounts(conn))
    with client_for(cfg, conn) as client:
        for account_id, isin in ((hdfc, HDFC_FUND_ISIN), (ppfas, FUND_ISIN)):
            first = manual(client, **{**FUND_ENTRY, "isin": isin, "account_id": account_id})
            assert first.status_code == 200, first.text
        for account_id, isin in ((hdfc, HDFC_FUND_ISIN), (ppfas, FUND_ISIN)):
            r = manual(
                client,
                **{**FUND_ENTRY, "isin": isin, "account_external_id": "12345678",
                   "trade_date": "2024-04-10"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["account_id"] == account_id
    conn.close()


def test_picked_account_must_fit_the_person_and_the_asset(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    epf = {
        "kind": "epf", "event_type": "CONTRIBUTION", "isin": None, "ticker": None,
        "name": "Employees Provident Fund", "quantity": "1", "price": "1", "amount": "1000",
    }
    with client_for(cfg, conn) as client:
        shares = manual(client).json()["account_id"]
        fund = manual(client, **epf).json()["account_id"]
        accounts, before = active_accounts(conn), counts(conn)
        for pan, account_id, extra in (
            (OTHER_PAN, shares, {}),
            (PAN, fund, {}),
            (PAN, shares, epf),
            (PAN, 9999, {}),
        ):
            r = manual(client, pan=pan, account_id=account_id, **extra)
            assert r.status_code == 400, r.text
            assert counts(conn) == before and active_accounts(conn) == accounts
    conn.close()


def test_spaces_around_an_account_name_do_not_make_a_second_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        first = manual(client)
        second = manual(client, account_external_id="  HOME-1 ", trade_date="2026-04-11")
        blank = manual(client, account_external_id="   ", trade_date="2026-04-12")
    assert first.json()["account_id"] == second.json()["account_id"]
    assert blank.json()["account_external_id"] == "MANUAL-234F"
    conn.close()


def test_manual_folio_with_default_institution_still_refuses_other_pan(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = b"%PDF-1.4 folio-manual-default"
    model = _summary_cas("2026-04-30", "12345678/90", 10, pan=PAN)
    import_file(conn, cfg, raw, "folio.pdf", pan=PAN, cas_model=model)
    before = counts(conn)
    with client_for(cfg, conn) as client:
        r = manual(
            client,
            pan=OTHER_PAN,
            kind="mutual_fund",
            isin=FUND_ISIN,
            ticker="PPFAS",
            name="Made Up Fund",
            account_external_id="12345678/90",
            quantity="4",
            amount="400",
        )
        assert r.status_code == 400, r.text
        assert "belongs to PAN ******234F" in r.json()["detail"]
        assert "******111Q" in r.json()["detail"]
    assert counts(conn) == before
    conn.close()


# --------------------------------------------------------------------------------------
# File after manual entry and the other way round, undo, edit/delete
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("file_first", [False, True])
def test_file_and_manual_entry_same_account_for_same_person(
    tmp_path: Path, file_first: bool
) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni(
        equity_row("HOME-1", PAN, "10", "2026-04-10", institution="Manual"),
        header=csv_header(institution=True),
    )
    with client_for(cfg, conn) as client:
        if file_first:
            import_file(conn, cfg, raw, "asha.csv", pan=PAN)
            r = manual(client, pan=PAN, account_institution="Manual", quantity="4", amount="400", trade_date="2026-05-10")
            assert r.status_code == 200, r.text
        else:
            r = manual(client, pan=PAN, account_institution="Manual", quantity="4", amount="400", trade_date="2026-05-10")
            assert r.status_code == 200, r.text
            import_file(conn, cfg, raw, "asha.csv", pan=PAN)
    assert len(active_accounts(conn)) == 1
    assert units(conn, HDFC, PAN) == Decimal("14")
    assert r.json()["account_id"] == active_accounts(conn)[0][0]
    conn.close()


@pytest.mark.parametrize("file_first", [False, True])
def test_epf_file_and_manual_entry_same_account_for_same_person(
    tmp_path: Path, file_first: bool
) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni(
        ("EPF-1", PAN, "epf", "", "", "EPF", "CONTRIBUTION", "2026-04-06", "1", "1", "1000", "0"),
    )
    with client_for(cfg, conn) as client:
        if file_first:
            import_file(conn, cfg, raw, "epf.csv", pan=PAN)
            r = manual(
                client, pan=PAN, kind="epf", account_institution="Manual", account_external_id="EPF-1",
                ticker="", isin=None, name="EPF", event_type="CONTRIBUTION",
                quantity="1", price="1", amount="400",
            )
            assert r.status_code == 200, r.text
        else:
            r = manual(
                client, pan=PAN, kind="epf", account_institution="Manual", account_external_id="EPF-1",
                ticker="", isin=None, name="EPF", event_type="CONTRIBUTION",
                quantity="1", price="1", amount="400",
            )
            assert r.status_code == 200, r.text
            import_file(conn, cfg, raw, "epf.csv", pan=PAN)
    assert len(active_accounts(conn)) == 1
    total = conn.execute(
        "SELECT SUM(CAST(le.amount AS REAL)) FROM ledger_events le JOIN accounts a ON a.id = le.account_id "
        "WHERE le.event_type != 'REVERSAL' AND a.owner_pan = ?",
        (__import__("chavanni.core.pans", fromlist=["pan_db_value"]).pan_db_value(conn, PAN),),
    ).fetchone()[0]
    assert total == 1400.0
    conn.close()


def test_undo_of_file_after_manual_entry_keeps_manual_in_same_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r = manual(client, pan=PAN, account_institution="Manual", quantity="4", amount="400", trade_date="2026-05-10")
        assert r.status_code == 200, r.text
        raw = chavanni(
            equity_row("HOME-1", PAN, "10", "2026-04-10", institution="Manual"),
            header=csv_header(institution=True),
        )
        _, res = import_file(conn, cfg, raw, "asha.csv", pan=PAN)
        assert units(conn, HDFC, PAN) == Decimal("14")
        reverse_import(conn, res.import_file_id)
    assert units(conn, HDFC, PAN) == Decimal("4")
    assert len(active_accounts(conn)) == 1
    assert r.json()["account_id"] == active_accounts(conn)[0][0]
    conn.close()


def test_edit_and_delete_never_move_an_entry_to_another_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r1 = manual(client, pan=PAN, quantity="10", amount="1000")
        r2 = manual(client, pan=OTHER_PAN, quantity="4", amount="400")
        assert r1.status_code == 200 and r2.status_code == 200
        ev_id = int(r1.json()["event_id"])
        acc_id = int(r1.json()["account_id"])
        other_acc_id = int(r2.json()["account_id"])
        # Edit A's row while B's same-named account exists.
        r = client.patch(
            f"/api/events/{ev_id}",
            json={"quantity": "12", "amount": "1200", "price": "100"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        new_id = int(r.json()["id"])
        assert int(
            conn.execute("SELECT account_id FROM ledger_events WHERE id = ?", (new_id,)).fetchone()[0]
        ) == acc_id
        # Even if the account's owner is changed, editing and deleting stay on that account.
        from chavanni.core.pans import pan_db_value

        with write_tx(conn):
            conn.execute(
                "UPDATE accounts SET owner_pan = ? WHERE id = ?",
                (pan_db_value(conn, OTHER_PAN), acc_id),
            )
        r = client.patch(
            f"/api/events/{new_id}",
            json={"quantity": "13", "amount": "1300", "price": "100"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        newest_id = int(r.json()["id"])
        assert int(
            conn.execute("SELECT account_id FROM ledger_events WHERE id = ?", (newest_id,)).fetchone()[0]
        ) == acc_id
        r = client.delete(f"/api/events/{newest_id}", headers=ORIGIN)
        assert r.status_code == 200, r.text
        assert int(
            conn.execute(
                "SELECT account_id FROM ledger_events WHERE event_type = 'REVERSAL' AND related_event_id = ?",
                (newest_id,),
            ).fetchone()[0]
        ) == acc_id
    acc_ids = {a[0] for a in active_accounts(conn)}
    assert acc_ids == {acc_id, other_acc_id}
    conn.close()


def test_manual_folio_at_another_unnamed_fund_house_gets_own_folio(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    import_file(
        conn,
        cfg,
        b"%PDF-1.4 first-house",
        "first-house.pdf",
        pan=PAN,
        cas_model=_mf_pseudo_cas("2026-04-30", "12345678", 10, pan=PAN, isin=FUND_ISIN),
    )
    with client_for(cfg, conn) as client:
        r = manual(
            client,
            pan=OTHER_PAN,
            kind="mutual_fund",
            isin=HDFC_FUND_ISIN,
            ticker="",
            name="Other House Fund",
            account_institution="Mutual Fund",
            account_external_id="12345678",
            quantity="4",
            amount="400",
        )
        assert r.status_code == 200, r.text
        assert r.json()["account_kind"] == "mf_folio"
        assert r.json()["account_institution"] == "Mutual Fund (111Q)"
        assert r.json()["account_external_id"] == "12345678"
        # A later manual entry for the same person finds that own folio again.
        r2 = manual(
            client,
            pan=OTHER_PAN,
            kind="mutual_fund",
            isin=HDFC_FUND_ISIN,
            ticker="",
            name="Other House Fund",
            account_institution="Mutual Fund",
            account_external_id="12345678",
            quantity="6",
            amount="600",
            trade_date="2026-05-10",
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["account_id"] == r.json()["account_id"]
    assert units(conn, FUND_ISIN, PAN) == Decimal("10")
    assert units(conn, HDFC_FUND_ISIN, OTHER_PAN) == Decimal("10")
    assert len(active_accounts(conn)) == 2
    conn.close()


# --------------------------------------------------------------------------------------
# Archive round trip
# --------------------------------------------------------------------------------------


def test_fixed_deposit_manual_and_csv_movements_share_one_balance(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    fd = {
        "kind": "fixed_deposit",
        "account_external_id": "Example Bank",
        "ticker": None,
        "isin": None,
        "name": "Example Bank FD 1",
        "quantity": "1",
        "price": "1",
    }
    raw = chavanni(
        (
            "Example Bank", PAN, "fixed_deposit", "", "", "Example Bank FD 1",
            "INTEREST", "2026-07-10", "", "", "1750", "",
        )
    )
    with conn, client_for(cfg, conn) as client:
        principal = manual(client, **fd, event_type="CONTRIBUTION", amount="100000")
        assert principal.status_code == 200, principal.text
        assert principal.json()["account_kind"] == "fixed_income"
        instrument_id = principal.json()["instrument_id"]
        _, interest_import = import_file(conn, cfg, raw, "interest.csv", pan=PAN)
        assert interest_import.inserted_events == 1

        holding, = client.get("/api/holdings?bucket=fixed_gold").json()
        assert holding["instrument_id"] == instrument_id
        assert holding["kind"] == "fixed_deposit"
        assert Decimal(holding["market_value"]) == Decimal("101750")
        assert Decimal(holding["cost_basis"]) == Decimal("100000")
        assert holding["price_source"] == "ledger"

        income = client.get("/api/income?fy=2026-27").json()
        assert Decimal(income["gross_interest"]) == Decimal("1750")
        assert Decimal(income["exempt_interest"]) == Decimal(0)
        interest_id = conn.execute(
            "SELECT id FROM ledger_events WHERE event_type = 'INTEREST'"
        ).fetchone()[0]
        bad_edit = client.patch(f"/api/events/{interest_id}", json={"event_type": "SELL"}, headers=ORIGIN)
        assert bad_edit.status_code == 400
        corrected = client.patch(f"/api/events/{interest_id}", json={"amount": "1800"}, headers=ORIGIN)
        assert corrected.status_code == 200, corrected.text

        withdrawal = manual(
            client, **fd, event_type="WITHDRAWAL", trade_date="2026-07-10", amount="101800"
        )
        assert withdrawal.status_code == 200, withdrawal.text
        assert client.get("/api/holdings").json() == []
        state = replay_lots(load_ledger(conn)).cash_balances[
            (principal.json()["account_id"], instrument_id)
        ]
        assert state.balance == Decimal(0)
        assert state.over_withdrawn_event_ids == set()
        assert state.returns_unknown is False
        assert len(active_accounts(conn)) == 1

        archive = export_ledger_archive(conn)
    conn.close()

    dst, dst_conn = setup(tmp_path / "restore")
    with dst_conn:
        preview = preview_import(dst_conn, archive, "chavanni_ledger.zip")
        commit_import(dst_conn, dst, preview, archive)
        restored, = replay_lots(load_ledger(dst_conn)).cash_balances.values()
        assert restored.total_contributions == Decimal("100000")
        assert restored.total_withdrawals == Decimal("101800")
        assert restored.balance == Decimal(0)
    dst_conn.close()


@pytest.mark.parametrize(
    ("event_type", "isin", "amount", "fees", "error"),
    [
        ("BUY", "", "1000", "0", "Fixed deposits support"),
        ("CONTRIBUTION", HDFC, "1000", "0", "leave ISIN and ticker blank"),
        ("CONTRIBUTION", "", "", "0", "recorded amount"),
        ("WITHDRAWAL", "", "0", "0", "greater than zero"),
        ("INTEREST", "", "1000", "1", "separate fee"),
    ],
)
def test_fixed_deposit_csv_requires_supported_recorded_movements(
    event_type: str, isin: str, amount: str, fees: str, error: str,
) -> None:
    raw = chavanni(
        ("Example Bank", PAN, "fixed_deposit", isin, "", "Example Bank FD 1",
         event_type, "2026-04-10", "", "", amount, fees)
    )
    with pytest.raises(IngestionError, match=error):
        parse_chavanni_csv(raw)


def test_fixed_deposit_interest_alone_does_not_imply_known_principal(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni(
        ("Example Bank", PAN, "fixed_deposit", "", "", "Example Bank FD 2",
         "INTEREST", "2026-07-10", "", "", "1750", "")
    )
    with conn:
        import_file(conn, cfg, raw, "interest.csv", pan=PAN)
        holding, = compute_holdings(load_ledger(conn))
        assert holding.cost_basis is None
        assert holding.xirr_pct is None
        assert "no recorded principal" in holding.quality_note
    conn.close()


def test_archive_round_trip_keeps_same_named_manual_accounts(tmp_path: Path) -> None:
    src, src_conn = setup(tmp_path / "src")
    with client_for(src, src_conn) as client:
        r1 = manual(client, pan=PAN, quantity="10", amount="1000")
        r2 = manual(client, pan=OTHER_PAN, quantity="4", amount="400")
        assert r1.status_code == 200 and r2.status_code == 200
    src_accounts = active_accounts(src_conn)
    archive = export_ledger_archive(src_conn)
    src_conn.close()

    dst, dst_conn = setup(tmp_path / "dst")
    try:
        prev = preview_import(dst_conn, archive, "chavanni_ledger.zip")
        commit_import(dst_conn, dst, prev, archive)
        assert active_accounts(dst_conn) == src_accounts
        assert units(dst_conn, HDFC, PAN) == Decimal("10")
        assert units(dst_conn, HDFC, OTHER_PAN) == Decimal("4")
    finally:
        dst_conn.close()


# --------------------------------------------------------------------------------------
# Random: manual entries mixed with files, units per person against a plain sum
# --------------------------------------------------------------------------------------


def test_random_manual_entries_mixed_with_files_add_up_per_person(tmp_path: Path) -> None:
    rng = random.Random(153)
    pans = [PAN, OTHER_PAN, SAME_LAST_PAN]
    names = ["HOME-1", "HOME-2", ""]
    for seq in range(2):
        cfg, conn = setup(tmp_path / f"rand{seq}")
        expected = {pan: Decimal("0") for pan in pans}
        active_files: list[tuple[int, dict[str, Decimal]]] = []
        with client_for(cfg, conn) as client:
            for step in range(24):
                choice = rng.choice(["manual", "file", "family", "undo"])
                if choice == "manual":
                    pan = rng.choice(pans)
                    name = rng.choice(names)
                    qty = Decimal(rng.randint(1, 5))
                    r = manual(
                        client,
                        pan=pan,
                        account_institution="Manual",
                        account_external_id=name or None,
                        quantity=str(qty),
                        amount=str(qty * 100),
                        trade_date=f"2026-{4 + (step % 8):02d}-{(step % 27) + 1:02d}",
                    )
                    assert r.status_code == 200, (seq, step, r.text)
                    expected[pan] += qty
                elif choice == "file":
                    pan = rng.choice(pans)
                    name = rng.choice([n for n in names if n])
                    qty = Decimal(rng.randint(1, 5))
                    raw = chavanni(
                        equity_row(name, pan, str(qty), f"2026-{4 + (step % 8):02d}-{(step % 27) + 1:02d}", institution="Manual"),
                        header=csv_header(institution=True),
                    )
                    _, res = import_file(conn, cfg, raw, f"f{seq}-{step}.csv", pan=pan)
                    active_files.append((res.import_file_id, {pan: qty}))
                    expected[pan] += qty
                elif choice == "family":
                    name = rng.choice([n for n in names if n])
                    p1, p2 = rng.sample(pans, 2)
                    q1, q2 = Decimal(rng.randint(1, 5)), Decimal(rng.randint(1, 5))
                    day = f"2026-{4 + (step % 8):02d}-{(step % 27) + 1:02d}"
                    raw = chavanni(
                        equity_row(name, p1, str(q1), day, institution="Manual"),
                        equity_row(name, p2, str(q2), day, institution="Manual"),
                        header=csv_header(institution=True),
                    )
                    _, res = import_file(conn, cfg, raw, f"fam{seq}-{step}.csv")
                    active_files.append((res.import_file_id, {p1: q1, p2: q2}))
                    expected[p1] += q1
                    expected[p2] += q2
                elif active_files:
                    idx = rng.randrange(len(active_files))
                    import_id, added = active_files.pop(idx)
                    reverse_import(conn, import_id)
                    for pan, qty in added.items():
                        expected[pan] -= qty
                for pan in pans:
                    assert units(conn, HDFC, pan) == expected[pan], (
                        seq,
                        step,
                        choice,
                        pan,
                        expected,
                    )
        # No account of one person holds another person's rows.
        bad = conn.execute(
            "SELECT count(*) FROM ledger_events le JOIN accounts a ON a.id = le.account_id "
            "WHERE le.event_type != 'REVERSAL' AND a.owner_pan IS NOT NULL "
            "AND le.account_id NOT IN (SELECT id FROM accounts WHERE owner_pan = a.owner_pan)"
        ).fetchone()[0]
        assert bad == 0
        conn.close()


def _fd_row(event_type: str, day: str, amount: str, reference: str = "", *, name: str = "Term deposit"):
    return ("Example Bank", PAN, "fixed_deposit", "", "", name, event_type, day, "", "", amount, "", reference)


_FD_HEADER = CHAVANNI_HEADER.strip() + ",fd_reference\n"


def _fd_manual(client, amount: str, **kwargs):
    return manual(client, **{
        "kind": "fixed_deposit", "account_external_id": "Example Bank", "name": "Term deposit",
        "isin": None, "ticker": None, "quantity": "1", "price": "1",
        "amount": amount, "event_type": "CONTRIBUTION", **kwargs,
    })


def test_fd_rolling_csv_imports_only_new_movements_and_flags_a_corrected_amount(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with conn, client_for(cfg, conn) as client:
        first = _fd_manual(client, "10000", fd_reference="001234-AB").json()
        second = _fd_manual(client, "10000", fd_reference="005678-CD").json()
        assert first["instrument_id"] != second["instrument_id"]
        assert first["account_id"] == second["account_id"]

        principal = _fd_row("CONTRIBUTION", "2026-04-10", "10000", "00 1234-ab", name="Bank label")
        interest = _fd_row("INTEREST", "2026-05-10", "100", "001234-AB")
        other = _fd_row("INTEREST", "2026-05-10", "100", "005678-CD")
        raw = chavanni(principal, interest, other, header=_FD_HEADER)
        preview, result = import_file(conn, cfg, raw, "may.csv", pan=PAN)
        assert (preview.duplicate_count, result.inserted_events) == (1, 2)

        new_interest = _fd_row("INTEREST", "2026-06-10", "110", "001234-ab")
        update = chavanni(principal, interest, other, new_interest, header=_FD_HEADER)
        preview, result = import_file(conn, cfg, update, "june.csv", pan=PAN)
        assert (preview.duplicate_count, preview.conflict_count, result.inserted_events) == (3, 0, 1)

        corrected = _fd_row("INTEREST", "2026-06-10", "115", "001234-ab")
        revision = chavanni(principal, interest, other, corrected, header=_FD_HEADER)
        preview = preview_import(conn, revision, "june-corrected.csv")
        assert (preview.duplicate_count, preview.conflict_count, preview.new_count) == (3, 1, 0)
        assert preview.diff_events[3].status == "conflict"
        commit_import(conn, cfg, preview, revision, conflict_resolutions={3: "replace_existing"})
        holdings = {h["instrument_id"]: h for h in client.get("/api/holdings").json()}
        assert Decimal(holdings[first["instrument_id"]]["market_value"]) == Decimal("10215")
        assert Decimal(holdings[second["instrument_id"]]["market_value"]) == Decimal("10100")
        assert "001234-AB" not in str(holdings)
    conn.close()


def test_fd_attach_reference_and_terms_keeps_manual_and_csv_history(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    old_row = _fd_row("CONTRIBUTION", "2026-04-10", "75000")
    with conn, client_for(cfg, conn) as client:
        import_file(conn, cfg, chavanni(old_row, header=_FD_HEADER), "principal.csv", pan=PAN)
        principal = conn.execute("SELECT id, account_id, instrument_id FROM ledger_events").fetchone()
        instrument_id = principal["instrument_id"]
        url = f"/api/fixed-deposits/{instrument_id}"
        response = client.patch(url, json={
            "account_id": principal["account_id"], "reference": "0002349-RX",
            "rate_pct": "7.250", "maturity_date": "2029-04-10",
        }, headers=ORIGIN)
        assert response.status_code == 200, response.text
        assert response.json()["instrument_id"] == instrument_id
        new_row = _fd_row("CONTRIBUTION", "2026-04-10", "75000", "0002349-RX", name="New label")
        interest = _fd_row("INTEREST", "2026-05-10", "500", "0002349-rx")
        p, result = import_file(conn, cfg, chavanni(new_row, interest, header=_FD_HEADER), "with-reference.csv", pan=PAN)
        assert (p.duplicate_count, result.inserted_events) == (1, 1)
        target = _fd_manual(client, "100", event_type="WITHDRAWAL", trade_date="2026-06-10",
                            fd_instrument_id=instrument_id, account_id=principal["account_id"])
        assert target.status_code == 200, target.text
        detail = client.get(f"/api/holdings/{instrument_id}").json()
        fd, = detail["fixed_deposits"]
        assert fd["reference_masked"] == "••••9-RX"
        assert (fd["rate_pct"], fd["maturity_date"]) == ("7.25", "2029-04-10")
        assert [Decimal(fd[name]) for name in ("principal", "interest_credited", "withdrawals", "balance")] == [
            Decimal("75000"), Decimal("500"), Decimal("100"), Decimal("75400"),
        ]
        assert "0002349-RX" not in str(detail)
        archive = export_ledger_archive(conn)
    conn.close()

    dst, restored = setup(tmp_path / "restored")
    with restored, client_for(dst, restored) as client:
        preview = preview_import(restored, archive, "ledger.zip")
        commit_import(restored, dst, preview, archive)
        fd, = client.get(f"/api/holdings/{instrument_id}").json()["fixed_deposits"]
        assert fd["reference_masked"] == "••••9-RX"
        assert Decimal(fd["balance"]) == Decimal("75400")
    restored.close()


def test_fd_reread_keeps_edited_reference_terms_and_manual_rows(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    # 1) Unnumbered CSV -> add reference, rate, maturity + manual interest -> re-read keeps one FD.
    raw_unnumbered = chavanni(_fd_row("CONTRIBUTION", "2026-04-10", "10100"), header=_FD_HEADER)
    with conn, client_for(cfg, conn) as client:
        _, imported = import_file(conn, cfg, raw_unnumbered, "fd-unnumbered.csv", pan=PAN)
        row = conn.execute("SELECT account_id, instrument_id FROM ledger_events").fetchone()
        iid, acc_id = int(row["instrument_id"]), int(row["account_id"])
        assert client.patch(
            f"/api/fixed-deposits/{iid}",
            json={"account_id": acc_id, "reference": "FD-99001", "rate_pct": "7.25", "maturity_date": "2029-04-10"},
            headers=ORIGIN,
        ).status_code == 200
        assert _fd_manual(
            client, "150", event_type="INTEREST", trade_date="2026-07-10",
            fd_instrument_id=iid, account_id=acc_id,
        ).status_code == 200

        reread, raw, context = reread_import_preview(conn, cfg, imported.import_file_id)
        assert context.nothing_changes is True
        commit_reread_import(conn, cfg, reread, raw, context)
        holdings = client.get("/api/holdings").json()
        assert len(holdings) == 1
        assert holdings[0]["instrument_id"] == iid
        assert Decimal(holdings[0]["market_value"]) == Decimal("10250")
        fd, = client.get(f"/api/holdings/{iid}").json()["fixed_deposits"]
        assert (fd["reference_masked"], fd["rate_pct"], fd["maturity_date"]) == ("••••9001", "7.25", "2029-04-10")

        # 2) Change reference -> re-read still pins to same FD.
        assert client.patch(
            f"/api/fixed-deposits/{iid}",
            json={"account_id": acc_id, "reference": "FD-88002"},
            headers=ORIGIN,
        ).status_code == 200
        reread, raw, context = reread_import_preview(conn, cfg, imported.import_file_id)
        assert context.nothing_changes is True
        commit_reread_import(conn, cfg, reread, raw, context)
        fd, = client.get(f"/api/holdings/{iid}").json()["fixed_deposits"]
        assert (fd["reference_masked"], fd["rate_pct"], fd["maturity_date"]) == ("••••8002", "7.25", "2029-04-10")

        # 3) Clear reference -> re-read still keeps the cleared reference and terms.
        assert client.patch(
            f"/api/fixed-deposits/{iid}",
            json={"account_id": acc_id, "reference": None},
            headers=ORIGIN,
        ).status_code == 200
        reread, raw, context = reread_import_preview(conn, cfg, imported.import_file_id)
        assert context.nothing_changes is True
        commit_reread_import(conn, cfg, reread, raw, context)
        fd, = client.get(f"/api/holdings/{iid}").json()["fixed_deposits"]
        assert (fd["reference_masked"], fd["rate_pct"], fd["maturity_date"]) == (None, "7.25", "2029-04-10")
        assert len(client.get("/api/holdings").json()) == 1
    conn.close()


def test_fd_deleted_or_undone_frees_reference_and_keeps_ignore_behavior(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with conn, client_for(cfg, conn) as client:
        first = _fd_manual(
            client, "50000", fd_reference="FD-REUSE1", fd_rate_pct="7.5", fd_maturity_date="2028-04-10",
        ).json()
        assert client.delete(f"/api/events/{first['event_id']}", headers=ORIGIN).status_code == 200
        # Deleted FD is 404 on PATCH and does not leak old terms into a new FD with the same reference.
        assert client.patch(
            f"/api/fixed-deposits/{first['instrument_id']}",
            json={"account_id": first["account_id"], "rate_pct": "6.5"},
            headers=ORIGIN,
        ).status_code == 404
        recreated = _fd_manual(client, "25000", fd_reference="FD-REUSE1").json()
        assert recreated["instrument_id"] != first["instrument_id"]
        fd, = client.get(f"/api/holdings/{recreated['instrument_id']}").json()["fixed_deposits"]
        assert (fd["rate_pct"], fd["maturity_date"]) == (None, None)

        # Removing an FD with ignore_future_imports still ignores re-imports of that deposit.
        assert client.post(
            f"/api/instruments/{recreated['instrument_id']}/remove",
            json={"ignore_future_imports": True},
            headers=ORIGIN,
        ).status_code == 200
        raw = chavanni(_fd_row("INTEREST", "2026-07-10", "500", "FD-REUSE1"), header=_FD_HEADER)
        preview = preview_import(conn, raw, "ignored-fd.csv")
        assert (preview.new_count, preview.duplicate_count) == (0, 1)
        assert "Ignored instrument" in preview.diff_events[0].reason
    conn.close()


def test_fd_past_maturity_or_stale_interest_marked_estimated_and_hides_xirr(tmp_path: Path) -> None:
    from chavanni.core.ledger.fixed_deposits import masked_reference

    assert masked_reference("") is None
    assert masked_reference("FD1") == "••••"
    assert masked_reference("FD01") == "••••"
    assert masked_reference("FD001") == "••••01"
    assert masked_reference("FD-0001") == "••••0001"

    cfg, conn = setup(tmp_path)
    with conn, client_for(cfg, conn) as client:
        # Maturity before deposit date is rejected both on creation and on edit.
        bad = _fd_manual(
            client, "100000", trade_date="2025-04-10", fd_reference="FD-MAT1",
            fd_rate_pct="7", fd_maturity_date="2025-01-01",
        )
        assert bad.status_code == 400
        assert "Maturity date" in bad.json()["detail"]

        # Past-maturity FD (from 2023, matured Jan 2025): estimated, XIRR hidden, surfaced in Data Health.
        matured = _fd_manual(
            client, "100000", trade_date="2023-01-10", fd_reference="FD-MAT1",
            fd_rate_pct="7", fd_maturity_date="2025-01-10",
        ).json()
        bad_patch = client.patch(
            f"/api/fixed-deposits/{matured['instrument_id']}",
            json={"account_id": matured["account_id"], "maturity_date": "2022-12-31"},
            headers=ORIGIN,
        )
        assert bad_patch.status_code == 400

        # Active FD opened in 2023 maturing in 2029 with no interest recorded for >1 year.
        stale = _fd_manual(
            client, "50000", trade_date="2023-06-10", fd_reference="FD-STALE1",
            fd_rate_pct="7.1", fd_maturity_date="2029-06-10",
        ).json()

        holdings = {h["instrument_id"]: h for h in client.get("/api/holdings").json()}
        for iid in (matured["instrument_id"], stale["instrument_id"]):
            h = holdings[iid]
            assert h["xirr_pct"] is None
            assert h["quality"]["state"] == "estimated"
            assert any(r["code"] == "fd_balance_estimated" for r in h["quality"]["reasons"])

        health = client.get("/api/data-health").json()
        assert any(item["code"] == "fd_balance_estimated" for item in health["items"])

        # Crediting recent interest on the active FD clears the stale warning and records taxable_interest.
        assert _fd_manual(
            client, "3500", event_type="INTEREST", trade_date="2026-06-10",
            fd_instrument_id=stale["instrument_id"], account_id=stale["account_id"],
        ).status_code == 200
        fresh_h = next(
            h for h in client.get("/api/holdings").json() if h["instrument_id"] == stale["instrument_id"]
        )
        assert fresh_h["quality"]["state"] == "exact"
        assert fresh_h["xirr_pct"] is not None
        state = replay_lots(load_ledger(conn)).cash_balances[(stale["account_id"], stale["instrument_id"])]
        assert state.taxable_interest == Decimal("3500")
        assert state.unknown_interest == Decimal("0")

        # Renewed FD reusing a reference after full withdrawal is not falsely flagged as stale.
        renew = _fd_manual(client, "10000", trade_date="2023-01-01", fd_reference="FD-RENEW1").json()
        assert _fd_manual(
            client, "700", event_type="INTEREST", trade_date="2024-01-01",
            fd_instrument_id=renew["instrument_id"], account_id=renew["account_id"],
        ).status_code == 200
        assert _fd_manual(
            client, "10700", event_type="WITHDRAWAL", trade_date="2024-01-01",
            fd_instrument_id=renew["instrument_id"], account_id=renew["account_id"],
        ).status_code == 200
        assert _fd_manual(
            client, "20000", event_type="CONTRIBUTION", trade_date="2026-06-01",
            fd_reference="FD-RENEW1",
        ).status_code == 200
        renewed_h = next(
            h for h in client.get("/api/holdings").json() if h["instrument_id"] == renew["instrument_id"]
        )
        assert renewed_h["quality"]["state"] == "exact"
    conn.close()


def test_fd_csv_rechecks_reference_matching_after_preview(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with conn, client_for(cfg, conn) as client:
        old = _fd_manual(client, "10000", fd_reference="FD-ORIGINAL").json()
        row = _fd_row("INTEREST", "2026-07-10", "180", "FD-ORIGINAL")
        raw = chavanni(row, header=_FD_HEADER)
        preview = preview_import(conn, raw, "credit.csv")
        response = client.patch(f"/api/fixed-deposits/{old['instrument_id']}", json={
            "account_id": old["account_id"], "reference": "FD-CORRECTED",
        }, headers=ORIGIN)
        assert response.status_code == 200, response.text
        with pytest.raises(IngestionError, match="matching fixed deposit changed"):
            commit_import(conn, cfg, preview, raw)
        assert counts(conn) == (1, 1, 0)

        # The corrected receipt keeps its history, and the freed receipt can identify its own FD.
        corrected_row = _fd_row("INTEREST", "2026-07-10", "180", "FD-CORRECTED")
        import_file(conn, cfg, chavanni(corrected_row, header=_FD_HEADER), "corrected.csv", pan=PAN)
        _fd_manual(client, "7500", fd_reference="FD-ORIGINAL")
        p, result = import_file(conn, cfg, raw, "credit.csv", pan=PAN)
        assert (p.new_count, result.inserted_events) == (1, 1)
        assert sorted(h.market_value for h in compute_holdings(load_ledger(conn))) == [
            Decimal("7680"), Decimal("10180"),
        ]
    conn.close()
