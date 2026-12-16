from datetime import date, timedelta

import pytest
from werkzeug.security import generate_password_hash

import db
import app as app_module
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
    updates = anonymous.get("/updates")
    assert updates.status_code == 302
    assert updates.headers["Location"].startswith("/login?")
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
    updates = client.get("/updates")
    assert updates.status_code == 200
    assert b"Catalog updates" in updates.data
    assert b'id="activitySummary"' in updates.data
    assert b'id="activityList"' in updates.data
    assert b'href="/updates"' in client.get("/").data
    prices = client.get("/api/prices")
    assert prices.status_code == 200
    assert prices.headers["Cache-Control"] == "private, no-store"
    assert client.get("/admin").status_code == 200
    notifications = client.get("/admin/notifications")
    assert notifications.status_code == 200
    assert b"Notifications" in notifications.data
    assert b"Database backup" not in notifications.data
    assert client.get("/admin/products").status_code == 403
    assert client.get("/admin/money").status_code == 403
    assert client.get("/admin/receivables").status_code == 403
    assert client.get("/admin/expiry").status_code == 403
    assert client.get("/admin/departments").status_code == 403
    assert client.post("/admin/receivables/1/due-date", data={"due_date": ""}).status_code == 403
    assert b'href="/admin/products"' not in response.data


