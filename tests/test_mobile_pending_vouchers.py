import uuid

import db
import pytest
from app import app
from werkzeug.security import generate_password_hash


@pytest.fixture
def pending_voucher_client(tmp_path, monkeypatch):
    monkeypatch.setattr(
        db, "DATABASE_FILE", str(tmp_path / "mobile-pending-voucher-test.db")
    )
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9501",
        "product_name": "Pending Voucher Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 75,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "Private Supplier",
        "has_image": False,
    })
    for code, username in (("T-PEND-1", "pending.one"), ("T-PEND-2", "pending.two")):
        db.add_rep(
            code,
            username,
            username=username,
            password_hash=generate_password_hash("test-password-123"),
        )
    outlet_id = db.create_outlet("Pending Voucher Outlet", "North")
    return app.test_client(), product_pk, outlet_id


def _login(client, username):
    response = client.post(
        "/api/mobile/login",
        json={"username": username, "password": "test-password-123"},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.get_json()['access_token']}"}


def _voucher_payload(product_pk, outlet_id, snapshot_id):
    return {
        "client_voucher_id": str(uuid.uuid4()),
        "catalog_snapshot_id": snapshot_id,
        "outlet_id": outlet_id,
        "redeliver_date": "2027-01-15",
        "items": [{
            "product_pk": product_pk,
            "quantity": 2,
            "tier": "wholesale",
        }],
    }


def test_mobile_pending_voucher_is_idempotent_and_converts_to_order(
    pending_voucher_client,
):
    client, product_pk, outlet_id = pending_voucher_client
    auth = _login(client, "pending.one")
    snapshot_id = client.get("/api/mobile/catalog", headers=auth).get_json()[
        "snapshot_id"
    ]
    payload = _voucher_payload(product_pk, outlet_id, snapshot_id)

    created = client.post(
        "/api/mobile/pending-vouchers", headers=auth, json=payload
    )
    assert created.status_code == 201
    pending_id = created.get_json()["pending_voucher_id"]
    mobile_order_id = created.get_json()["mobile_order_id"]
    retried = client.post(
        "/api/mobile/pending-vouchers", headers=auth, json=payload
    )
    assert retried.status_code == 200
    assert retried.get_json()["pending_voucher_id"] == pending_id
    assert retried.get_json()["mobile_order_id"] == mobile_order_id
    assert retried.get_json()["already_exists"] is True

    second_payload = _voucher_payload(product_pk, outlet_id, snapshot_id)
    second = client.post(
        "/api/mobile/pending-vouchers",
        headers=auth,
        json=second_payload,
    )
    second_id = second.get_json()["pending_voucher_id"]
    assert second.get_json()["mobile_order_id"] == mobile_order_id
    assert client.get(
        "/api/mobile/pending-vouchers?date=2027-01-15", headers=auth
    ).get_json()["pending_vouchers"][0]["mobile_order_id"] == mobile_order_id
    assert client.get(
        "/api/mobile/pending-orders", headers=auth
    ).get_json()["mobile_orders"][0]["pending_count"] == 2
    blocked_close = client.post(
        f"/api/mobile/pending-orders/{mobile_order_id}/close", headers=auth
    )
    assert blocked_close.status_code == 409
    assert client.post(
        f"/api/mobile/pending-vouchers/{second_id}/cancel", headers=auth
    ).status_code == 200

    listed = client.get("/api/mobile/pending-vouchers", headers=auth).get_json()[
        "pending_vouchers"
    ]
    pending = next(voucher for voucher in listed if voucher["id"] == pending_id)
    assert len(listed) == 2
    assert pending["items"][0]["unit_price"] == 75
    assert pending["total"] == 150
    assert "actual_base" not in str(listed)
    assert "supplier" not in str(listed)
    with client.session_transaction() as session:
        session["admin"] = True
    office_page = client.get("/admin/mobile-pending-vouchers")
    assert office_page.status_code == 200
    assert b"Pending Voucher Test Product" in office_page.data

    converted = client.post(
        f"/api/mobile/pending-vouchers/{pending_id}/convert", headers=auth
    )
    assert converted.status_code == 200
    order_id = converted.get_json()["order_id"]
    assert converted.get_json()["already_converted"] is False
    retried_conversion = client.post(
        f"/api/mobile/pending-vouchers/{pending_id}/convert", headers=auth
    )
    assert retried_conversion.status_code == 200
    assert retried_conversion.get_json()["order_id"] == order_id
    assert retried_conversion.get_json()["already_converted"] is True

    voucher = next(
        voucher
        for voucher in db.get_mobile_pending_vouchers(rep_id=1)
        if voucher["id"] == pending_id
    )
    assert voucher["status"] == "converted"
    assert voucher["order_id"] == order_id
    order, _items = db.get_order(order_id)
    assert order["total_due"] == 150
    assert order["outlet_name"] == "Pending Voucher Outlet"
    assert db.get_inventory_products()[0]["quantity"] == 0
    assert client.post(
        f"/api/mobile/pending-orders/{mobile_order_id}/close", headers=auth
    ).get_json()["status"] == "closed"
    new_pending = client.post(
        "/api/mobile/pending-vouchers",
        headers=auth,
        json=_voucher_payload(product_pk, outlet_id, snapshot_id),
    ).get_json()
    assert new_pending["mobile_order_id"] != mobile_order_id


