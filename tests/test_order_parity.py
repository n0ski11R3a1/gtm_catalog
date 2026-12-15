from datetime import date, timedelta

import db
import pytest
from app import app


@pytest.fixture
def order_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "order-parity.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9301",
        "product_name": "Pricing Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 70,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "Test Supplier",
        "has_image": False,
    })
    with app.test_client() as client:
        with client.session_transaction() as session:
            session["admin"] = True
            session["admin_username"] = "test-owner"
        yield client, product_pk


def test_order_uses_server_tier_prices_and_applies_discounts(order_client):
    _client, product_pk = order_client

    order_id, retail, wholesale = db.create_order(
        "T-1 (Test Rep)",
        [{
            "product_pk": product_pk,
            "quantity": 2,
            "tier": "wholesale",
            "discount": 5,
            "unit_price": 1,
        }],
        outlet_name="Pricing Outlet",
        invoice_discount=10,
    )
    order, items = db.get_order(order_id)

    assert retail == 200
    assert wholesale == 140
    assert items[0]["selected_tier"] == "wholesale"
    assert items[0]["unit_price"] == 70
    assert items[0]["line_discount"] == 5
    assert order["invoice_discount"] == 10
    assert order["total_due"] == 125
    assert order["balance_due"] == 125

    with pytest.raises(ValueError, match="cannot exceed"):
        db.create_order(
            "T-1 (Test Rep)",
            [{"product_pk": product_pk, "quantity": 1, "discount": 101}],
        )


def test_order_payments_are_partial_capped_and_pricing_edits_are_audited(order_client):
    _client, product_pk = order_client
    order_id, _, _ = db.create_order(
        "T-1 (Test Rep)",
        [{"product_pk": product_pk, "quantity": 1}],
        invoice_discount=10,
    )
    item = db.get_order(order_id)[1][0]

    db.update_order_pricing(
        order_id,
        [{
            "id": item["id"],
            "quantity": 1,
            "tier": "wholesale",
            "discount": 5,
        }],
        invoice_discount=10,
        actor="test-owner",
    )
    order, items = db.get_order(order_id)
    assert order["total_due"] == 55
    assert items[0]["unit_price"] == 70
    assert len(order["edit_history"]) == 1
    assert order["edit_history"][0]["actor"] == "test-owner"

    db.add_order_payment(
        order_id, 20, "2026-12-14", "cash", "RCPT-1", "Part payment",
        actor="test-owner",
    )
    order, _items = db.get_order(order_id)
    assert order["paid_amount"] == 20
    assert order["balance_due"] == 35
    with pytest.raises(ValueError, match="outstanding balance"):
        db.add_order_payment(order_id, 36, "2026-12-14", "cash")
    with pytest.raises(ValueError, match="recorded payments"):
        db.update_order_pricing(
            order_id,
            [{
                "id": item["id"],
                "quantity": 1,
                "tier": "retail",
                "discount": 0,
            }],
        )


def test_order_routes_render_pricing_edit_payment_and_invoice(order_client):
    client, product_pk = order_client
    order_id, _, _ = db.create_order(
        "T-1 (Test Rep)",
        [{"product_pk": product_pk, "quantity": 1}],
    )
    item = db.get_order(order_id)[1][0]

    edit_page = client.get(f"/admin/orders/{order_id}/edit")
    assert edit_page.status_code == 200
    saved = client.post(
        f"/admin/orders/{order_id}/edit",
        data={
            f"quantity_{item['id']}": "1",
            f"tier_{item['id']}": "wholesale",
            f"discount_{item['id']}": "0",
            "invoice_discount": "5",
        },
    )
    assert saved.status_code == 302
    payment = client.post(
        f"/admin/orders/{order_id}/payments",
        data={
            "amount": "5",
            "paid_on": "2026-12-14",
            "method": "digital",
            "reference": "TX-1",
        },
    )
    assert payment.status_code == 302
    detail = client.get(f"/admin/orders/{order_id}")
    invoice = client.get(f"/admin/orders/{order_id}/invoice")
    assert detail.status_code == 200
    assert b"Payments" in detail.data
    assert invoice.status_code == 200
    assert b"Wholesale" in invoice.data
    assert b"Amount due" in invoice.data