def test_staff_login_attempts_lock_by_username_and_ip(staff_auth_client):
    remote_addr = "192.0.2.21"
    for _ in range(5):
        response = app.test_client().post(
            "/login",
            data={"username": "sales.user", "password": "wrong-password"},
            environ_overrides={"REMOTE_ADDR": remote_addr},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"Invalid username or password." in response.data

    locked_response = app.test_client().post(
        "/login",
        data={"username": "sales.user", "password": "staff-password-123"},
        environ_overrides={"REMOTE_ADDR": remote_addr},
        follow_redirects=True,
    )
    assert b"Invalid username or password." in locked_response.data

    other_ip_client = app.test_client()
    successful_login = other_ip_client.post(
        "/login",
        data={"username": "sales.user", "password": "staff-password-123"},
        environ_overrides={"REMOTE_ADDR": "192.0.2.22"},
    )
    assert successful_login.status_code == 302
    assert db.is_staff_login_locked("sales.user", remote_addr)
    assert not db.is_staff_login_locked("sales.user", "192.0.2.22")


def test_locked_configured_owner_cannot_bypass_staff_throttle(
    staff_auth_client, monkeypatch
):
    monkeypatch.setattr(app_module, "ADMIN_USERNAME", "legacy.owner")
    monkeypatch.setattr(
        app_module,
        "ADMIN_PASSWORD_HASH",
        generate_password_hash("legacy-owner-password"),
    )
    remote_addr = "192.0.2.23"
    for _ in range(5):
        response = app.test_client().post(
            "/login",
            data={"username": "legacy.owner", "password": "wrong-password"},
            environ_overrides={"REMOTE_ADDR": remote_addr},
            follow_redirects=True,
        )
        assert b"Invalid username or password." in response.data

    locked_response = app.test_client().post(
        "/login",
        data={"username": "legacy.owner", "password": "legacy-owner-password"},
        environ_overrides={"REMOTE_ADDR": remote_addr},
        follow_redirects=True,
    )
    assert b"Invalid username or password." in locked_response.data

    other_ip_login = app.test_client().post(
        "/login",
        data={"username": "legacy.owner", "password": "legacy-owner-password"},
        environ_overrides={"REMOTE_ADDR": "192.0.2.24"},
    )
    assert other_ip_login.status_code == 302


def test_sales_team_admin_ui_has_search_setup_and_confirm(staff_auth_client):
    client, _staff_user_id = staff_auth_client
    with client.session_transaction() as session:
        session["admin"] = True

    empty_page = client.get("/admin/reps")
    assert empty_page.status_code == 200
    assert b"No sales reps yet" in empty_page.data

    db.add_rep("T-UI", "UI Test Rep")
    page = client.get("/admin/reps")
    assert page.status_code == 200
    assert b'id="repSearch"' in page.data
    assert b"1 rep" in page.data
    assert b"Not configured" in page.data
    assert b"Set up" in page.data
    assert b"Delete UI Test Rep? This can't be undone." in page.data
    assert b'id="adminConfirmModal"' in page.data


def test_admin_flash_messages_render_as_compact_notifications(staff_auth_client):
    client, _staff_user_id = staff_auth_client
    with client.session_transaction() as session:
        session["admin"] = True
        session["_flashes"] = [
            ("success", "Changes saved."),
            ("danger", "Changes could not be saved."),
        ]

    page = client.get("/admin")
    assert page.status_code == 200
    assert b'class="admin-flash-stack"' in page.data
    assert b"Changes saved." in page.data
    assert b'data-auto-dismiss="true"' in page.data
    assert b"Changes could not be saved." in page.data
    assert b'role="alert"' in page.data
    assert b'data-auto-dismiss="false"' in page.data


def test_logged_out_flash_uses_the_same_compact_notification(staff_auth_client):
    client, _staff_user_id = staff_auth_client
    with client.session_transaction() as session:
        session["_flashes"] = [("success", "Logged out.")]

    page = client.get("/login")
    assert page.status_code == 200
    assert b'class="public-flash-stack"' in page.data
    assert b'class="alert alert-success alert-dismissible fade show app-notice"' in page.data
    assert b"Logged out." in page.data


def test_finance_permission_can_manage_receivables_without_order_access(
    staff_auth_client,
):
    _client, _staff_user_id = staff_auth_client
    product_pk = db.add_product({
        "product_id": "GTM - 9801",
        "product_name": "Finance Permission Product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "In Stock",
    })
    order_id, _retail, _wholesale = db.create_order(
        "Finance Permission Rep",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Finance Permission Outlet",
    )
    db.update_order_status(order_id, "Fulfilled")
    role_id = db.create_staff_role(
        "finance_only",
        "Finance only",
        ["finance.manage"],
    )
    db.create_staff_user(
        "finance.only",
        "Finance Only",
        generate_password_hash("finance-password-123"),
        role_id,
        actor="owner",
    )

    client = app.test_client()
    client.post(
        "/login",
        data={"username": "finance.only", "password": "finance-password-123"},
    )
    page = client.get("/admin/receivables")
    assert page.status_code == 200
    assert b"Finance Permission Outlet" in page.data
    assert client.get(f"/admin/orders/{order_id}").status_code == 403

    response = client.post(
        f"/admin/receivables/{order_id}/payments",
        data={"amount": "25", "paid_on": date.today().isoformat()},
    )
    assert response.status_code == 302
    assert db.get_order(order_id)[0]["balance_due"] == 75
    assert client.post(
        f"/admin/receivables/{order_id}/due-date",
        data={"due_date": (date.today() + timedelta(days=14)).isoformat()},
    ).status_code == 302
    assert client.post(
        f"/admin/receivables/{order_id}/promises",
        data={
            "promised_on": (date.today() + timedelta(days=7)).isoformat(),
            "amount": "40",
            "note": "Will pay on Friday",
        },
    ).status_code == 302
    assert client.post(
        f"/admin/receivables/{order_id}/reminders",
        data={"reminded_on": date.today().isoformat(), "method": "email"},
    ).status_code == 302
    follow_up = db.get_receivables_report()["orders"][0]
    assert follow_up["due_date"] == (date.today() + timedelta(days=14)).isoformat()
    assert follow_up["latest_promise_amount"] == 40
    assert follow_up["last_reminder_method"] == "email"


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


def test_staff_team_and_department_are_labels_separate_from_permissions(
    staff_auth_client,
):
    client, staff_user_id = staff_auth_client
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "test-owner"
    department_id = db.create_department("Operations", actor="owner")
    role_permissions = db.get_staff_user_permissions(staff_user_id)
    client.post(
        f"/admin/users/{staff_user_id}/edit",
        data={
            "display_name": "Sales User",
            "role_id": next(
                role["id"] for role in db.get_staff_roles()
                if role["name"] == "sales"
            ),
            "active": "1",
            "team": "North",
            "department_id": str(department_id),
        },
    )

    user = db.get_staff_user(staff_user_id)
    assert user["team"] == "North"
    assert user["department_id"] == department_id
    assert db.get_staff_user_permissions(staff_user_id) == role_permissions
    page = client.get("/admin/users")
    assert page.status_code == 200
    assert b"North" in page.data
    assert b"Operations" in page.data

    client.post(f"/admin/departments/{department_id}/delete")
    assert db.get_staff_user(staff_user_id)["department_id"] is None
    assert db.get_staff_user_permissions(staff_user_id) == role_permissions


def test_inventory_staff_can_view_expiry_without_purchase_links(staff_auth_client):
    client, _staff_user_id = staff_auth_client
    role_id = db.create_staff_role(
        "expiry_viewer", "Expiry Viewer", ["inventory.manage"]
    )
    db.create_staff_user(
        "expiry.viewer",
        "Expiry Viewer",
        generate_password_hash("expiry-password-123"),
        role_id,
    )
    client.post(
        "/login",
        data={"username": "expiry.viewer", "password": "expiry-password-123"},
    )

    response = client.get("/admin/expiry")

    assert response.status_code == 200
    assert b"Expiry watch" in response.data
    assert b'href="/admin/purchases"' not in response.data
