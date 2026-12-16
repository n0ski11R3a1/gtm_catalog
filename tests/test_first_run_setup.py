import db
import pytest
from app import app


@pytest.fixture
def setup_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "setup-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    return app.test_client()


def test_first_run_setup_requires_explicit_enable_flag(setup_client, monkeypatch):
    monkeypatch.delenv("GTM_ENABLE_FIRST_RUN_SETUP", raising=False)

    response = setup_client.get("/setup")

    assert response.status_code == 302
    assert response.location.endswith("/login")
    assert db.get_staff_users() == []


def test_first_run_setup_creates_only_one_owner(setup_client, monkeypatch):
    monkeypatch.setenv("GTM_ENABLE_FIRST_RUN_SETUP", "1")

    page = setup_client.get("/setup")
    assert page.status_code == 200
    assert b"Create the owner account" in page.data

    invalid = setup_client.post(
        "/setup",
        data={
            "username": "first.owner",
            "display_name": "First Owner",
            "password": "short",
        },
    )
    assert invalid.status_code == 200
    assert db.get_staff_users() == []

    created = setup_client.post(
        "/setup",
        data={
            "username": "first.owner",
            "display_name": "First Owner",
            "password": "safe-test-password",
        },
    )
    assert created.status_code == 302
    assert created.location.endswith("/login")

    staff_users = db.get_staff_users()
    assert len(staff_users) == 1
    assert staff_users[0]["username"] == "first.owner"
    assert staff_users[0]["role_name"] == "owner"
    assert setup_client.get("/setup").location.endswith("/login")

    login = setup_client.post(
        "/login",
        data={"username": "first.owner", "password": "safe-test-password"},
    )
    assert login.status_code == 302
