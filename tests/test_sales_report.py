from datetime import date

import db
import pytest
from app import app


@pytest.fixture
def sales_report_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "report-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_product({
        "product_id": "GTM - 9201",
        "product_name": "Report Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "",
        "has_image": False,
    })
    db.add_rep("T-RPT", "Report Rep")
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
    return client


def test_sales_report_summarizes_statuses_and_excludes_cancelled_product_sales(sales_report_client):
    rep_name = "T-RPT (Report Rep)"
    product = db.get_all_products()[0]
    orders = []
    for outlet, quantity, status in (
        ("Shop A", 2, "Fulfilled"),
        ("Shop B", 1, "New"),
        ("Shop C", 9, "Cancelled"),
    ):
        order_id, _retail, _wholesale = db.create_order(
            rep_name,
            [{"product_pk": product["id"], "quantity": quantity}],
            outlet_name=outlet,
        )
        db.update_order_status(order_id, status)
        orders.append(order_id)

    report = db.get_sales_report(date.today().isoformat(), date.today().isoformat())
    assert report["totals"]["order_count"] == 3
    assert report["totals"]["outlet_count"] == 3
    assert report["totals"]["fulfilled_count"] == 1
    assert report["totals"]["pending_count"] == 1
    assert report["totals"]["cancelled_count"] == 1
    assert report["totals"]["submitted_sales"] == 1200
    assert report["totals"]["fulfilled_sales"] == 200
    assert report["products"][0]["quantity"] == 3
    assert report["products"][0]["order_count"] == 2
    assert report["products"][0]["sales"] == 300


def test_sales_report_page_validates_range_and_renders(sales_report_client):
    response = sales_report_client.get("/admin/sales-report")
    assert response.status_code == 200
    assert b"Sales performance" in response.data

    invalid_range = sales_report_client.get(
        "/admin/sales-report?from=2026-11-02&to=2026-11-01"
    )
    assert invalid_range.status_code == 302


def test_sales_report_includes_standalone_visits_and_order_linked_visits(
    sales_report_client,
):
    rep_name = "T-RPT (Report Rep)"
    product = db.get_all_products()[0]
    _order_id, _retail, _wholesale = db.create_order(
        rep_name,
        [{"product_pk": product["id"], "quantity": 1}],
        outlet_name="Order outlet",
    )
    conn = db.get_db_connection()
    try:
        rep_id = conn.execute(
            "SELECT id FROM sales_reps WHERE code = 'T-RPT'"
        ).fetchone()["id"]
    finally:
        conn.close()
    db.create_mobile_visit(
        rep_id,
        rep_name,
        "visit-report-1",
        "Follow-up outlet",
        date.today().isoformat(),
        visit_type="follow_up",
    )

    report = db.get_sales_report(date.today().isoformat(), date.today().isoformat())

    assert report["visits"] == {
        "visit_count": 2,
        "outlet_count": 2,
        "order_linked_visit_count": 1,
    }
    assert report["visits_by_rep"][0]["rep_name"] == rep_name
    assert report["visits_by_rep"][0]["visit_count"] == 2
    assert {row["visit_type"] for row in report["visits_by_type"]} == {
        "follow_up",
        "order",
    }
    assert db.get_sales_report_rep_names() == [rep_name]
    page = sales_report_client.get("/admin/sales-report")
    assert b"Field visits" in page.data
    assert b"Visits by rep" in page.data
