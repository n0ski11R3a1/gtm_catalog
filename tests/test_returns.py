import pytest

import db
from app import app


@pytest.fixture
def returns_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "returns-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9501",
        "product_name": "Return Test Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "In Stock",
    })
    order_id, _retail, _wholesale = db.create_order(
        "Return Test Rep",
        [{"product_pk": product_pk, "quantity": 2}],
        outlet_name="Return Test Outlet",
    )
    db.update_order_status(order_id, "Fulfilled")
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "returns.admin"
    return client, product_pk, order_id


def test_good_and_damaged_returns_respect_delivered_quantity_and_finance_check(
    returns_client,
):
    _client, product_pk, order_id = returns_client
    db.record_stock_movement(product_pk, 5, "receipt")
    db.record_stock_movement(product_pk, 2, "issue")

    return_id = db.record_product_return(
        product_pk, 1, "good", "Sealed item returned", 100, order_id,
        actor="warehouse",
    )
    assert db.get_inventory_products()[0]["quantity"] == 4
    movement = db.get_stock_movements(product_pk)[0]
    assert movement["movement_type"] == "return_good"
    assert movement["delta"] == 1

    with pytest.raises(ValueError, match="delivered quantity remaining"):
        db.record_product_return(
            product_pk, 2, "damaged", "Over-return", 200, order_id
        )

    db.record_product_return(
        product_pk, 1, "damaged", "Expired unit", 80, order_id,
        actor="warehouse",
    )
    assert db.get_inventory_products()[0]["quantity"] == 4
    assert len(db.get_stock_movements(product_pk)) == 3

    db.check_product_return(return_id, actor="finance")
    record = db.get_product_returns()[1]
    assert record["status"] == "checked"
    assert record["checked_by"] == "finance"
    assert record["order_id"] == order_id
    with pytest.raises(ValueError, match="already been checked"):
        db.check_product_return(return_id, actor="finance")


def test_returns_admin_routes_record_and_check(returns_client):
    client, product_pk, order_id = returns_client
    anonymous = app.test_client()
    assert anonymous.get("/admin/returns").status_code == 302
    assert client.get("/admin/returns").status_code == 200
    assert b"Returns / damage" in client.get("/admin").data

    recorded = client.post(
        "/admin/returns",
        data={
            "product_pk": str(product_pk),
            "quantity": "1",
            "kind": "good",
            "reason": "Shop return",
            "amount": "90",
            "order_id": str(order_id),
        },
        follow_redirects=True,
    )
    assert recorded.status_code == 200
    assert b"recorded for finance check" in recorded.data
    return_id = db.get_product_returns()[0]["id"]

    checked = client.post(
        f"/admin/returns/{return_id}/check", follow_redirects=True
    )
    assert checked.status_code == 200
    assert b"Finance checked" in checked.data
    assert db.get_product_returns()[0]["checked_by"] == "returns.admin"


def test_invalid_return_does_not_change_stock(returns_client):
    _client, product_pk, order_id = returns_client
    with pytest.raises(ValueError, match="reason is required"):
        db.record_product_return(
            product_pk, 1, "damaged", "", 0, order_id
        )
    assert db.get_inventory_products()[0]["quantity"] == 0
    assert db.get_product_returns() == []
    assert db.get_stock_movements(product_pk) == []
