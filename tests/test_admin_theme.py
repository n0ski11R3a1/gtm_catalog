import pytest

import db
from app import app


@pytest.fixture
def theme_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "theme-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    return app.test_client()


def test_owner_can_save_workspace_theme(theme_client):
    client = theme_client
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "theme.owner"

    page = client.get("/admin/theme")
    assert page.status_code == 200
    assert b"Evergreen" in page.data
    assert b'href="/admin/theme"' in page.data
    assert db.get_ui_theme()["id"] == "evergreen"

    saved = client.post("/admin/theme", data={"theme": "ocean"})
    assert saved.status_code == 302
    assert db.get_ui_theme()["id"] == "ocean"

    workspace_page = client.get("/admin")
    assert workspace_page.status_code == 200
    assert b'<meta name="theme-color" content="#2563eb">' in workspace_page.data
    assert b"--primary: #2563eb" in workspace_page.data
    assert b"--admin-accent: #2563eb" in workspace_page.data
    assert b"--admin-accent-light: #3b82f6" in workspace_page.data
    assert b"--bs-primary: #2563eb" in workspace_page.data
    assert b"css/ui-reboot.css?v=17" in workspace_page.data

    inventory_page = client.get("/admin/inventory")
    assert inventory_page.status_code == 200
    assert b"--admin-accent: #2563eb" in inventory_page.data
    assert b"css/ui-reboot.css?v=17" in inventory_page.data
    assert b'class="admin-account-menu"' in inventory_page.data
    assert b'href="/admin/theme"' in inventory_page.data
    assert b'href="/logout"' in inventory_page.data
    assert b'class="admin-mobile-bottom-bar"' in inventory_page.data
    assert b"Back to catalog" in inventory_page.data
    assert b"gtm_admin_nav_scroll_v1" in inventory_page.data
    assert b"nav.scrollTop" in inventory_page.data
    assert b"nav.scrollLeft" in inventory_page.data
    assert b"nav.addEventListener('click', persistPosition)" in inventory_page.data


def test_unknown_theme_is_rejected_without_changing_saved_theme(theme_client):
    client = theme_client
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "theme.owner"

    response = client.post("/admin/theme", data={"theme": "url(javascript:alert(1))"})

    assert response.status_code == 302
    assert db.get_ui_theme()["id"] == "evergreen"
    assert b"Choose one of the available color themes." in client.get(
        "/admin/theme"
    ).data


def test_non_owner_staff_cannot_change_workspace_theme(theme_client):
    client = theme_client
    roles = {role["name"]: role for role in db.get_staff_roles()}
    staff_user_id = db.create_staff_user(
        "theme.sales",
        "Theme Sales",
        "unused-test-password-hash",
        roles["sales"]["id"],
        actor="test",
    )
    with client.session_transaction() as session:
        session["admin"] = True
        session["staff_user_id"] = staff_user_id

    assert client.get("/admin/theme").status_code == 403
    assert db.get_ui_theme()["id"] == "evergreen"