def test_pending_voucher_is_rep_scoped_and_cancel_blocks_conversion(
    pending_voucher_client,
):
    client, product_pk, outlet_id = pending_voucher_client
    first_auth = _login(client, "pending.one")
    second_auth = _login(client, "pending.two")
    snapshot_id = client.get(
        "/api/mobile/catalog", headers=first_auth
    ).get_json()["snapshot_id"]
    created = client.post(
        "/api/mobile/pending-vouchers",
        headers=first_auth,
        json=_voucher_payload(product_pk, outlet_id, snapshot_id),
    )
    pending_id = created.get_json()["pending_voucher_id"]

    assert client.get(
        "/api/mobile/pending-vouchers", headers=second_auth
    ).get_json()["pending_vouchers"] == []
    assert client.post(
        f"/api/mobile/pending-vouchers/{pending_id}/cancel",
        headers=second_auth,
    ).status_code == 403
    cancelled = client.post(
        f"/api/mobile/pending-vouchers/{pending_id}/cancel",
        headers=first_auth,
    )
    assert cancelled.status_code == 200
    assert cancelled.get_json()["status"] == "cancelled"
    mobile_order_id = created.get_json()["mobile_order_id"]
    closed = client.post(
        f"/api/mobile/pending-orders/{mobile_order_id}/close",
        headers=first_auth,
    )
    assert closed.status_code == 200
    assert closed.get_json()["status"] == "closed"
    assert client.post(
        f"/api/mobile/pending-vouchers/{pending_id}/convert",
        headers=first_auth,
    ).status_code == 409


def test_pending_voucher_conversion_keeps_pending_if_product_is_not_sellable(
    pending_voucher_client,
):
    client, product_pk, outlet_id = pending_voucher_client
    auth = _login(client, "pending.one")
    snapshot_id = client.get("/api/mobile/catalog", headers=auth).get_json()[
        "snapshot_id"
    ]
    created = client.post(
        "/api/mobile/pending-vouchers",
        headers=auth,
        json=_voucher_payload(product_pk, outlet_id, snapshot_id),
    )
    pending_id = created.get_json()["pending_voucher_id"]
    db.set_product_sellable(product_pk, False)

    response = client.post(
        f"/api/mobile/pending-vouchers/{pending_id}/convert", headers=auth
    )
    assert response.status_code == 409
    assert "not sellable" in response.get_json()["error"]
    voucher = db.get_mobile_pending_vouchers(rep_id=1)[0]
    assert voucher["status"] == "pending"
