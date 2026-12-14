import sqlite3

import pytest
from werkzeug.security import generate_password_hash

import db
from app import app


@pytest.fixture
def communications_client(tmp_path, monkeypatch):
    database_path = tmp_path / "communications-test.db"
    monkeypatch.setattr(db, "DATABASE_FILE", str(database_path))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_rep(
        "T-COMMS",
        "Communications Rep",
        username="communications.rep",
        password_hash=generate_password_hash("test-password-123"),
    )
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "communications.admin"
    return client


def test_announcements_are_admin_managed_and_mobile_auth_only(
    communications_client,
):
    client = communications_client
    anonymous = app.test_client()
    assert anonymous.get("/admin/announcements").status_code == 302
    assert anonymous.get("/api/mobile/announcements").status_code == 401

    published = client.post(
        "/admin/announcements",
        data={"title": "Route update", "body": "Meet at the warehouse at 8."},
        follow_redirects=True,
    )
    assert published.status_code == 200
    assert b"Announcement published to the sales team." in published.data
    announcement = db.get_team_announcements()[0]
    assert announcement["created_by"] == "communications.admin"

    pinned = client.post(
        f"/admin/announcements/{announcement['id']}/pin",
        data={"want": "1"},
        follow_redirects=True,
    )
    assert pinned.status_code == 200
    assert db.get_team_announcements()[0]["pinned"] == 1

    login = client.post(
        "/api/mobile/login",
        json={
            "username": "communications.rep",
            "password": "test-password-123",
        },
    )
    token = login.get_json()["access_token"]
    mobile = client.get(
        "/api/mobile/announcements",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert mobile.status_code == 200
    assert mobile.get_json()["announcements"][0]["title"] == "Route update"

    deleted = client.post(
        f"/admin/announcements/{announcement['id']}/delete",
        follow_redirects=True,
    )
    assert deleted.status_code == 200
    assert db.get_team_announcements() == []


def test_admin_backup_is_sqlite_consistent_and_requires_login(
    communications_client, tmp_path
):
    client = communications_client
    anonymous = app.test_client()
    assert anonymous.get("/admin/backup").status_code == 302

    response = client.get("/admin/backup")
    assert response.status_code == 200
    assert response.data.startswith(b"SQLite format 3")
    assert "attachment" in response.headers["Content-Disposition"]
    backup_path = tmp_path / "downloaded-backup.sqlite3"
    backup_path.write_bytes(response.data)
    response.close()

    with sqlite3.connect(backup_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM team_announcements"
        ).fetchone()[0] == 0
