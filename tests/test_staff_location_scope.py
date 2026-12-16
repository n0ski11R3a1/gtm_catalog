import db
import pytest
from werkzeug.security import generate_password_hash

from app import app


@pytest.fixture
def staff_location_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "staff-locations.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    role_id = db.create_staff_role(
        "stock_operator",
        "Stock operator",
        [
            "admin.access",
            "inventory.manage",
            "stock_counts.manage",
            "purchases.manage",
        ],
    )
    staff_user_id = db.create_staff_user(
        "stock.user",
        "Stock User",
        generate_password_hash("staff-password-123"),
        role_id,
        actor="owner",
    )
    product_pk = db.add_product({
        "product_id": "GTM - SCOPE-1",
        "product_name": "Location Scope Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "category": "Test",
        "status": "In Stock",
    })
    branch_id = db.create_stock_location("Branch stockroom", actor="owner")
    child_id = db.create_stock_location(
        "Branch sub-location",
        actor="owner",
        parent_location_id=branch_id,
    )
    sibling_id = db.create_stock_location("Other warehouse", actor="owner")
    return staff_user_id, role_id, product_pk, branch_id, child_id, sibling_id


def _logged_in_stock_client():
    client = app.test_client()
    response = client.post(
        "/login",
        data={"username": "stock.user", "password": "staff-password-123"},
    )
    assert response.status_code == 302
    return client


def test_new_stock_staff_defaults_to_main_location(staff_location_setup):
    staff_user_id, _role_id, _product_pk, _branch_id, _child_id, _sibling_id = (
        staff_location_setup
    )
    assert db.get_staff_user_stock_location_ids(staff_user_id) == [1]
    assert db.get_staff_user_home_stock_location_id(staff_user_id) == 1
    staff_user = next(
        user for user in db.get_staff_users() if user["id"] == staff_user_id
    )
    assert staff_user["stock_location_ids"] == [1]


def test_owner_assignments_scope_inventory_counts_and_purchases(
    staff_location_setup,
):
    staff_user_id, role_id, product_pk, branch_id, child_id, sibling_id = (
        staff_location_setup
    )
    owner_client = app.test_client()
    with owner_client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    updated = owner_client.post(
        f"/admin/users/{staff_user_id}/edit",
        data={
            "display_name": "Stock User",
            "team": "",
            "department_id": "",
            "role_id": str(role_id),
            "active": "1",
            "password": "",
            "stock_location_ids": [str(branch_id)],
            "home_stock_location_id": str(branch_id),
        },
    )
    assert updated.status_code == 302
    assert db.get_staff_user_stock_location_ids(staff_user_id) == [branch_id]
    assert db.get_staff_user_home_stock_location_id(staff_user_id) == branch_id

    invalid_home = owner_client.post(
        f"/admin/users/{staff_user_id}/edit",
        data={
            "display_name": "Stock User",
            "team": "",
            "department_id": "",
            "role_id": str(role_id),
            "active": "1",
            "password": "",
            "stock_location_ids": [str(branch_id)],
            "home_stock_location_id": str(sibling_id),
        },
    )
    assert invalid_home.status_code == 302
    assert db.get_staff_user_home_stock_location_id(staff_user_id) == branch_id

    client = _logged_in_stock_client()
    assert client.get("/admin/inventory").status_code == 200
    branch_inventory = client.get(
        f"/admin/inventory?location_id={branch_id}"
    )
    assert branch_inventory.status_code == 200
    assert b"Branch stockroom" in branch_inventory.data
    assert client.get(
        f"/admin/inventory?location_id={child_id}"
    ).status_code == 200
    assert client.get(
        f"/admin/inventory?location_id={sibling_id}"
    ).status_code == 403
    assert client.get("/admin/inventory?location_id=1").status_code == 403
    assert client.post(
        "/admin/inventory/movement",
        data={
            "product_pk": str(product_pk),
            "movement_type": "adjustment",
            "quantity": "1",
            "location_id": "1",
        },
    ).status_code == 403
    assert client.post(
        "/admin/inventory/transfer",
        data={
            "product_pk": str(product_pk),
            "quantity": "1",
            "from_location_id": str(branch_id),
            "to_location_id": str(sibling_id),
        },
    ).status_code == 403
    created = client.post(
        "/admin/stock-counts/create",
        data={"location_id": str(branch_id)},
    )
    assert created.status_code == 302
    count_id = int(created.headers["Location"].rsplit("/", 1)[1])
    assert client.get(f"/admin/stock-counts/{count_id}").status_code == 200
    main_count_id = db.create_stock_count(actor="owner", location_id=1)
    assert client.get(f"/admin/stock-counts/{main_count_id}").status_code == 403

    purchase_form = client.get("/admin/purchases/new")
    assert purchase_form.status_code == 200
    assert b"Branch stockroom" in purchase_form.data
    assert client.post(
        "/admin/purchases/new",
        data={
            "location_id": "1",
            "supplier": "Test supplier",
            "product_pk": [str(product_pk)],
            "quantity": ["1"],
            "unit_cost": ["10"],
        },
    ).status_code == 403

    main_order_id = db.create_purchase_order(
        "Main supplier",
        [{"product_pk": product_pk, "quantity": 1, "unit_cost": 10}],
        location_id=1,
    )
    branch_order_id = db.create_purchase_order(
        "Branch supplier",
        [{"product_pk": product_pk, "quantity": 1, "unit_cost": 10}],
        location_id=branch_id,
    )
    purchase_list = client.get("/admin/purchases")
    assert purchase_list.status_code == 200
    assert b"Branch supplier" in purchase_list.data
    assert b"Main supplier" not in purchase_list.data
    assert client.get(
        f"/admin/purchases/{main_order_id}"
    ).status_code == 403
    assert client.get(
        f"/admin/purchases/{branch_order_id}"
    ).status_code == 200


