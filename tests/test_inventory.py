from datetime import date, timedelta
import sqlite3

import pytest

import db
from app import app


@pytest.fixture
def inventory_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "inventory-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9301",
        "product_name": "Inventory Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "Test Supplier",
        "has_image": False,
    })
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "inventory.admin"
    return client, product_pk


def test_stock_receipts_and_issues_are_atomic_and_cannot_go_negative(inventory_client):
    _client, product_pk = inventory_client
    assert db.get_inventory_products()[0]["quantity"] == 0

    receipt_id = db.record_stock_movement(
        product_pk, "12.5", "receipt", reference="DEL-100", actor="admin"
    )
    issue_id = db.record_stock_movement(
        product_pk, 2.5, "issue", reference="ISS-100", actor="admin"
    )

    assert receipt_id != issue_id
    assert db.get_inventory_products()[0]["quantity"] == 10
    ledger = db.get_stock_movements(product_pk)
    assert [movement["movement_type"] for movement in ledger] == ["issue", "receipt"]
    assert ledger[0]["delta"] == -2.5
    assert ledger[0]["balance_after"] == 10

    with pytest.raises(ValueError, match="Insufficient stock"):
        db.record_stock_movement(product_pk, 11, "issue")
    assert db.get_inventory_products()[0]["quantity"] == 10
    assert len(db.get_stock_movements(product_pk)) == 2


def test_warehouse_shop_moves_stock_between_independent_balances(inventory_client):
    _client, product_pk = inventory_client
    shop_id = db.create_stock_location(
        "Warehouse shop", kind="warehouse_shop"
    )
    db.record_stock_movement(
        product_pk, 10, "receipt", location_id=shop_id
    )

    db.transfer_stock_display(product_pk, 4, shop_id, "to_display")
    product = db.get_inventory_products(shop_id)[0]
    assert product["quantity"] == 6
    assert product["display_quantity"] == 4

    db.transfer_stock_display(product_pk, 2, shop_id, "to_warehouse")
    product = db.get_inventory_products(shop_id)[0]
    assert product["quantity"] == 8
    assert product["display_quantity"] == 2

    assert db.transfer_all_stock_to_display(shop_id) == 1
    product = db.get_inventory_products(shop_id)[0]
    assert product["quantity"] == 0
    assert product["display_quantity"] == 10
    ledger = db.get_stock_movements(product_pk, location_id=shop_id)
    assert [movement["zone"] for movement in ledger[:2]] == [
        "display", "warehouse"
    ]

    with pytest.raises(ValueError, match="warehouse-shop location"):
        db.transfer_stock_display(product_pk, 1, 1, "to_display")


def test_location_classification_metadata_and_safe_archiving(inventory_client):
    client, _product_pk = inventory_client
    response = client.post(
        "/admin/inventory/locations",
        data={
            "name": "Downtown Branch",
            "classification": "main_branch",
            "city": "Yangon",
            "land_width": "20",
            "land_length": "30",
            "building_width": "12.5",
            "building_length": "18",
            "floors": "3",
            "note": "Main city sales branch",
        },
    )
    assert response.status_code == 302
    location = next(
        row for row in db.get_stock_locations() if row["name"] == "Downtown Branch"
    )
    location_id = location["id"]
    assert location["classification"] == "main_branch"
    assert location["city"] == "Yangon"
    assert location["land_width"] == 20
    assert location["building_length"] == 18
    assert location["floors"] == "3"

    page = client.get("/admin/inventory")
    assert page.status_code == 200
    assert b"Main branch" in page.data
    assert b"Yangon" in page.data

    edited = client.post(
        f"/admin/inventory/locations/{location_id}/edit",
        data={
            "name": "Downtown HQ Branch",
            "parent_location_id": "",
            "classification": "hq_branch",
            "city": "Mandalay",
            "land_width": "22",
            "land_length": "30",
            "building_width": "12.5",
            "building_length": "18",
            "floors": "4",
            "note": "Updated branch details",
        },
    )
    assert edited.status_code == 302
    location = next(
        row
        for row in db.get_stock_locations()
        if row["id"] == location_id
    )
    assert location["name"] == "Downtown HQ Branch"
    assert location["classification"] == "hq_branch"
    assert location["city"] == "Mandalay"
    assert location["land_width"] == 22

    child_id = db.create_stock_location(
        "Branch storeroom",
        parent_location_id=location_id,
        classification="sub_warehouse",
    )
    with pytest.raises(ValueError, match="child locations"):
        db.delete_stock_location(location_id)
    with pytest.raises(ValueError, match="own child"):
        db.update_stock_location(
            location_id,
            "Downtown HQ Branch",
            parent_location_id=child_id,
            classification="hq_branch",
        )

    db.delete_stock_location(child_id)
    db.create_stock_place(location_id, "Empty shelf", kind="shelf")
    db.delete_stock_location(location_id)
    assert location_id not in {row["id"] for row in db.get_stock_locations()}
    conn = db.get_db_connection()
    try:
        assert conn.execute(
            "SELECT active FROM stock_storage_places WHERE location_id = ?",
            (location_id,),
        ).fetchone()["active"] == 0
    finally:
        conn.close()
    with pytest.raises(ValueError, match="default stock location"):
        db.delete_stock_location(1)