def test_receivables_report_ages_only_open_fulfilled_invoices(order_client):
    _client, product_pk = order_client
    order_id, _retail, _wholesale = db.create_order(
        "T-1 (Test Rep)",
        [{"product_pk": product_pk, "quantity": 2}],
        outlet_name="Receivables Outlet",
    )
    db.update_order_status(order_id, "Fulfilled")
    db.add_order_payment(order_id, 25, date.today().isoformat())
    db.add_order_payment(
        order_id, 10, (date.today() + timedelta(days=10)).isoformat()
    )
    old_date = (date.today() - timedelta(days=45)).isoformat() + " 12:00:00"
    conn = db.get_db_connection()
    conn.execute(
        "UPDATE orders SET created_at = ? WHERE id = ?", (old_date, order_id)
    )
    conn.commit()
    conn.close()

    pending_id, _retail, _wholesale = db.create_order(
        "T-1 (Test Rep)",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Pending Outlet",
    )
    future_id, _retail, _wholesale = db.create_order(
        "T-1 (Test Rep)",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Future Outlet",
    )
    db.update_order_status(future_id, "Fulfilled")
    conn = db.get_db_connection()
    conn.execute(
        "UPDATE orders SET created_at = ? WHERE id = ?",
        ((date.today() + timedelta(days=2)).isoformat() + " 12:00:00", future_id),
    )
    conn.commit()
    conn.close()
    report = db.get_receivables_report(date.today())

    assert report["summary"]["invoice_count"] == 1
    assert report["summary"]["outstanding_total"] == 175
    assert report["summary"]["aging"]["31-60"] == {
        "count": 1,
        "balance_due": 175,
    }
    assert report["orders"][0]["id"] == order_id
    assert report["orders"][0]["days_since_order"] == 45
    assert report["orders"][0]["paid_amount"] == 25
    assert report["orders"][0]["last_payment_date"] == date.today().isoformat()
    assert report["outlets"][0]["outlet_name"] == "Receivables Outlet"
    assert pending_id not in {order["id"] for order in report["orders"]}
    assert future_id not in {order["id"] for order in report["orders"]}


def test_receivables_page_records_collection_only_for_fulfilled_invoices(order_client):
    client, product_pk = order_client
    fulfilled_id, _retail, _wholesale = db.create_order(
        "T-1 (Test Rep)",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Collection Outlet",
    )
    db.update_order_status(fulfilled_id, "Fulfilled")
    pending_id, _retail, _wholesale = db.create_order(
        "T-1 (Test Rep)",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Pending Outlet",
    )

    page = client.get("/admin/receivables")
    assert page.status_code == 200
    assert b"Collection Outlet" in page.data
    assert b"Record collection" in page.data
    assert b"Pending Outlet" not in page.data

    response = client.post(
        f"/admin/receivables/{fulfilled_id}/payments",
        data={
            "amount": "25",
            "paid_on": date.today().isoformat(),
            "method": "bank",
            "reference": "BANK-REC-1",
        },
    )
    assert response.status_code == 302
    saved, _items = db.get_order(fulfilled_id)
    assert saved["paid_amount"] == 25
    assert saved["balance_due"] == 75
    assert saved["payments"][0]["method"] == "bank"
    assert saved["payments"][0]["reference"] == "BANK-REC-1"

    client.post(
        f"/admin/receivables/{pending_id}/payments",
        data={
            "amount": "10",
            "paid_on": date.today().isoformat(),
            "method": "cash",
        },
    )
    pending, _items = db.get_order(pending_id)
    assert pending["paid_amount"] == 0
