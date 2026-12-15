from datetime import date, timedelta

import pytest

import db
from app import app


@pytest.fixture
def settlement_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "settlements-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9601",
        "product_name": "Settlement Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "base_price": 25,
        "actual_base": 20,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Settlement Supplier",
    })
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "settlement.admin"
    return client, product_pk


def _checked_purchase(product_pk, location_id=1, expiry_date=None):
    purchase_order_id = db.create_purchase_order(
        "Settlement Supplier",
        [{"product_pk": product_pk, "quantity": 5, "unit_cost": 15}],
        location_id=location_id,
    )
    _purchase, items = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id,
        {items[0]["id"]: "5"},
        actor="receiver",
        expiry_dates=(
            {items[0]["id"]: expiry_date} if expiry_date else None
        ),
    )
    _purchase, items = db.get_purchase_order(purchase_order_id)
    db.review_purchase_order(
        purchase_order_id,
        {items[0]["id"]: "25"},
        actor="finance",
    )
    return purchase_order_id


def test_settlement_requires_received_reviewed_purchase_and_admin(settlement_client):
    client, product_pk = settlement_client
    purchase_order_id = db.create_purchase_order(
        "Settlement Supplier",
        [{"product_pk": product_pk, "quantity": 5, "unit_cost": 15}],
    )

    with pytest.raises(ValueError, match="fully received and finance-checked"):
        db.create_supplier_settlement(purchase_order_id)

    checked_id = _checked_purchase(product_pk)
    settlement_id = db.create_supplier_settlement(checked_id, actor="finance")
    assert db.create_supplier_settlement(checked_id, actor="finance") == settlement_id
    assert len(db.get_supplier_settlement_candidates()) == 0

    assert client.get("/admin/settlements").status_code == 200
    assert client.get(f"/admin/settlements/{settlement_id}").status_code == 200
    assert client.get(f"/admin/settlements/{settlement_id}/print").status_code == 200

    anonymous = app.test_client()
    assert anonymous.get("/admin/settlements").status_code == 302
    assert anonymous.post(
        f"/admin/settlements/{settlement_id}/send"
    ).status_code == 302


def test_supplier_return_adjustment_and_payment_lifecycle(settlement_client):
    _client, product_pk = settlement_client
    purchase_order_id = _checked_purchase(product_pk)
    settlement_id = db.create_supplier_settlement(
        purchase_order_id,
        actor="finance",
    )

    return_id = db.add_supplier_return(
        settlement_id,
        product_pk,
        2,
        "Damaged boxes",
        actor="finance",
    )
    db.update_supplier_settlement_adjustment(
        settlement_id,
        "-5",
        "Supplier credit",
    )
    figures = db.get_supplier_settlement(settlement_id)["figures"]
    assert figures["gross"] == 100
    assert figures["bill"] == 75
    assert figures["return_value"] == 40
    assert figures["payable"] == 55
    assert db.get_inventory_products()[0]["quantity"] == 3

    db.send_supplier_settlement(settlement_id)
    conn = db.get_db_connection()
    conn.execute(
        "UPDATE products SET actual_base = 99 WHERE id = ?",
        (product_pk,),
    )
    conn.commit()
    conn.close()
    saved = db.get_supplier_settlement(settlement_id)
    assert saved["status"] == "sent"
    assert saved["final_amount"] == 55
    assert saved["figures"]["gross"] == 100
    assert saved["supplier_returns"][0]["id"] == return_id

    with pytest.raises(ValueError, match="only be edited while"):
        db.delete_supplier_return(settlement_id, return_id)
    with pytest.raises(ValueError, match="Only draft"):
        db.update_supplier_settlement_adjustment(settlement_id, 0)

    db.confirm_supplier_settlement(settlement_id)
    db.pay_supplier_settlement(
        settlement_id,
        "2026-12-14",
        "bank_transfer",
        "BANK-123",
        actor="finance",
    )
    paid = db.get_supplier_settlement(settlement_id)
    assert paid["status"] == "paid"
    assert paid["paid_by"] == "finance"
    assert paid["pay_method"] == "bank_transfer"
    assert paid["pay_ref"] == "BANK-123"

    with pytest.raises(ValueError, match="Only confirmed"):
        db.pay_supplier_settlement(
            settlement_id, "2026-12-14", "cash", actor="finance"
        )