def test_stock_loss_creates_an_audited_ledger_issue_atomically(inventory_client):
    _client, product_pk = inventory_client
    db.record_stock_movement(product_pk, 5, "receipt")

    loss_id = db.record_stock_loss(
        product_pk,
        "2",
        1,
        "damage",
        "Broken packaging",
        note="Two units",
        actor="stock.admin",
    )
    assert loss_id == 1
    assert db.get_inventory_products(1)[0]["quantity"] == 3
    loss = db.get_stock_losses(1)[0]
    assert loss["kind"] == "damage"
    assert loss["quantity"] == 2
    assert loss["reason"] == "Broken packaging"
    assert loss["note"] == "Two units"
    movement = db.get_stock_movements(product_pk, location_id=1)[0]
    assert movement["movement_type"] == "damage"
    assert movement["reference"] == f"LOSS-{movement['id']}"

    with pytest.raises(ValueError, match="Insufficient stock"):
        db.record_stock_loss(product_pk, 4, 1, "loss", "Missing stock")
    assert db.get_inventory_products(1)[0]["quantity"] == 3
    assert len(db.get_stock_losses(1)) == 1


def test_stock_loss_admin_page_records_and_lists_loss(inventory_client):
    client, product_pk = inventory_client
    db.record_stock_movement(product_pk, 4, "receipt")

    page = client.get("/admin/inventory/losses?location_id=1")
    assert page.status_code == 200
    assert b"Record a loss" in page.data
    response = client.post(
        "/admin/inventory/losses",
        data={
            "location_id": "1",
            "product_pk": str(product_pk),
            "quantity": "1",
            "kind": "expiry",
            "reason": "Expired stock",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Stock loss #1 recorded." in response.data
    assert b"Expired" in response.data
    assert db.get_inventory_products(1)[0]["quantity"] == 3


def test_storage_places_track_nested_stock_and_reconcile_issues(inventory_client):
    _client, product_pk = inventory_client
    db.record_stock_movement(product_pk, 10, "receipt")
    inside_id = db.create_stock_place(1, "Inside", kind="inside")
    shelf_id = db.create_stock_place(
        1, "Shelf A", kind="shelf", parent_id=inside_id
    )
    second_shelf_id = db.create_stock_place(
        1, "Shelf B", kind="shelf", parent_id=inside_id
    )

    db.move_stock_between_places(product_pk, 6, 1, None, shelf_id)
    db.move_stock_between_places(product_pk, 2, 1, shelf_id, second_shelf_id)
    db.move_stock_between_places(product_pk, 1, 1, second_shelf_id, None)
    with pytest.raises(ValueError, match="Insufficient stock"):
        db.move_stock_between_places(product_pk, 5, 1, shelf_id, None)

    assert db.get_inventory_products(1)[0]["quantity"] == 10
    places = {place["id"]: place for place in db.get_stock_places(1)}
    assert places[shelf_id]["path"] == "Inside / Shelf A"
    assert places[shelf_id]["stock_quantity"] == 4
    assert places[second_shelf_id]["stock_quantity"] == 1

    db.record_stock_movement(product_pk, 7, "issue")
    balances = {
        row["place_id"]: row["quantity"]
        for row in db.get_stock_place_balances(1)
    }
    assert db.get_inventory_products(1)[0]["quantity"] == 3
    assert balances == {shelf_id: 2, second_shelf_id: 1}

    with pytest.raises(ValueError, match="child places"):
        db.delete_stock_place(1, inside_id)
    with pytest.raises(ValueError, match="Move the stock"):
        db.delete_stock_place(1, shelf_id)
    db.move_stock_between_places(product_pk, 2, 1, shelf_id, None)
    db.delete_stock_place(1, shelf_id)
    db.move_stock_between_places(product_pk, 1, 1, second_shelf_id, None)
    db.delete_stock_place(1, second_shelf_id)
    db.delete_stock_place(1, inside_id)
    assert db.get_stock_places(1) == []


def test_storage_place_admin_routes_and_place_specific_loss(inventory_client):
    client, product_pk = inventory_client
    db.record_stock_movement(product_pk, 6, "receipt")

    page = client.get("/admin/inventory/places?location_id=1")
    assert page.status_code == 200
    created = client.post(
        "/admin/inventory/places",
        data={
            "location_id": "1",
            "action": "create",
            "name": "Shelf A",
            "kind": "shelf",
        },
    )
    assert created.status_code == 302
    place_id = db.get_stock_places(1)[0]["id"]
    moved = client.post(
        "/admin/inventory/places",
        data={
            "location_id": "1",
            "action": "move",
            "product_pk": str(product_pk),
            "quantity": "3",
            "from_place_id": "",
            "to_place_id": str(place_id),
        },
        follow_redirects=True,
    )
    assert moved.status_code == 200
    assert b"Shelf A" in moved.data

    loss = client.post(
        "/admin/inventory/losses",
        data={
            "location_id": "1",
            "product_pk": str(product_pk),
            "quantity": "1",
            "kind": "damage",
            "place_id": str(place_id),
            "reason": "Damaged on shelf",
        },
        follow_redirects=True,
    )
    assert loss.status_code == 200
    assert b"Shelf A" in loss.data
    assert db.get_inventory_products(1)[0]["quantity"] == 5
    assert db.get_stock_place_balances(1)[0]["quantity"] == 2


def test_stock_count_requires_complete_entries_and_approval_reconciles_once(inventory_client):
    _client, product_pk = inventory_client
    db.record_stock_movement(product_pk, 10, "receipt")
    count_id = db.create_stock_count(actor="counter")
    count, lines = db.get_stock_count(count_id)
    assert count["status"] == "draft"
    assert len(lines) == 1

    with pytest.raises(ValueError, match="every product"):
        db.approve_stock_count(count_id, actor="approver")
    assert db.get_inventory_products()[0]["quantity"] == 10

    db.save_stock_count(count_id, {lines[0]["id"]: "7"})
    db.approve_stock_count(count_id, actor="approver")

    count, lines = db.get_stock_count(count_id)
    assert count["status"] == "approved"
    assert count["approved_by"] == "approver"
    assert lines[0]["counted_quantity"] == 7
    assert db.get_inventory_products()[0]["quantity"] == 7
    adjustment = db.get_stock_movements(product_pk)[0]
    assert adjustment["movement_type"] == "count_adjustment"
    assert adjustment["delta"] == -3

    with pytest.raises(ValueError, match="already approved"):
        db.approve_stock_count(count_id, actor="approver")
    with pytest.raises(ValueError, match="cannot be changed"):
        db.save_stock_count(count_id, {lines[0]["id"]: 8})
    with pytest.raises(ValueError, match="cannot be deleted"):
        db.delete_stock_count(count_id)


def test_location_transfer_and_count_reconcile_each_location_independently(inventory_client):
    _client, product_pk = inventory_client
    branch_id = db.create_stock_location("North Branch", actor="admin")
    db.record_stock_movement(product_pk, 10, "receipt")

    db.transfer_stock(product_pk, 4, 1, branch_id, actor="admin")
    assert db.get_inventory_products(1)[0]["quantity"] == 6
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 4
    assert db.get_stock_movements(product_pk, location_id=1)[0]["movement_type"] == "location_transfer_out"
    assert db.get_stock_movements(product_pk, location_id=branch_id)[0]["movement_type"] == "location_transfer_in"

    with pytest.raises(ValueError, match="Insufficient stock"):
        db.transfer_stock(product_pk, 5, branch_id, 1)
    assert db.get_inventory_products(1)[0]["quantity"] == 6
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 4

    count_id = db.create_stock_count(actor="counter", location_id=branch_id)
    _count, lines = db.get_stock_count(count_id)
    db.save_stock_count(count_id, {lines[0]["id"]: "3"})
    db.approve_stock_count(count_id, actor="approver")
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 3
    assert db.get_inventory_products(1)[0]["quantity"] == 6


def test_tracked_transfer_partial_receipt_shortage_and_return_preserve_batches(
    inventory_client,
):
    _client, product_pk = inventory_client
    branch_id = db.create_stock_location("Transfer destination")
    expiry_date = (date.today() + timedelta(days=30)).isoformat()
    purchase_order_id = db.create_purchase_order(
        "Transfer batch supplier",
        [{"product_pk": product_pk, "quantity": 10, "unit_cost": 2}],
    )
    _order, purchase_items = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id,
        {purchase_items[0]["id"]: "10"},
        expiry_dates={purchase_items[0]["id"]: expiry_date},
    )

    transfer_id = db.create_stock_transfer(
        1,
        branch_id,
        [{"product_pk": product_pk, "quantity": "6"}],
        actor="sender",
        note="Route 1",
    )
    transfer, items = db.get_stock_transfer(transfer_id)
    assert transfer["status"] == "pending"
    assert items[0]["quantity"] == 6
    assert db.get_inventory_products(1)[0]["quantity"] == 10

    assert db.act_on_stock_transfer(transfer_id, "loading", actor="sender") == "loading"
    assert db.get_inventory_products(1)[0]["quantity"] == 4
    assert db.act_on_stock_transfer(transfer_id, "send", actor="sender") == "transit"
    assert db.act_on_stock_transfer(
        transfer_id,
        "arrive",
        received_quantities={items[0]["id"]: "2"},
        actor="receiver",
    ) == "partial"
    assert db.act_on_stock_transfer(
        transfer_id,
        "shortage",
        shortage_quantities={items[0]["id"]: "1"},
        shortage_kind="damage",
        reason="Damaged in transit",
        actor="receiver",
    ) == "partial"
    assert db.act_on_stock_transfer(
        transfer_id, "return", reason="Return remaining", actor="sender"
    ) == "returned"

    transfer, items = db.get_stock_transfer(transfer_id)
    assert transfer["status"] == "returned"
    assert items[0]["received_quantity"] == 2
    assert items[0]["shortage_quantity"] == 1
    assert db.get_inventory_products(1)[0]["quantity"] == 7
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 2
    assert db.get_stock_transfer_shortages(transfer_id)[0]["kind"] == "damage"

    conn = db.get_db_connection()
    try:
        batch_id = conn.execute(
            "SELECT id FROM purchase_receipt_batches WHERE purchase_order_id = ?",
            (purchase_order_id,),
        ).fetchone()["id"]
        balances = {
            row["location_id"]: row["remaining_base_quantity"]
            for row in conn.execute(
                "SELECT location_id, remaining_base_quantity "
                "FROM stock_batch_balances WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
        }
    finally:
        conn.close()
    assert balances == {1: 7, branch_id: 2}


def test_tracked_transfer_rejects_insufficient_stock_without_partial_effects(
    inventory_client,
):
    _client, product_pk = inventory_client
    branch_id = db.create_stock_location("No stock destination")
    transfer_id = db.create_stock_transfer(
        1,
        branch_id,
        [{"product_pk": product_pk, "quantity": 2}],
    )
    movements_before = db.get_stock_movements(product_pk)

    with pytest.raises(ValueError, match="Insufficient stock"):
        db.act_on_stock_transfer(transfer_id, "loading")

    transfer, _items = db.get_stock_transfer(transfer_id)
    assert transfer["status"] == "pending"
    assert db.get_inventory_products(1)[0]["quantity"] == 0
    assert db.get_stock_movements(product_pk) == movements_before


def test_tracked_transfer_requires_loading_before_dispatch_and_can_be_cancelled(
    inventory_client,
):
    _client, product_pk = inventory_client
    branch_id = db.create_stock_location("Cancelled transfer destination")
    transfer_id = db.create_stock_transfer(
        1,
        branch_id,
        [{"product_pk": product_pk, "quantity": 1}],
    )

    with pytest.raises(ValueError, match="not valid"):
        db.act_on_stock_transfer(transfer_id, "send")
    assert db.act_on_stock_transfer(transfer_id, "cancel") == "cancelled"
    assert db.get_stock_transfer(transfer_id)[0]["status"] == "cancelled"
    assert db.get_inventory_products(1)[0]["quantity"] == 0


def test_tracked_transfer_admin_flow_creates_dispatches_and_receives(
    inventory_client,
):
    client, product_pk = inventory_client
    branch_id = db.create_stock_location("Tracked route destination")
    db.record_stock_movement(product_pk, 5, "receipt")

    listing = client.get("/admin/inventory/transfers")
    assert listing.status_code == 200
    assert b"Create a transfer" in listing.data
    created = client.post(
        "/admin/inventory/transfers",
        data={
            "from_location_id": "1",
            "to_location_id": str(branch_id),
            "product_pk": [str(product_pk)],
            "quantity": ["2"],
            "note": "Dispatch test",
        },
    )
    assert created.status_code == 302
    transfer_id = int(created.headers["Location"].rsplit("/", 1)[1])
    detail_url = f"/admin/inventory/transfers/{transfer_id}"
    assert client.get(detail_url).status_code == 200

    for action in ("loading", "send"):
        response = client.post(
            f"{detail_url}/action",
            data={"action": action},
        )
        assert response.status_code == 302
    transfer, items = db.get_stock_transfer(transfer_id)
    assert transfer["status"] == "transit"
    received = client.post(
        f"{detail_url}/action",
        data={
            "action": "arrive",
            f"received_{items[0]['id']}": "2",
        },
        follow_redirects=True,
    )
    assert received.status_code == 200
    assert b"Stock transfer updated." in received.data
    assert db.get_stock_transfer(transfer_id)[0]["status"] == "arrived"
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 2


def test_purchase_receipt_posts_to_selected_location(inventory_client):
    _client, product_pk = inventory_client
    branch_id = db.create_stock_location("South Branch")
    purchase_order_id = db.create_purchase_order(
        "Test Supplier",
        [{"product_pk": product_pk, "quantity": 3, "unit_cost": 2}],
        location_id=branch_id,
    )
    _purchase_order, items = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id, {items[0]["id"]: "3"}, actor="receiver"
    )

    assert db.get_inventory_products(1)[0]["quantity"] == 0
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 3
    assert db.get_stock_movements(product_pk, location_id=branch_id)[0]["movement_type"] == "purchase_receipt"


def test_legacy_global_stock_balance_migrates_to_default_location(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy-stock.db"
    monkeypatch.setattr(db, "DATABASE_FILE", str(database_path))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    conn = sqlite3.connect(database_path)
    conn.execute("""
        CREATE TABLE stock_balances (
            product_pk INTEGER PRIMARY KEY,
            quantity REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute(
        "INSERT INTO stock_balances (product_pk, quantity) VALUES (77, 12)"
    )
    conn.commit()
    conn.close()

    db.init_db()

    conn = db.get_db_connection()
    try:
        balance = conn.execute(
            "SELECT quantity, location_id FROM stock_balances WHERE product_pk = 77"
        ).fetchone()
        assert tuple(balance) == (12, 1)
    finally:
        conn.close()


def test_inventory_pages_and_manual_movement_require_admin(inventory_client):
    client, product_pk = inventory_client
    anonymous = app.test_client()
    assert anonymous.get("/admin/inventory").status_code == 302
    assert anonymous.post(
        "/admin/inventory/movement",
        data={"product_pk": product_pk, "movement_type": "receipt", "quantity": 3},
    ).status_code == 302

    inventory = client.get("/admin/inventory")
    assert inventory.status_code == 200
    assert b"Current balances" in inventory.data

    response = client.post(
        "/admin/inventory/movement",
        data={
            "product_pk": product_pk,
            "movement_type": "receipt",
            "quantity": "3",
            "reference": "PO-123",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Stock movement recorded." in response.data
    assert db.get_inventory_products()[0]["quantity"] == 3

    counts = client.get("/admin/stock-counts")
    assert counts.status_code == 200
    create = client.post("/admin/stock-counts/create")
    assert create.status_code == 302
    assert "/admin/stock-counts/1" in create.headers["Location"]
    detail = client.get("/admin/stock-counts/1")
    assert detail.status_code == 200

    _count, lines = db.get_stock_count(1)
    saved = client.post(
        "/admin/stock-counts/1/save",
        data={f"count_{lines[0]['id']}": "3"},
        follow_redirects=True,
    )
    assert saved.status_code == 200
    approved = client.post(
        "/admin/stock-counts/1/approve",
        follow_redirects=True,
    )
    assert approved.status_code == 200
    assert db.get_inventory_products()[0]["quantity"] == 3


def test_location_admin_routes_create_and_transfer_stock(inventory_client):
    client, product_pk = inventory_client
    db.record_stock_movement(product_pk, 5, "receipt")

    created = client.post(
        "/admin/inventory/locations",
        data={"name": "East Branch"},
    )
    assert created.status_code == 302
    branch_id = int(created.headers["Location"].split("location_id=")[1])

    transferred = client.post(
        "/admin/inventory/transfer",
        data={
            "product_pk": product_pk,
            "from_location_id": 1,
            "to_location_id": branch_id,
            "quantity": "2",
        },
        follow_redirects=True,
    )
    assert transferred.status_code == 200
    assert b"both location ledgers were updated" in transferred.data
    assert db.get_inventory_products(1)[0]["quantity"] == 3
    assert db.get_inventory_products(branch_id)[0]["quantity"] == 2


def test_products_with_stock_history_cannot_be_deleted_or_reused(inventory_client):
    _client, product_pk = inventory_client
    db.record_stock_movement(product_pk, 2, "receipt")
    with pytest.raises(ValueError, match="cannot be deleted"):
        db.delete_product(product_pk)

    db.update_product(product_pk, {
        "product_id": "GTM - 9301",
        "product_name": "Inventory Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "Out Of Stock",
        "description": "",
        "supplier": "Test Supplier",
        "has_image": False,
    })
    with pytest.raises(ValueError, match="still has stock on hand"):
        db.reuse_product_id("GTM - 9301", {
            "product_name": "Replacement",
            "status": "In Stock",
        })


def test_purchase_order_partial_receipt_posts_stock_once(inventory_client):
    _client, product_pk = inventory_client
    purchase_order_id = db.create_purchase_order(
        "Test Supplier",
        [{"product_pk": product_pk, "quantity": 10, "unit_cost": 12.5}],
        invoice_number="INV-10",
        actor="buyer",
    )
    order, lines = db.get_purchase_order(purchase_order_id)
    assert order["status"] == "open"
    assert order["order_code"].startswith("PO-")
    assert db.get_inventory_products()[0]["quantity"] == 0

    status = db.receive_purchase_order(
        purchase_order_id, {lines[0]["id"]: "4"}, actor="receiver"
    )
    assert status == "partial"
    assert db.get_inventory_products()[0]["quantity"] == 4
    with pytest.raises(ValueError, match="Cannot receive more"):
        db.receive_purchase_order(
            purchase_order_id, {lines[0]["id"]: "7"}, actor="receiver"
        )
    assert db.get_inventory_products()[0]["quantity"] == 4

    status = db.receive_purchase_order(
        purchase_order_id, {lines[0]["id"]: "6"}, actor="receiver"
    )
    order, lines = db.get_purchase_order(purchase_order_id)
    assert status == "received"
    assert order["status"] == "received"
    assert lines[0]["received_quantity"] == 10
    assert db.get_inventory_products()[0]["quantity"] == 10
    movements = db.get_stock_movements(product_pk)
    assert len(movements) == 2
    assert all(row["movement_type"] == "purchase_receipt" for row in movements)
    with pytest.raises(ValueError, match="cannot be cancelled"):
        db.cancel_purchase_order(purchase_order_id)


def test_purchase_receipt_expiry_is_saved_per_partial_batch_and_listed(
    inventory_client,
):
    client, product_pk = inventory_client
    purchase_order_id = db.create_purchase_order(
        "Expiry Supplier",
        [{"product_pk": product_pk, "quantity": 10, "unit_cost": 12.5}],
    )
    _order, lines = db.get_purchase_order(purchase_order_id)
    line_id = lines[0]["id"]
    expiry_date = (date.today() + timedelta(days=14)).isoformat()

    client.post(
        f"/admin/purchases/{purchase_order_id}/receive",
        data={f"received_{line_id}": "4", f"expiry_{line_id}": expiry_date},
        follow_redirects=True,
    )
    with pytest.raises(ValueError, match="Expiry dates must use YYYY-MM-DD"):
        db.receive_purchase_order(
            purchase_order_id,
            {line_id: "1"},
            expiry_dates={line_id: "not-a-date"},
        )

    batches = db.get_expiring_purchase_batches(
        through_date=(date.today() + timedelta(days=60)).isoformat()
    )
    assert len(batches) == 1
    assert batches[0]["quantity"] == 4
    assert batches[0]["expiry_date"] == expiry_date
    assert batches[0]["days_left"] == 14
    page = client.get("/admin/expiry")
    assert page.status_code == 200
    assert b"Expiry Supplier" in page.data


def test_expiry_batches_deplete_fifo_and_follow_location_transfers(inventory_client):
    _client, product_pk = inventory_client
    branch_id = db.create_stock_location("Expiry branch")
    purchase_order_id = db.create_purchase_order(
        "FIFO Supplier",
        [{"product_pk": product_pk, "quantity": 5, "unit_cost": 10}],
    )
    _order, items = db.get_purchase_order(purchase_order_id)
    line_id = items[0]["id"]
    early_expiry = (date.today() + timedelta(days=10)).isoformat()
    later_expiry = (date.today() + timedelta(days=30)).isoformat()
    db.receive_purchase_order(
        purchase_order_id,
        {line_id: "2"},
        expiry_dates={line_id: early_expiry},
    )
    db.receive_purchase_order(
        purchase_order_id,
        {line_id: "3"},
        expiry_dates={line_id: later_expiry},
    )

    db.record_stock_movement(product_pk, 2, "issue")
    batches = db.get_expiring_purchase_batches(through_date=later_expiry)
    assert len(batches) == 1
    assert batches[0]["expiry_date"] == later_expiry
    assert batches[0]["quantity"] == 3

    db.transfer_stock(product_pk, 1, 1, branch_id)
    batches = db.get_expiring_purchase_batches(through_date=later_expiry)
    quantities_by_location = {
        batch["location_name"]: batch["quantity"] for batch in batches
    }
    assert quantities_by_location == {"Main warehouse": 2, "Expiry branch": 1}

    db.record_stock_movement(
        product_pk, 1, "issue", location_id=branch_id
    )
    batches = db.get_expiring_purchase_batches(through_date=later_expiry)
    assert len(batches) == 1
    assert batches[0]["location_name"] == "Main warehouse"
    assert batches[0]["quantity"] == 2


def test_expiry_batch_quantity_uses_pack_factor_snapshot(inventory_client):
    _client, base_pk = inventory_client
    pack_pk = db.add_product({
        "product_id": "GTM - 9303",
        "product_name": "Expiry Test Case",
        "upc": 3,
        "unit": "Case",
        "retail": 500,
        "wholesale": 400,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Test Supplier",
    })
    db.set_product_pack_link(pack_pk, base_pk, 6)
    expiry_date = (date.today() + timedelta(days=20)).isoformat()
    purchase_order_id = db.create_purchase_order(
        "Pack Supplier",
        [{"product_pk": pack_pk, "quantity": 3, "unit_cost": 50}],
    )
    _order, items = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id,
        {items[0]["id"]: "3"},
        expiry_dates={items[0]["id"]: expiry_date},
    )

    db.record_stock_movement(base_pk, 6, "issue")
    batches = db.get_expiring_purchase_batches(through_date=expiry_date)
    assert len(batches) == 1
    assert batches[0]["received_quantity"] == 3
    assert batches[0]["quantity"] == 2
    assert batches[0]["unit"] == "Case"


def test_display_transfers_preserve_expiry_batch_balances(inventory_client):
    _client, product_pk = inventory_client
    shop_id = db.create_stock_location(
        "Expiry warehouse shop", kind="warehouse_shop"
    )
    expiry_date = (date.today() + timedelta(days=20)).isoformat()
    purchase_order_id = db.create_purchase_order(
        "Display batch supplier",
        [{"product_pk": product_pk, "quantity": 10, "unit_cost": 2}],
        location_id=shop_id,
    )
    _order, items = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id,
        {items[0]["id"]: "10"},
        expiry_dates={items[0]["id"]: expiry_date},
    )

    db.transfer_stock_display(product_pk, 4, shop_id, "to_display")
    expiring = db.get_expiring_purchase_batches(through_date=expiry_date)
    assert len(expiring) == 1
    assert expiring[0]["quantity"] == 10
    conn = db.get_db_connection()
    try:
        batch_id = conn.execute(
            "SELECT id FROM purchase_receipt_batches WHERE purchase_order_id = ?",
            (purchase_order_id,),
        ).fetchone()["id"]
        warehouse = conn.execute(
            """
            SELECT remaining_base_quantity FROM stock_batch_balances
            WHERE batch_id = ? AND location_id = ?
            """,
            (batch_id, shop_id),
        ).fetchone()["remaining_base_quantity"]
        display = conn.execute(
            """
            SELECT remaining_base_quantity FROM stock_display_batch_balances
            WHERE batch_id = ? AND location_id = ?
            """,
            (batch_id, shop_id),
        ).fetchone()["remaining_base_quantity"]
    finally:
        conn.close()
    assert warehouse == 6
    assert display == 4


def test_legacy_expiry_batches_migrate_to_location_balances(inventory_client):
    _client, product_pk = inventory_client
    expiry_date = (date.today() + timedelta(days=20)).isoformat()
    purchase_order_id = db.create_purchase_order(
        "Legacy Supplier",
        [{"product_pk": product_pk, "quantity": 4, "unit_cost": 10}],
    )
    _order, items = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id,
        {items[0]["id"]: "4"},
        expiry_dates={items[0]["id"]: expiry_date},
    )

    conn = db.get_db_connection()
    conn.execute("DROP TABLE stock_batch_balances")
    conn.execute(
        "ALTER TABLE purchase_receipt_batches DROP COLUMN stock_location_id"
    )
    conn.execute(
        "ALTER TABLE purchase_receipt_batches DROP COLUMN stock_pack_factor"
    )
    conn.commit()
    conn.close()
    db.init_db()

    batches = db.get_expiring_purchase_batches(through_date=expiry_date)
    assert len(batches) == 1
    assert batches[0]["location_name"] == "Main warehouse"
    assert batches[0]["quantity"] == 4


def test_received_purchase_requires_review_before_base_price_update(inventory_client):
    _client, product_pk = inventory_client
    purchase_order_id = db.create_purchase_order(
        "Test Supplier",
        [{"product_pk": product_pk, "quantity": 3, "unit_cost": 14}],
    )
    _order, lines = db.get_purchase_order(purchase_order_id)

    with pytest.raises(ValueError, match="fully received"):
        db.review_purchase_order(
            purchase_order_id, {lines[0]["id"]: "15"}, actor="finance"
        )

    db.receive_purchase_order(
        purchase_order_id, {lines[0]["id"]: "3"}, actor="receiver"
    )
    _order, lines = db.get_purchase_order(purchase_order_id)
    db.review_purchase_order(
        purchase_order_id, {lines[0]["id"]: "15"}, actor="finance"
    )

    purchase_order, _lines = db.get_purchase_order(purchase_order_id)
    product = db.get_product(product_pk, include_internal=True)
    history = db.get_price_history("GTM - 9301")
    assert purchase_order["checked_by"] == "finance"
    assert purchase_order["checked_at"]
    assert product["Base Price"] == 15
    assert history[0]["source"] == "purchase_check"
    assert history[0]["new_base_price"] == 15
    with pytest.raises(ValueError, match="already been reviewed"):
        db.review_purchase_order(
            purchase_order_id, {lines[0]["id"]: "16"}, actor="finance"
        )
    with pytest.raises(ValueError, match="after cancellation or finance check"):
        db.update_purchase_order_costing(
            purchase_order_id, extra_cost=10, extra_note="Late change"
        )
    assert db.get_product(product_pk, include_internal=True)["Base Price"] == 15


def test_purchase_costing_and_currency_memo_are_saved_separately(inventory_client):
    client, product_pk = inventory_client
    db.update_product(product_pk, {
        "product_id": "GTM - 9301",
        "product_name": "Inventory Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "risk_pct": 10,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Test Supplier",
    })
    purchase_order_id = db.create_purchase_order(
        "Test Supplier",
        [{"product_pk": product_pk, "quantity": 10, "unit_cost": 12}],
        extra_cost="60",
        extra_note="Transport",
        fx_currency="USD",
        fx_amount="5",
        fx_rate="2100",
    )
    order, _lines = db.get_purchase_order(purchase_order_id)
    page = client.get(f"/admin/purchases/{purchase_order_id}")

    assert order["extra_cost"] == 60
    assert order["extra_note"] == "Transport"
    assert (order["fx_currency"], order["fx_amount"], order["fx_rate"]) == (
        "USD", 5, 2100
    )
    assert b"Indicative product cost" in page.data
    assert b"192.00 Ks" in page.data
    assert b"USD" in page.data
    update = client.post(
        f"/admin/purchases/{purchase_order_id}/costing",
        data={
            "extra_cost": "60",
            "extra_note": "Transport",
            "fx_currency": "USD",
            "fx_amount": "5",
            "fx_rate": "2100",
        },
        follow_redirects=True,
    )
    assert update.status_code == 200
    assert b"Purchase costing notes updated." in update.data

    with pytest.raises(ValueError, match="supported foreign currency"):
        db.create_purchase_order(
            "Test Supplier",
            [{"product_pk": product_pk, "quantity": 1, "unit_cost": 1}],
            fx_currency="EUR",
            fx_rate=1,
        )


def test_open_purchase_order_can_be_cancelled_without_stock_changes(inventory_client):
    _client, product_pk = inventory_client
    purchase_order_id = db.create_purchase_order(
        "Test Supplier",
        [{"product_pk": product_pk, "quantity": 2, "unit_cost": 5}],
    )
    order, _lines = db.get_purchase_order(purchase_order_id)
    db.cancel_purchase_order(purchase_order_id)
    order, _lines = db.get_purchase_order(purchase_order_id)
    assert order["status"] == "cancelled"
    assert db.get_inventory_products()[0]["quantity"] == 0


def test_pack_link_pools_stock_and_unlink_splits_full_packs(inventory_client):
    client, base_pk = inventory_client
    pack_pk = db.add_product({
        "product_id": "GTM - 9302",
        "product_name": "Inventory Test Product Case",
        "upc": 2,
        "unit": "Case",
        "retail": 500,
        "wholesale": 400,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Test Supplier",
    })
    editor = client.get(f"/admin/products/{pack_pk}/edit")
    assert editor.status_code == 200
    assert b"Link this product as a pack of" in editor.data
    db.record_stock_movement(base_pk, 24, "receipt")
    db.record_stock_movement(pack_pk, 2, "receipt")

    linked = client.post(
        f"/admin/products/{pack_pk}/pack-link",
        data={"base_product_pk": str(base_pk), "pack_factor": "6"},
    )
    assert linked.status_code == 302
    inventory = {row["id"]: row for row in db.get_inventory_products()}
    assert inventory[base_pk]["quantity"] == 36
    assert inventory[pack_pk]["quantity"] == 6
    assert inventory[pack_pk]["pool_quantity"] == 36

    purchase_order_id = db.create_purchase_order(
        "Test Supplier",
        [{"product_pk": pack_pk, "quantity": 2, "unit_cost": 50}],
    )
    _order, purchase_lines = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id,
        {purchase_lines[0]["id"]: "2"},
        actor="receiver",
    )
    inventory = {row["id"]: row for row in db.get_inventory_products()}
    assert inventory[base_pk]["quantity"] == 48
    assert inventory[pack_pk]["quantity"] == 8

    db.record_stock_movement(pack_pk, 1, "issue")
    inventory = {row["id"]: row for row in db.get_inventory_products()}
    assert inventory[base_pk]["quantity"] == 42
    assert inventory[pack_pk]["quantity"] == 7
    with pytest.raises(ValueError, match="whole-pack"):
        db.record_stock_movement(pack_pk, 0.5, "issue")
    with pytest.raises(ValueError, match="Insufficient stock"):
        db.record_stock_movement(pack_pk, 8, "issue")

    unlinked = client.post(
        f"/admin/products/{pack_pk}/pack-unlink",
        data={"packs": "2"},
    )
    assert unlinked.status_code == 302
    inventory = {row["id"]: row for row in db.get_inventory_products()}
    assert inventory[base_pk]["quantity"] == 30
    assert inventory[pack_pk]["quantity"] == 2
    assert db.get_product_pack_info(pack_pk)["is_pack"] is False


def test_stock_count_counts_pack_family_once_in_base_units(inventory_client):
    _client, base_pk = inventory_client
    pack_pk = db.add_product({
        "product_id": "GTM - 9302",
        "product_name": "Inventory Test Product Case",
        "unit": "Case",
        "retail": 500,
        "wholesale": 400,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Test Supplier",
    })
    db.record_stock_movement(base_pk, 24, "receipt")
    db.set_product_pack_link(pack_pk, base_pk, 6)

    count_id = db.create_stock_count(actor="counter")
    _count, lines = db.get_stock_count(count_id)
    assert len(lines) == 1
    assert lines[0]["product_pk"] == base_pk
    assert lines[0]["pack_count"] == 1

    db.save_stock_count(count_id, {lines[0]["id"]: "18"})
    db.approve_stock_count(count_id, actor="approver")
    inventory = {row["id"]: row for row in db.get_inventory_products()}
    assert inventory[base_pk]["quantity"] == 18
    assert inventory[pack_pk]["quantity"] == 3


def test_purchase_order_routes_create_and_receive(inventory_client):
    client, product_pk = inventory_client
    assert app.test_client().get("/admin/purchases").status_code == 302
    assert client.get("/admin/purchases").status_code == 200
    assert client.get("/admin/purchases/new").status_code == 200
    response = client.post(
        "/admin/purchases/new",
        data={
            "supplier": "Test Supplier",
            "invoice_number": "INV-UI",
            "order_date": "2026-10-31",
            "product_pk": [str(product_pk)],
            "quantity": ["5"],
            "unit_cost": ["2.5"],
            "extra_cost": "10",
            "extra_note": "Transport",
            "fx_currency": "USD",
            "fx_amount": "5",
            "fx_rate": "2100",
        },
    )
    assert response.status_code == 302
    assert "/admin/purchases/1" in response.headers["Location"]
    detail = client.get("/admin/purchases/1")
    assert detail.status_code == 200
    assert b"INV-UI" in detail.data
    assert b"Transport" in detail.data
    assert b"USD" in detail.data

    _order, lines = db.get_purchase_order(1)
    receipt = client.post(
        "/admin/purchases/1/receive",
        data={f"received_{lines[0]['id']}": "5"},
        follow_redirects=True,
    )
    assert receipt.status_code == 200
    assert b"Received quantities added to inventory" in receipt.data
    assert db.get_inventory_products()[0]["quantity"] == 5

    _order, lines = db.get_purchase_order(1)
    detail = client.get("/admin/purchases/1")
    assert b"Finance check" in detail.data
    checked = client.post(
        "/admin/purchases/1/check",
        data={f"base_price_{lines[0]['id']}": "3"},
        follow_redirects=True,
    )
    assert checked.status_code == 200
    assert b"Purchase checked." in checked.data
    assert db.get_product(product_pk, include_internal=True)["Base Price"] == 3


def test_open_purchase_order_prevents_product_reuse_or_deletion(inventory_client):
    _client, product_pk = inventory_client
    db.create_purchase_order(
        "Test Supplier",
        [{"product_pk": product_pk, "quantity": 1, "unit_cost": 5}],
    )
    db.update_product(product_pk, {
        "product_id": "GTM - 9301",
        "product_name": "Inventory Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "Out Of Stock",
        "description": "",
        "supplier": "Test Supplier",
        "has_image": False,
    })
    with pytest.raises(ValueError, match="open purchase order"):
        db.reuse_product_id("GTM - 9301", {
            "product_name": "Replacement",
            "status": "In Stock",
        })
    with pytest.raises(ValueError, match="open purchase order"):
        db.delete_product(product_pk)
