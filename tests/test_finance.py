import sqlite3
from datetime import date

import pytest

import db
from app import app


def test_finance_expense_schema_migrates_cash_denominations(tmp_path, monkeypatch):
    database_file = tmp_path / "legacy-finance.db"
    conn = sqlite3.connect(database_file)
    conn.execute(
        """
        CREATE TABLE operating_expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spent_on TEXT NOT NULL,
            category TEXT NOT NULL,
            amount REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(db, "DATABASE_FILE", str(database_file))

    db.init_db()

    conn = db.get_db_connection()
    try:
        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(operating_expenses)"
            ).fetchall()
        }
    finally:
        conn.close()
    assert {"payment_method", "denomination_json"} <= columns


@pytest.fixture
def finance_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "finance-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9601",
        "product_name": "Margin Test Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "risk_pct": 10,
        "category": "Test",
        "status": "In Stock",
    })
    order_id, _retail, _wholesale = db.create_order(
        "Finance Test Rep",
        [{"product_pk": product_pk, "quantity": 2}],
        outlet_name="Finance Test Outlet",
    )
    db.update_order_status(order_id, "Fulfilled")
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "finance.admin"
    return client, product_pk, date.today().isoformat()


def test_finance_report_uses_delivery_quantity_and_risk_adjusted_current_cost(
    finance_client,
):
    _client, _product_pk, today = finance_client
    report = db.get_finance_report(today, today)
    assert report["total_sales"] == 200
    assert report["estimated_cost"] == pytest.approx(132)
    assert report["estimated_margin"] == pytest.approx(68)
    assert report["missing_cost_sales"] == 0


def test_finance_expenses_are_validated_and_reduce_estimated_margin(
    finance_client,
):
    client, _product_pk, today = finance_client
    db.add_operating_expense(
        today, "Transport", "20", "Delivery fuel", actor="finance"
    )
    report = db.get_finance_report(today, today)
    assert report["expense_total"] == 20
    assert report["estimated_after_expenses"] == pytest.approx(48)
    assert client.get("/admin/finance").status_code == 200

    with pytest.raises(ValueError, match="greater than zero"):
        db.add_operating_expense(today, "Rent", 0)
    with pytest.raises(ValueError, match="category"):
        db.add_operating_expense(today, " ", 1)
    with pytest.raises(ValueError, match="payment method"):
        db.add_operating_expense(today, "Rent", 1, payment_method="cash_app")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        db.add_operating_expense("not-a-date", "Rent", 1)
    with pytest.raises(ValueError, match="future"):
        db.add_operating_expense("2999-01-01", "Rent", 1)
    assert db.add_operating_expense(
        today, "Equipment repair", 1
    )


def test_finance_expense_route_records_admin_only(finance_client):
    client, _product_pk, today = finance_client
    response = client.post(
        "/admin/finance",
        data={
            "spent_on": today,
            "category": "Utilities",
            "amount": "35",
            "payment_method": "bank",
            "note": "Power",
            "from": today,
            "to": today,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Operating expense recorded." in response.data
    assert b"Power" in response.data
    assert b"Bank" in response.data
    assert db.get_finance_report(today, today)["expense_total"] == 35
    conn = db.get_db_connection()
    try:
        expense = conn.execute(
            "SELECT payment_method FROM operating_expenses WHERE note='Power'"
        ).fetchone()
    finally:
        conn.close()
    assert expense["payment_method"] == "bank"

    assert app.test_client().get("/admin/finance").status_code == 302


def test_finance_expenses_can_be_edited_and_deleted_with_audit(finance_client):
    client, _product_pk, today = finance_client
    expense_id = db.add_operating_expense(
        today, "Fuel", "20", "Truck", actor="finance.admin"
    )

    edit_page = client.get(f"/admin/expenses/{expense_id}/edit")
    assert edit_page.status_code == 200
    assert b"Fuel" in edit_page.data

    response = client.post(
        f"/admin/expenses/{expense_id}/edit",
        data={
            "spent_on": today,
            "category": "Delivery",
            "amount": "35",
            "payment_method": "bank",
            "note": "Van service",
            "from": today,
            "to": today,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Operating expense updated." in response.data
    updated = db.get_operating_expense(expense_id)
    assert updated["category"] == "Delivery"
    assert updated["amount"] == 35
    assert updated["payment_method"] == "bank"
    assert updated["note"] == "Van service"

    response = client.post(
        f"/admin/expenses/{expense_id}/delete",
        data={"from": today, "to": today},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Operating expense deleted." in response.data
    assert db.get_operating_expense(expense_id) is None

    conn = db.get_db_connection()
    try:
        events = conn.execute(
            "SELECT event_type, actor FROM finance_audit_log "
            "WHERE event_type IN ('expense_edit', 'expense_delete') "
            "ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    assert [(row["event_type"], row["actor"]) for row in events] == [
        ("expense_edit", "finance.admin"),
        ("expense_delete", "finance.admin"),
    ]


def test_cash_expense_denominations_are_saved_and_cleared_for_non_cash(
    finance_client,
):
    client, _product_pk, today = finance_client
    response = client.post(
        "/admin/finance",
        data={
            "spent_on": today,
            "category": "Cash purchase",
            "amount": "1500",
            "payment_method": "cash",
            "expense_denom_1000": "1",
            "expense_denom_500": "1",
            "from": today,
            "to": today,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    conn = db.get_db_connection()
    try:
        expense_id = conn.execute(
            "SELECT id FROM operating_expenses WHERE category='Cash purchase'"
        ).fetchone()["id"]
    finally:
        conn.close()
    expense = db.get_operating_expense(expense_id)
    assert expense["denomination_counts"] == {"1000": 1, "500": 1}

    response = client.post(
        f"/admin/expenses/{expense_id}/edit",
        data={
            "spent_on": today,
            "category": "Cash purchase",
            "amount": "1500",
            "payment_method": "cash",
            "expense_denom_500": "3",
            "from": today,
            "to": today,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert db.get_operating_expense(expense_id)["denomination_counts"] == {
        "500": 3
    }

    response = client.post(
        f"/admin/expenses/{expense_id}/edit",
        data={
            "spent_on": today,
            "category": "Cash purchase",
            "amount": "1500",
            "payment_method": "bank",
            "from": today,
            "to": today,
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert db.get_operating_expense(expense_id)["denomination_counts"] == {}