def test_transfer_actions_require_access_to_the_correct_location_side(
    staff_location_setup,
):
    staff_user_id, _role_id, product_pk, branch_id, _child_id, _sibling_id = (
        staff_location_setup
    )
    db.set_staff_user_stock_locations(staff_user_id, [branch_id])
    db.record_stock_movement(product_pk, 3, "receipt", location_id=branch_id)
    transfer_id = db.create_stock_transfer(
        branch_id,
        1,
        [{"product_pk": product_pk, "quantity": 2}],
    )
    db.act_on_stock_transfer(transfer_id, "loading", actor="owner")
    db.act_on_stock_transfer(transfer_id, "send", actor="owner")

    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "stock.user"
        session["staff_user_id"] = staff_user_id
    detail_url = f"/admin/inventory/transfers/{transfer_id}"
    assert client.get(detail_url).status_code == 200
    unauthorized_loss = client.post(
        "/admin/inventory/losses",
        data={
            "location_id": "1",
            "product_pk": str(product_pk),
            "quantity": "1",
            "kind": "loss",
            "reason": "Attempt to write off another location",
        },
    )
    assert unauthorized_loss.status_code == 403
    forbidden = client.post(
        f"{detail_url}/action",
        data={"action": "arrive"},
    )
    assert forbidden.status_code == 403
    assert db.get_stock_transfer(transfer_id)[0]["status"] == "transit"


def test_supplier_settlement_returns_are_scoped_to_purchase_location(
    staff_location_setup,
):
    _stock_user_id, _stock_role_id, product_pk, branch_id, _child_id, _sibling_id = (
        staff_location_setup
    )
    settlement_role_id = db.create_staff_role(
        "settlement_operator",
        "Settlement operator",
        ["admin.access", "settlements.manage"],
    )
    settlement_user_id = db.create_staff_user(
        "settlement.user",
        "Settlement User",
        generate_password_hash("settlement-password-123"),
        settlement_role_id,
        actor="owner",
    )
    db.set_staff_user_stock_locations(settlement_user_id, [branch_id])

    def create_settlement(location_id, supplier):
        purchase_order_id = db.create_purchase_order(
            supplier,
            [{"product_pk": product_pk, "quantity": 5, "unit_cost": 10}],
            location_id=location_id,
        )
        _purchase_order, items = db.get_purchase_order(purchase_order_id)
        db.receive_purchase_order(
            purchase_order_id,
            {items[0]["id"]: "5"},
            actor="receiver",
        )
        _purchase_order, items = db.get_purchase_order(purchase_order_id)
        db.review_purchase_order(
            purchase_order_id,
            {items[0]["id"]: "60"},
            actor="finance",
        )
        settlement_id = db.create_supplier_settlement(purchase_order_id)
        return purchase_order_id, settlement_id

    main_order_id, main_settlement_id = create_settlement(1, "Main supplier")
    _branch_order_id, branch_settlement_id = create_settlement(
        branch_id, "Branch supplier"
    )
    main_code = db.get_supplier_settlement(main_settlement_id)["settlement_code"]
    branch_code = db.get_supplier_settlement(branch_settlement_id)["settlement_code"]

    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "settlement.user"
        session["staff_user_id"] = settlement_user_id

    settlement_list = client.get("/admin/settlements")
    assert settlement_list.status_code == 200
    assert branch_code.encode() in settlement_list.data
    assert main_code.encode() not in settlement_list.data
    assert client.get(
        f"/admin/settlements/{main_settlement_id}"
    ).status_code == 403
    assert client.post(
        f"/admin/purchases/{main_order_id}/settlement"
    ).status_code == 403
    assert client.post(
        f"/admin/settlements/{main_settlement_id}/returns",
        data={
            "product_pk": str(product_pk),
            "quantity": "1",
            "reason": "Return from inaccessible location",
        },
    ).status_code == 403
    assert next(
        product
        for product in db.get_inventory_products(1)
        if product["id"] == product_pk
    )["quantity"] == 5

    assert client.post(
        f"/admin/settlements/{branch_settlement_id}/returns",
        data={
            "product_pk": str(product_pk),
            "quantity": "1",
            "reason": "Branch supplier return",
        },
    ).status_code == 302
    assert next(
        product
        for product in db.get_inventory_products(branch_id)
        if product["id"] == product_pk
    )["quantity"] == 4


