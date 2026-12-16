from datetime import date

import db
import pytest
from app import app


@pytest.fixture
def analysis_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "sales-analysis.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9901",
        "product_name": "Analysis Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "base_price": 25,
        "actual_base": 20,
        "category": "Test",
        "status": "In Stock",
    })
    db.add_product({
        "product_id": "GTM - 9902",
        "product_name": "Never Sold Product",
        "unit": "Pack",
        "retail": 50,
        "wholesale": 40,
        "base_price": 10,
        "actual_base": 8,
        "category": "Test",
        "status": "In Stock",
    })
    outlet_id = db.create_outlet(
        "Analysis Outlet",
        "Downtown",
        shop_type="retail",
    )
    order_id, _retail, _wholesale = db.create_order(
        "Analysis Test Rep",
        [{
            "product_pk": product_pk,
            "quantity": 2,
            "discount": 5,
        }],
        outlet_name="Analysis Outlet",
        invoice_discount=10,
    )
    db.update_order_status(order_id, "Fulfilled")
    db.create_order(
        "Analysis Test Rep",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Analysis Outlet",
    )
    return_id = db.record_product_return(
        product_pk,
        1,
        "good",
        "Returned box",
        amount=50,
        order_id=order_id,
        actor="finance",
    )
    db.check_product_return(return_id, actor="finance")
    db.add_operating_expense(
        date.today().isoformat(),
        "Transport",
        10,
        "Sales visit",
        actor="finance",
    )
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "analysis.owner"
    return client, product_pk, outlet_id, date.today().strftime("%Y-%m")


def test_sales_analysis_ranks_outlets_products_profit_and_expenses(analysis_client):
    _client, _product_pk, _outlet_id, month = analysis_client
    report = db.get_sales_analysis(month)
    outlet_type = report["shops"]["by_type"]["retail"]
    assert outlet_type["ranked"][0]["name"] == "Analysis Outlet"
    assert outlet_type["ranked"][0]["purchases"] == 2
    assert report["shops"]["total_purchases"] == 2

    assert report["visits"]["total"] == 2
    assert report["visits"]["ranked"][0]["order_visits"] == 2
    product = next(
        row for row in report["products_month"]["ranked"]
        if row["id"] == "GTM - 9901"
    )
    assert product["quantity"] == 2
    assert any(
        row["id"] == "GTM - 9902"
        for row in report["products_month"]["unsold"]
    )
    assert report["profit"]["total"] == pytest.approx(115)
    assert report["expenses"]["ranked"][0]["name"] == "Transport"
    assert report["expenses"]["total"] == pytest.approx(10)


def test_sales_analysis_route_has_views_and_requires_finance_permission(
    analysis_client,
):
    client, _product_pk, _outlet_id, month = analysis_client
    page = client.get(f"/admin/analysis?s=profit&month={month}")
    assert page.status_code == 200
    assert b"Sales Analysis" in page.data
    assert b"Estimated product profit" in page.data
    assert b"Analysis Product" in page.data

    roles = {role["name"]: role for role in db.get_staff_roles()}
    staff_user_id = db.create_staff_user(
        "analysis.sales",
        "Analysis Sales",
        "unused-test-password-hash",
        roles["sales"]["id"],
        actor="test",
    )
    with client.session_transaction() as session:
        session.clear()
        session["admin"] = True
        session["staff_user_id"] = staff_user_id
    assert client.get("/admin/analysis").status_code == 403
