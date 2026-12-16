import db
import pytest
from app import app


@pytest.fixture
def business_profile_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "business-profile.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9701",
        "product_name": "Business Profile Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "base_price": 25,
        "actual_base": 20,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Profile Supplier",
    })
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "profile.owner"
    return client, product_pk


def _save_profile(client):
    return client.post(
        "/admin/business-profile",
        data={
            "name": "Northwind Traders",
            "address": "12 Market Road\nYangon",
            "phones": "09-123456789",
            "pay_unpaid": "Please settle the balance by the due date.",
            "thanks": "Thank you for choosing Northwind.",
        },
    )


def test_business_profile_saves_and_appears_on_printouts(business_profile_client):
    client, product_pk = business_profile_client
    settings_page = client.get("/admin/business-profile")
    assert settings_page.status_code == 200
    assert b"Business Profile" in settings_page.data

    saved = _save_profile(client)
    assert saved.status_code == 302
    assert db.get_business_profile() == {
        "name": "Northwind Traders",
        "address": "12 Market Road\nYangon",
        "phones": "09-123456789",
        "pay_unpaid": "Please settle the balance by the due date.",
        "thanks": "Thank you for choosing Northwind.",
    }

    order_id, _retail, _wholesale = db.create_order(
        "T-1 (Profile Rep)",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Profile Outlet",
    )
    invoice = client.get(f"/admin/orders/{order_id}/invoice")
    assert invoice.status_code == 200
    assert b"Northwind Traders" in invoice.data
    assert b"12 Market Road" in invoice.data
    assert b"09-123456789" in invoice.data
    assert b"Please settle the balance by the due date." in invoice.data
    assert b"Thank you for choosing Northwind." in invoice.data
    assert b"GTM Catalog</h1>" not in invoice.data

    purchase_order_id = db.create_purchase_order(
        "Profile Supplier",
        [{"product_pk": product_pk, "quantity": 5, "unit_cost": 15}],
    )
    _purchase, items = db.get_purchase_order(purchase_order_id)
    db.receive_purchase_order(
        purchase_order_id,
        {items[0]["id"]: "5"},
        actor="receiver",
    )
    _purchase, items = db.get_purchase_order(purchase_order_id)
    db.review_purchase_order(
        purchase_order_id,
        {items[0]["id"]: "25"},
        actor="finance",
    )
    settlement_id = db.create_supplier_settlement(
        purchase_order_id,
        actor="finance",
    )
    settlement_print = client.get(
        f"/admin/settlements/{settlement_id}/print"
    )
    assert settlement_print.status_code == 200
    assert b"Northwind Traders" in settlement_print.data
    assert b"09-123456789" in settlement_print.data
    assert b"Please settle the balance by the due date." in settlement_print.data


def test_business_profile_validation_preserves_saved_values(business_profile_client):
    client, _product_pk = business_profile_client
    _save_profile(client)

    response = client.post(
        "/admin/business-profile",
        data={
            "name": "",
            "address": "x" * 241,
            "phones": "",
            "pay_unpaid": "",
            "thanks": "",
        },
    )
    assert response.status_code == 200
    assert b"Business name is required." in response.data
    assert db.get_business_profile()["name"] == "Northwind Traders"
    assert db.get_business_profile()["address"] == "12 Market Road\nYangon"


def test_business_profile_can_clear_optional_print_messages(business_profile_client):
    client, _product_pk = business_profile_client
    _save_profile(client)
    cleared = client.post(
        "/admin/business-profile",
        data={
            "name": "Northwind Traders",
            "address": "",
            "phones": "",
            "pay_unpaid": "",
            "thanks": "",
        },
    )
    assert cleared.status_code == 302
    profile = db.get_business_profile()
    assert profile["pay_unpaid"] == ""
    assert profile["thanks"] == ""


def test_business_profile_requires_permission(business_profile_client):
    client, _product_pk = business_profile_client
    roles = {role["name"]: role for role in db.get_staff_roles()}
    staff_user_id = db.create_staff_user(
        "profile.sales",
        "Profile Sales",
        "unused-test-password-hash",
        roles["sales"]["id"],
        actor="test",
    )
    with client.session_transaction() as session:
        session["staff_user_id"] = staff_user_id

    assert client.get("/admin/business-profile").status_code == 403