def test_product_returns_and_finance_checks_are_location_scoped(
    staff_location_setup,
):
    _stock_user_id, _stock_role_id, product_pk, branch_id, _child_id, _sibling_id = (
        staff_location_setup
    )
    returns_role_id = db.create_staff_role(
        "returns_operator",
        "Returns operator",
        ["admin.access", "returns.manage"],
    )
    returns_user_id = db.create_staff_user(
        "returns.user",
        "Returns User",
        generate_password_hash("returns-password-123"),
        returns_role_id,
        actor="owner",
    )
    db.set_staff_user_stock_locations(returns_user_id, [branch_id])
    main_return_id = db.record_product_return(
        product_pk,
        1,
        "damaged",
        "Main-only return",
        actor="owner",
    )

    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "returns.user"
        session["staff_user_id"] = returns_user_id

    returns_page = client.get("/admin/returns")
    assert returns_page.status_code == 200
    assert b"Branch stockroom" in returns_page.data
    assert b"Main-only return" not in returns_page.data
    assert client.post(
        "/admin/returns",
        data={
            "product_pk": str(product_pk),
            "quantity": "1",
            "kind": "good",
            "reason": "Unauthorized Main return",
            "location_id": "1",
        },
    ).status_code == 403
    assert client.post(
        f"/admin/returns/{main_return_id}/check"
    ).status_code == 403

    branch_return = client.post(
        "/admin/returns",
        data={
            "product_pk": str(product_pk),
            "quantity": "1",
            "kind": "good",
            "reason": "Branch stock return",
            "location_id": str(branch_id),
        },
    )
    assert branch_return.status_code == 302
    branch_return_id = db.get_product_returns(
        location_ids={branch_id}
    )[0]["id"]
    assert client.post(
        f"/admin/returns/{branch_return_id}/check"
    ).status_code == 302
    assert next(
        product
        for product in db.get_inventory_products(branch_id)
        if product["id"] == product_pk
    )["quantity"] == 1


def test_non_owner_cannot_change_another_users_location_scope(
    staff_location_setup,
):
    staff_user_id, role_id, _product_pk, branch_id, _child_id, _sibling_id = (
        staff_location_setup
    )
    manager_role_id = db.create_staff_role(
        "user_manager",
        "User manager",
        ["admin.access", "user_management.manage"],
    )
    manager_id = db.create_staff_user(
        "manager.user",
        "Manager User",
        generate_password_hash("manager-password-123"),
        manager_role_id,
        actor="owner",
    )
    client = app.test_client()
    client.post(
        "/login",
        data={
            "username": "manager.user",
            "password": "manager-password-123",
        },
    )
    response = client.post(
        f"/admin/users/{staff_user_id}/edit",
        data={
            "display_name": "Stock User",
            "team": "",
            "department_id": "",
            "role_id": str(role_id),
            "active": "1",
            "password": "",
            "stock_location_ids": [str(branch_id)],
        },
    )
    assert response.status_code == 302
    assert db.get_staff_user_stock_location_ids(staff_user_id) == [1]
    assert db.get_staff_user_stock_location_ids(manager_id) == [1]

    finance_role_id = next(
        role["id"] for role in db.get_staff_roles() if role["name"] == "finance"
    )
    create_finance = client.post(
        "/admin/users/add",
        data={
            "username": "finance.elevated",
            "display_name": "Finance Elevated",
            "password": "finance-password-123",
            "role_id": str(finance_role_id),
        },
    )
    assert create_finance.status_code == 302
    assert db.get_staff_user_by_username("finance.elevated") is None

    elevate_existing = client.post(
        f"/admin/users/{staff_user_id}/edit",
        data={
            "display_name": "Stock User",
            "team": "",
            "department_id": "",
            "role_id": str(finance_role_id),
            "active": "1",
            "password": "",
        },
    )
    assert elevate_existing.status_code == 302
    assert db.get_staff_user(staff_user_id)["role_name"] == "stock_operator"
