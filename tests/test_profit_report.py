from datetime import date

import db
import pytest
from app import app


@pytest.fixture
def profit_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "profit-report.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9801",
        "product_name": "Profit Report Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "base_price": 25,
        "actual_base": 20,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Profit Supplier",
    })
    order_id, _retail, _wholesale = db.create_order(
        "Profit Test Rep",
        [{
            "product_pk": product_pk,
            "quantity": 2,
            "discount": 5,
        }],
        outlet_name="Profit Test Outlet",
        invoice_discount=10,
    )
    db.update_order_status(order_id, "Fulfilled")
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "profit.owner"
    return client, product_pk, order_id, date.today().isoformat()


def test_profit_report_uses_order_cost_snapshots_and_period_movements(profit_client):
    _client, product_pk, order_id, today = profit_client
    order_item = db.get_order(order_id)[1][0]
    assert order_item["actual_base_snapshot"] == 20
    conn = db.get_db_connection()
    try:
        saved = conn.execute(
            "SELECT base_price_snapshot FROM order_items WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        conn.execute(
            "UPDATE products SET actual_base = 99, base_price = 120 WHERE id = ?",
            (product_pk,),
        )
        conn.commit()
    finally:
        conn.close()
    assert saved["base_price_snapshot"] == 25

    return_id = db.record_product_return(
        product_pk,
        1,
        "good",
        "One box returned",
        amount=50,
        order_id=order_id,
        actor="finance",
    )
    db.check_product_return(return_id, actor="finance")
    db.add_order_payment(order_id, 60, today, "cash")
    db.add_operating_expense(today, "Transport", 10, "Fuel", actor="finance")

    purchase_id = db.create_purchase_order(
        "Profit Supplier",
        [{"product_pk": product_pk, "quantity": 1, "unit_cost": 15}],
        extra_cost=7,
    )
    _purchase, items = db.get_purchase_order(purchase_id)
    db.receive_purchase_order(
        purchase_id,
        {items[0]["id"]: "1"},
        actor="receiver",
    )
    _purchase, items = db.get_purchase_order(purchase_id)
    db.review_purchase_order(
        purchase_id,
        {items[0]["id"]: "25"},
        actor="finance",
    )

    report = db.get_profit_report(today, today)
    assert report["sales"] == pytest.approx(135)
    assert report["returned_sales"] == pytest.approx(50)
    assert report["cogs_actual"] == pytest.approx(20)
    assert report["cogs_base"] == pytest.approx(25)
    assert report["actual_profit"] == pytest.approx(115)
    assert report["base_profit"] == pytest.approx(110)
    assert report["purchase_extras"]["amount"] == pytest.approx(7)
    assert report["expense_total"] == pytest.approx(10)
    assert report["cash_in"]["amount"] == pytest.approx(60)
    assert report["net_actual"] == pytest.approx(98)
    assert report["actual_fallback_lines"] == 0
    assert report["base_fallback_lines"] == 0
    rep = next(row for row in report["reps"] if row["name"] == "Profit Test Rep")
    assert rep["profit_actual"] == pytest.approx(115)
    with_interest = db.get_profit_report(
        today,
        today,
        {"received": 4, "paid": 2},
    )
    assert with_interest["net_actual"] == pytest.approx(100)


def test_profit_report_route_supports_period_modes(profit_client):
    client, _product_pk, _order_id, today = profit_client
    month_page = client.get("/admin/profit")
    assert month_page.status_code == 200
    assert b"Profit &amp; Loss" in month_page.data
    assert f"{today[:7]}-01".encode() in month_page.data

    year_page = client.get("/admin/profit?mode=y&y=2020")
    assert year_page.status_code == 200
    assert b"2020-01-01" in year_page.data
    assert b"2020-12-31" in year_page.data

    month_range = client.get("/admin/profit?mode=mr&m1=2026-03&m2=2026-01")
    assert month_range.status_code == 200
    assert b"2026-01-01" in month_range.data
    assert b"2026-03-31" in month_range.data

    date_range = client.get(
        "/admin/profit?mode=r&d1=2026-02-10&d2=2026-02-01"
    )
    assert date_range.status_code == 200
    assert b"2026-02-01" in date_range.data
    assert b"2026-02-10" in date_range.data


def test_profit_report_requires_finance_permission(profit_client):
    client, _product_pk, _order_id, _today = profit_client
    roles = {role["name"]: role for role in db.get_staff_roles()}
    staff_user_id = db.create_staff_user(
        "profit.sales",
        "Profit Sales",
        "unused-test-password-hash",
        roles["sales"]["id"],
        actor="test",
    )
    with client.session_transaction() as session:
        session["staff_user_id"] = staff_user_id
    assert client.get("/admin/profit").status_code == 403
