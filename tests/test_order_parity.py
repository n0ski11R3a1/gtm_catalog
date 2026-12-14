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