def test_draft_supplier_return_can_be_removed_and_stock_restored(settlement_client):
    _client, product_pk = settlement_client
    purchase_order_id = _checked_purchase(product_pk)
    settlement_id = db.create_supplier_settlement(purchase_order_id)

    return_id = db.add_supplier_return(
        settlement_id,
        product_pk,
        2,
        "Incorrect delivery",
        actor="finance",
    )
    with pytest.raises(ValueError, match="remaining received quantity"):
        db.add_supplier_return(
            settlement_id,
            product_pk,
            4,
            "Too many",
            actor="finance",
        )
    assert db.get_inventory_products()[0]["quantity"] == 3

    db.delete_supplier_return(settlement_id, return_id, actor="finance")
    assert db.get_inventory_products()[0]["quantity"] == 5
    assert db.get_supplier_settlement(settlement_id)["figures"]["return_value"] == 0


def test_supplier_return_tracks_purchase_location(settlement_client):
    _client, product_pk = settlement_client
    branch_id = db.create_stock_location("Supplier branch")
    purchase_order_id = _checked_purchase(product_pk, location_id=branch_id)
    settlement_id = db.create_supplier_settlement(purchase_order_id)

    return_id = db.add_supplier_return(
        settlement_id, product_pk, 1, "Damaged case", actor="finance"
    )
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 4
    assert db.get_inventory_products(1)[0]["quantity"] == 0

    db.delete_supplier_return(settlement_id, return_id, actor="finance")
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 5


def test_supplier_return_and_cancellation_update_expiry_batch_balance(
    settlement_client,
):
    _client, product_pk = settlement_client
    expiry_date = (date.today() + timedelta(days=30)).isoformat()
    purchase_order_id = _checked_purchase(
        product_pk, expiry_date=expiry_date
    )
    settlement_id = db.create_supplier_settlement(purchase_order_id)

    return_id = db.add_supplier_return(
        settlement_id, product_pk, 2, "Damaged batch", actor="finance"
    )
    batches = db.get_expiring_purchase_batches(through_date=expiry_date)
    assert len(batches) == 1
    assert batches[0]["quantity"] == 3

    db.delete_supplier_return(settlement_id, return_id, actor="finance")
    batches = db.get_expiring_purchase_batches(through_date=expiry_date)
    assert batches[0]["quantity"] == 5


def test_settlement_cannot_be_sent_without_actual_base(settlement_client):
    _client, product_pk = settlement_client
    purchase_order_id = _checked_purchase(product_pk)
    conn = db.get_db_connection()
    conn.execute("UPDATE products SET actual_base = NULL WHERE id = ?", (product_pk,))
    conn.commit()
    conn.close()

    settlement_id = db.create_supplier_settlement(purchase_order_id)
    with pytest.raises(ValueError, match="Actual Base is missing"):
        db.send_supplier_settlement(settlement_id)
    assert db.get_supplier_settlement(settlement_id)["status"] == "draft"


def test_settlement_admin_forms_apply_the_lifecycle(settlement_client):
    client, product_pk = settlement_client
    purchase_order_id = _checked_purchase(product_pk)
    response = client.post(
        f"/admin/purchases/{purchase_order_id}/settlement",
        follow_redirects=False,
    )
    assert response.status_code == 302
    settlement_id = db.get_supplier_settlement_for_purchase(purchase_order_id)

    response = client.post(
        f"/admin/settlements/{settlement_id}/returns",
        data={
            "product_pk": str(product_pk),
            "quantity": "1",
            "reason": "Damaged in transit",
        },
    )
    assert response.status_code == 302
    response = client.post(
        f"/admin/settlements/{settlement_id}/adjust",
        data={"adjustment": "2", "adjustment_note": "Freight"},
    )
    assert response.status_code == 302
    response = client.post(f"/admin/settlements/{settlement_id}/send")
    assert response.status_code == 302
    response = client.post(f"/admin/settlements/{settlement_id}/confirm")
    assert response.status_code == 302
    response = client.post(
        f"/admin/settlements/{settlement_id}/pay",
        data={
            "paid_at": "2026-12-14",
            "pay_method": "cash",
            "pay_ref": "RECEIPT-1",
        },
    )
    assert response.status_code == 302
    assert db.get_supplier_settlement(settlement_id)["status"] == "paid"
