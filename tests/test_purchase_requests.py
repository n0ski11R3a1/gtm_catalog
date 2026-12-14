import pytest
from werkzeug.security import generate_password_hash

import db
import app as app_module
from app import app


@pytest.fixture
def purchasing_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "purchase-requests.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9701",
        "product_name": "Purchase Request Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "base_price": 25,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Request Supplier",
    })
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "request.admin"
    return client, product_pk


def _create_demand(product_pk, quantity):
    return db.create_order(
        "T-1 (Request Test)",
        [{"product_pk": product_pk, "quantity": quantity}],
    )[0]


def test_demand_buy_list_accounts_for_stock_and_requests(purchasing_client):
    _client, product_pk = purchasing_client
    _create_demand(product_pk, 10)
    db.record_stock_movement(product_pk, 3, "receipt")
    rows = db.get_demand_buy_list()
    assert rows[0]["demand"] == 10
    assert rows[0]["stock"] == 3
    assert rows[0]["need"] == 7

    with pytest.raises(ValueError, match="only 7"):
        db.create_purchase_request(
            "Request Supplier",
            "demand",
            "",
            [{"product_pk": product_pk, "quantity": 8}],
        )

    request_id = db.create_purchase_request(
        "Request Supplier",
        "demand",
        "Restock",
        [{"product_pk": product_pk, "quantity": 7}],
    )
    assert db.get_demand_buy_list()[0]["need"] == 0
    purchase_order_id = db.create_purchase_order_from_request(request_id)
    order, lines = db.get_purchase_order(purchase_order_id)
    assert order["request_id"] == request_id
    assert lines[0]["ordered_quantity"] == 7
    assert lines[0]["unit_cost"] == 25
    assert db.get_purchase_request(request_id)["ordered_quantity"] == 7
    assert _client.get(f"/admin/purchases/{purchase_order_id}").status_code == 200


def test_purchase_request_receipt_uses_existing_po_and_updates_flow(purchasing_client):
    client, product_pk = purchasing_client
    _create_demand(product_pk, 10)
    request_id = db.create_purchase_request(
        "Request Supplier",
        "demand",
        "",
        [{"product_pk": product_pk, "quantity": 10}],
    )
    purchase_order_id = db.create_purchase_order_from_request(request_id)
    _order, lines = db.get_purchase_order(purchase_order_id)

    assert db.receive_purchase_order(
        purchase_order_id, {lines[0]["id"]: "4"}, actor="receiver"
    ) == "partial"
    request = db.get_purchase_request(request_id)
    assert request["status"] == "partial"
    assert request["items"][0]["received_quantity"] == 4
    response = client.get(
        f"/admin/purchase-requests/{request_id}/receive/{purchase_order_id}"
    )
    assert response.status_code == 302
    assert response.location.endswith(
        f"/admin/purchases/{purchase_order_id}"
    )
    assert client.get("/admin/buy-flow").status_code == 200
    assert client.get(
        f"/admin/purchase-requests/{request_id}"
    ).status_code == 200

    _order, lines = db.get_purchase_order(purchase_order_id)
    assert db.receive_purchase_order(
        purchase_order_id, {lines[0]["id"]: "6"}, actor="receiver"
    ) == "received"
    assert db.get_purchase_request(request_id)["status"] == "done"
    assert db.get_inventory_products()[0]["quantity"] == 10


def test_requests_can_be_edited_merged_closed_and_cancelled(purchasing_client):
    _client, product_pk = purchasing_client
    first = db.create_purchase_request(
        "Request Supplier", "direct", "first",
        [{"product_pk": product_pk, "quantity": 2}],
    )
    with pytest.raises(ValueError, match="open supplier request"):
        db.delete_product(product_pk)
    second = db.create_purchase_request(
        "Request Supplier", "direct", "second",
        [{"product_pk": product_pk, "quantity": 3}],
    )
    other_supplier = db.create_purchase_request(
        "Different Supplier", "direct", "",
        [{"product_pk": product_pk, "quantity": 1}],
    )
    with pytest.raises(ValueError, match="supplier and type match"):
        db.merge_purchase_requests(other_supplier, first)
    db.merge_purchase_requests(second, first)
    assert db.get_purchase_request(second)["status"] == "merged"
    assert db.get_purchase_request(first)["requested_quantity"] == 5

    line = db.get_purchase_request(first)["items"][0]
    db.update_purchase_request(
        first,
        "Request Supplier",
        "edited",
        {line["id"]: "6"},
    )
    db.close_purchase_request(first, actor="buyer")
    assert db.get_purchase_request(first)["status"] == "closed"

    cancellable = db.create_purchase_request(
        "Request Supplier", "direct", "",
        [{"product_pk": product_pk, "quantity": 1}],
    )
    db.cancel_purchase_request(cancellable, "No longer needed", actor="buyer")
    assert db.get_purchase_request(cancellable)["status"] == "cancelled"


def test_existing_purchase_order_can_be_linked_and_cancelled_request_is_guarded(
    purchasing_client,
):
    _client, product_pk = purchasing_client
    request_id = db.create_purchase_request(
        "Request Supplier",
        "direct",
        "",
        [{"product_pk": product_pk, "quantity": 5}],
    )
    purchase_order_id = db.create_purchase_order(
        "Request Supplier",
        [{"product_pk": product_pk, "quantity": 5, "unit_cost": 17}],
    )
    db.link_purchase_order_to_request(request_id, purchase_order_id)
    order, lines = db.get_purchase_order(purchase_order_id)
    assert order["request_id"] == request_id
    assert db.get_purchase_request(request_id)["items"][0]["ordered_quantity"] == 5

    with pytest.raises(ValueError, match="Cancel linked purchase orders"):
        db.cancel_purchase_request(request_id, "Cancel")
    db.cancel_purchase_order(purchase_order_id)
    db.cancel_purchase_request(request_id, "Supplier unavailable")
    assert db.get_purchase_request(request_id)["status"] == "cancelled"


def test_purchase_request_views_are_private_and_restricted_to_purchasing_staff(
    purchasing_client,
):
    client, _product_pk = purchasing_client
    assert client.get("/admin/buy-list").status_code == 200
    assert client.get("/admin/purchase-requests").status_code == 200
    assert client.get("/admin/purchase-requests/new?kind=direct").status_code == 200
    assert client.get("/admin/buy-flow").status_code == 200

    anonymous = app.test_client()
    for path in ("/admin/buy-list", "/admin/purchase-requests", "/admin/buy-flow"):
        assert anonymous.get(path).status_code == 302

    role_id = db.create_staff_role("catalog-only", "Catalog only", ["catalog.view"])
    staff_user_id = db.create_staff_user(
        "catalog.reader",
        "Catalog Reader",
        generate_password_hash("test-password"),
        role_id,
    )
    restricted = app.test_client()
    with restricted.session_transaction() as session:
        session["admin"] = True
        session["staff_user_id"] = staff_user_id
    assert restricted.get("/admin/buy-list").status_code == 403
    assert (
        app_module._ENDPOINT_PERMISSIONS["admin_purchase_request_create_order"]
        == "purchases.manage"
    )
