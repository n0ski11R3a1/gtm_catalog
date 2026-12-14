from datetime import date

import pytest

import db
from app import app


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
        db.add_operating_expense(today, "Unapproved", 1)
    with pytest.raises(ValueError, match="payment method"):
        db.add_operating_expense(today, "Rent", 1, payment_method="cash_app")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        db.add_operating_expense("not-a-date", "Rent", 1)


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
