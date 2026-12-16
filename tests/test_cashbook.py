import sqlite3
from datetime import date

import cashbook
import db
import pytest
from app import app


@pytest.fixture
def cashbook_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "cashbook-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    with app.test_client() as client:
        with client.session_transaction() as session:
            session["admin"] = True
            session["admin_username"] = "counting.staff"
        yield client


def test_cashbook_schema_migrates_legacy_column_names(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy-cashbook.db"
    monkeypatch.setattr(db, "DATABASE_FILE", str(database_path))
    with sqlite3.connect(database_path) as conn:
        conn.executescript("""
            CREATE TABLE money_entries (
                id INTEGER PRIMARY KEY, edate TEXT, grp TEXT, direction TEXT,
                amount REAL, note TEXT, by_user TEXT, created_at TEXT, denom TEXT
            );
            INSERT INTO money_entries
                VALUES (1, '2026-12-16', 'cash', 'in', 25, 'sale', 'owner',
                        '2026-12-16 10:00:00', '{"1000":25}');
            CREATE TABLE cashbox_days (
                cdate TEXT PRIMARY KEY, opening REAL, status TEXT,
                book_closing REAL, counted REAL, diff REAL, diff_reason TEXT,
                counted_denom TEXT, counted_by TEXT, verified_by TEXT,
                verified_at TEXT, created_at TEXT, opening_denom TEXT
            );
            INSERT INTO cashbox_days
                VALUES ('2026-12-16', 100, 'counted', 125, 120, -5,
                        'short count', NULL, 'staff-a', NULL, NULL,
                        '2026-12-16 10:00:00', '{"100":1}');
            CREATE TABLE cashbox_entries (
                id INTEGER PRIMARY KEY, edate TEXT, kind TEXT, direction TEXT,
                dest TEXT, amount REAL, note TEXT, by_user TEXT, created_at TEXT,
                denom TEXT
            );
            INSERT INTO cashbox_entries
                VALUES (1, '2026-12-16', 'manual', 'in', NULL, 25, 'sale',
                        'owner', '2026-12-16 10:00:00', '{"1000":25}');
            CREATE TABLE operating_expenses (
                id INTEGER PRIMARY KEY, spent_on TEXT, category TEXT,
                amount REAL, note TEXT, created_by TEXT
            );
        """)

    cashbook._ensure_schema()

    conn = db.get_db_connection()
    try:
        money_entry = conn.execute(
            """
            SELECT entry_date, group_key, direction, amount, actor,
                   denomination_json
            FROM money_entries WHERE id=1
            """
        ).fetchone()
        cashbox_day = conn.execute(
            """
            SELECT cash_date, difference, difference_reason, opening_denom
            FROM cashbox_days WHERE cash_date='2026-12-16'
            """
        ).fetchone()
        cashbox_entry = conn.execute(
            """
            SELECT entry_date, destination, amount, actor, denomination_json
            FROM cashbox_entries WHERE id=1
            """
        ).fetchone()
        assert tuple(money_entry) == (
            "2026-12-16", "cash", "in", 25, "owner", '{"1000":25}'
        )
        assert tuple(cashbox_day) == (
            "2026-12-16", -5, "short count", '{"100":1}'
        )
        assert tuple(cashbox_entry) == (
            "2026-12-16", None, 25, "owner", '{"1000":25}'
        )
    finally:
        conn.close()


def test_cashbook_schema_adds_optional_columns_missing_from_older_database(
    tmp_path, monkeypatch
):
    database_path = tmp_path / "older-cashbook.db"
    monkeypatch.setattr(db, "DATABASE_FILE", str(database_path))
    with sqlite3.connect(database_path) as conn:
        conn.executescript("""
            CREATE TABLE money_entries (
                id INTEGER PRIMARY KEY, edate TEXT, grp TEXT, direction TEXT,
                amount REAL, note TEXT, by_user TEXT, created_at TEXT
            );
            CREATE TABLE cashbox_days (
                cdate TEXT PRIMARY KEY, opening REAL, status TEXT,
                book_closing REAL, counted REAL, diff REAL, diff_reason TEXT,
                counted_denom TEXT, counted_by TEXT, verified_by TEXT,
                verified_at TEXT, created_at TEXT
            );
            CREATE TABLE cashbox_entries (
                id INTEGER PRIMARY KEY, edate TEXT, kind TEXT, direction TEXT,
                dest TEXT, amount REAL, note TEXT, by_user TEXT, created_at TEXT
            );
            CREATE TABLE operating_expenses (
                id INTEGER PRIMARY KEY, spent_on TEXT, category TEXT,
                amount REAL, note TEXT, created_by TEXT
            );
        """)

    cashbook._ensure_schema()

    conn = db.get_db_connection()
    try:
        assert "denomination_json" in {
            row["name"] for row in conn.execute(
                "PRAGMA table_info(money_entries)"
            )
        }
        assert "opening_denom" in {
            row["name"] for row in conn.execute(
                "PRAGMA table_info(cashbox_days)"
            )
        }
        assert "denomination_json" in {
            row["name"] for row in conn.execute(
                "PRAGMA table_info(cashbox_entries)"
            )
        }
    finally:
        conn.close()


def test_money_page_lists_cash_payment_only_once(cashbook_client):
    day = date.today().isoformat()
    product_pk = db.add_product({
        "product_id": "GTM - 9701",
        "product_name": "Cashbook Test Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "risk_pct": 0,
        "category": "Test",
        "status": "In Stock",
    })
    order_id, _retail, _wholesale = db.create_order(
        "Cashbook Test Rep",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Cashbook Test Outlet",
    )
    db.add_order_payment(order_id, 25, day, actor="counting.staff")
    db.add_operating_expense(
        day, "Transport", 10, "Bank-paid expense",
        actor="counting.staff", payment_method="bank",
    )
    cashbook_client.post(
        f"/admin/cashbox/{day}/opening",
        data={"amount": "100"},
    )
    cashbook_client.post(
        f"/admin/cashbox/{day}/entry",
        data={"kind": "manual", "direction": "in", "amount": "5"},
    )

    response = cashbook_client.get(f"/admin/money?d={day}")

    assert response.status_code == 200
    assert response.data.count(b"Customer payment") == 1
    assert b"Manual cash entry" in response.data
    assert b"-10.00" in response.data


def test_cashbox_requires_reason_and_second_person_and_freezes_closed_day(
    cashbook_client,
):
    day = "2026-03-14"
    product_pk = db.add_product({
        "product_id": "GTM - 9702",
        "product_name": "Cashbox Close Test Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "risk_pct": 0,
        "category": "Test",
        "status": "In Stock",
    })
    order_id, _retail, _wholesale = db.create_order(
        "Cashbox Close Test Rep",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Cashbox Close Test Outlet",
    )
    cashbook_client.get(f"/admin/cashbox/{day}")
    cashbook_client.post(
        f"/admin/cashbox/{day}/opening",
        data={"amount": "100"},
    )
    cashbook_client.post(
        f"/admin/cashbox/{day}/entry",
        data={"kind": "manual", "direction": "in", "amount": "25"},
    )
    next_day = "2026-03-15"
    cashbook_client.get(f"/admin/cashbox/{next_day}")
    pending_day = cashbook_client.post(
        f"/admin/cashbox/{next_day}/opening",
        data={"amount": "125"},
        follow_redirects=True,
    )
    assert b"Close cashbox day 2026-03-14 before opening another day" in pending_day.data
    cashbook_client.post(
        "/admin/money/entry",
        data={
            "entry_date": day,
            "group_key": "cash",
            "direction": "in",
            "amount": "7",
            "note": "Cash ledger movement",
        },
    )

    missing_reason = cashbook_client.post(
        f"/admin/cashbox/{day}/count",
        data={"amount": "140"},
        follow_redirects=True,
    )
    assert b"Explain any cash difference" in missing_reason.data

    counted = cashbook_client.post(
        f"/admin/cashbox/{day}/count",
        data={"amount": "132"},
        follow_redirects=True,
    )
    assert b"Count saved" in counted.data
    same_staff = cashbook_client.post(
        f"/admin/cashbox/{day}/verify",
        follow_redirects=True,
    )
    assert b"verifier must be a different staff member" in same_staff.data

    db.add_order_payment(order_id, 5, day, actor="another.staff")
    with cashbook_client.session_transaction() as session:
        session["admin_username"] = "verifying.staff"
    changed_source = cashbook_client.post(
        f"/admin/cashbox/{day}/verify",
        follow_redirects=True,
    )
    assert b"Cash movements changed since the count" in changed_source.data
    recounted = cashbook_client.post(
        f"/admin/cashbox/{day}/count",
        data={"amount": "137"},
        follow_redirects=True,
    )
    assert b"Count saved" in recounted.data
    with cashbook_client.session_transaction() as session:
        session["admin_username"] = "final.verifier"
    closed = cashbook_client.post(
        f"/admin/cashbox/{day}/verify",
        follow_redirects=True,
    )
    assert b"Cashbox day closed." in closed.data

    rejected_change = cashbook_client.post(
        f"/admin/cashbox/{day}/entry",
        data={"kind": "manual", "direction": "in", "amount": "10"},
        follow_redirects=True,
    )
    assert b"Cashbox entries can only be changed before counting" in rejected_change.data

    conn = db.get_db_connection()
    try:
        row = conn.execute(
            "SELECT status, counted, book_closing FROM cashbox_days WHERE cash_date=?",
            (day,),
        ).fetchone()
        entries = conn.execute(
            "SELECT COUNT(*) AS count, MAX(destination) AS destination "
            "FROM cashbox_entries WHERE entry_date=?",
            (day,),
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "closed"
    assert row["counted"] == 137
    assert row["book_closing"] == 137
    assert entries["count"] == 1
    assert entries["destination"] is None
    next_page = cashbook_client.get(f"/admin/cashbox/{next_day}")
    assert b"Opening cash carried forward from 2026-03-14" in next_page.data
    assert b"137.00" in next_page.data


def test_money_entry_rejects_invalid_date_instead_of_using_today(cashbook_client):
    response = cashbook_client.post(
        "/admin/money/entry",
        data={
            "entry_date": "not-a-date",
            "group_key": "cash",
            "direction": "in",
            "amount": "10",
        },
        follow_redirects=True,
    )

    assert b"Enter a valid date in YYYY-MM-DD format" in response.data
    conn = db.get_db_connection()
    try:
        assert conn.execute("SELECT COUNT(*) FROM money_entries").fetchone()[0] == 0
    finally:
        conn.close()


def test_cashbox_transfer_updates_cash_and_destination_balances(cashbook_client):
    day = date.today().isoformat()
    cashbook_client.post(
        f"/admin/cashbox/{day}/entry",
        data={
            "kind": "topup",
            "direction": "in",
            "destination": "digital",
            "amount": "30",
        },
    )

    response = cashbook_client.get(f"/admin/money?d={day}")

    assert response.status_code == 200
    assert b"-30.00" in response.data
    assert b"30.00" in response.data
