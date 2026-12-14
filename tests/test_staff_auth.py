import pytest
from werkzeug.security import generate_password_hash

import db
from app import app


@pytest.fixture
def staff_auth_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "staff-auth-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()

    roles = {role["name"]: role for role in db.get_staff_roles()}
    staff_user_id = db.create_staff_user(
        "sales.user",
        "Sales User",
        generate_password_hash("staff-password-123"),
        roles["sales"]["id"],
        actor="owner",
    )
    return app.test_client(), staff_user_id


def test_catalog_and_price_api_require_staff_login(staff_auth_client):
    _client, _staff_user_id = staff_auth_client
    anonymous = app.test_client()

    home = anonymous.get("/")
    assert home.status_code == 302
    assert home.headers["Location"].startswith("/login?")
    assert anonymous.get("/api/prices").status_code == 401
    assert anonymous.get("/api/price-history").status_code == 401
    assert anonymous.get("/static/product-images/GTM-9999.jpg").status_code == 401


def test_staff_role_controls_catalog_and_admin_access(staff_auth_client):
    client, _staff_user_id = staff_auth_client

    response = client.post(
        "/login",
        data={"username": "sales.user", "password": "staff-password-123"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Sales User" in response.data
    assert client.get("/").status_code == 200
    prices = client.get("/api/prices")
    assert prices.status_code == 200
    assert prices.headers["Cache-Control"] == "private, no-store"
    assert client.get("/admin").status_code == 200
    assert client.get("/admin/products").status_code == 403
    assert b'href="/admin/products"' not in response.data


def test_login_rejects_external_next_url(staff_auth_client):
    client, _staff_user_id = staff_auth_client
    response = client.post(
        "/login",
        data={
            "username": "sales.user",
            "password": "staff-password-123",
            "next": "//example.invalid/",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"] == "/admin"


def test_disabled_staff_session_is_revoked(staff_auth_client):
    client, staff_user_id = staff_auth_client
    client.post(
        "/login",
        data={"username": "sales.user", "password": "staff-password-123"},
    )

    user = db.get_staff_user(staff_user_id)
    db.update_staff_user(
        staff_user_id,
        user["display_name"],
        user["role_id"],
        False,
    )

    response = client.get("/")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/login?")


def test_logout_clears_session_and_private_browser_cache(staff_auth_client):
    client, _staff_user_id = staff_auth_client
    client.post(
        "/login",
        data={"username": "sales.user", "password": "staff-password-123"},
    )

    response = client.get("/logout")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Clear-Site-Data"] == '"cache"'
    with client.session_transaction() as session:
        assert "admin" not in session


def test_staff_account_and_role_management(staff_auth_client):
    client, _staff_user_id = staff_auth_client
    manager_role_id = db.create_staff_role(
        "account_manager",
        "Account Manager",
        ["user_management.manage", "role_management.manage"],
    )
    manager_id = db.create_staff_user(
        "account.manager",
        "Account Manager",
        generate_password_hash("manager-password-123"),
        manager_role_id,
        actor="owner",
    )

    response = client.post(
        "/login",
        data={"username": "account.manager", "password": "manager-password-123"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Staff accounts" in response.data
    assert client.get("/admin/users").status_code == 200
    assert client.get("/admin/roles").status_code == 200

    protected_self_update = client.post(
        f"/admin/users/{manager_id}/edit",
        data={
            "display_name": "Account Manager",
            "role_id": manager_role_id,
            "active": "0",
        },
    )
    assert protected_self_update.status_code == 302
    assert db.get_staff_user(manager_id)["active"] == 1

    owner_role_id = next(
        role["id"] for role in db.get_staff_roles() if role["name"] == "owner"
    )
    client.post(
        "/admin/users/add",
        data={
            "username": "escalated.owner",
            "display_name": "Escalated Owner",
            "password": "owner-password-123",
            "role_id": owner_role_id,
        },
    )
    assert db.get_staff_user_by_username("escalated.owner") is None


def test_empty_builtin_role_permissions_remain_empty_after_init(staff_auth_client):
    _client, _staff_user_id = staff_auth_client
    roles = {role["name"]: role for role in db.get_staff_roles()}
    sales_role = roles["sales"]
    db.update_staff_role(sales_role["id"], sales_role["label"], [])

    db.init_db()

    saved_role = next(
        role for role in db.get_staff_roles() if role["name"] == "sales"
    )
    assert saved_role["permissions"] == set()

    owner_role = next(
        role for role in db.get_staff_roles() if role["name"] == "owner"
    )
    db.update_staff_role(owner_role["id"], owner_role["label"], [])
    updated_owner_role = next(
        role for role in db.get_staff_roles() if role["name"] == "owner"
    )
    assert updated_owner_role["permissions"] == set(db.STAFF_PERMISSION_KEYS)
