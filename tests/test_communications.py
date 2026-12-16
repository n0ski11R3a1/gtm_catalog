import sqlite3

import pytest
from werkzeug.security import generate_password_hash

import cashbook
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


def test_staff_announcement_feed_tracks_reads_and_unread_badge(
    communications_client,
):
    publisher = communications_client
    publisher.post(
        "/admin/announcements",
        data={"title": "First notice", "body": "Read this update."},
    )
    role_id = db.create_staff_role(
        "notice_reader",
        "Notice reader",
        ["admin.access", "dashboard.view"],
    )
    staff_user_id = db.create_staff_user(
        "notice.reader",
        "Notice Reader",
        generate_password_hash("reader-password-123"),
        role_id,
        actor="owner",
    )
    reader = app.test_client()
    with reader.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "notice.reader"
        session["staff_user_id"] = staff_user_id

    assert db.get_team_announcement_unread_count(staff_user_id) == 1
    dashboard = reader.get("/admin")
    assert dashboard.status_code == 200
    assert b"text-bg-danger" in dashboard.data
    assert b">1</span>" in dashboard.data
    anonymous = app.test_client()
    assert anonymous.get("/admin/announcements/feed").status_code == 302
    first_page = reader.get("/admin/announcements/feed")
    assert first_page.status_code == 200
    assert b"First notice" in first_page.data
    assert db.get_team_announcement_unread_count(staff_user_id) == 0

    publisher.post(
        "/admin/announcements",
        data={"title": "Second notice", "body": "A later update."},
    )
    assert db.get_team_announcement_unread_count(staff_user_id) == 1
    second_page = reader.get("/admin/announcements/feed")
    assert second_page.status_code == 200
    assert b"Second notice" in second_page.data
    assert db.get_team_announcement_unread_count(staff_user_id) == 0
    second_notice_id = db.get_team_announcements()[0]["id"]
    deleted = publisher.post(
        f"/admin/announcements/{second_notice_id}/delete"
    )
    assert deleted.status_code == 302
    assert db.get_team_announcement_unread_count(staff_user_id) == 0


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


def test_managed_backup_restore_validates_and_saves_pre_restore_copy(
    communications_client, tmp_path
):
    client = communications_client
    assert client.get("/admin/backups").status_code == 200
    response = client.post("/admin/backups/create", follow_redirects=True)
    assert response.status_code == 200
    assert b"Backup created:" in response.data

    backup_dir = tmp_path / "backups"
    backup_files = list(backup_dir.glob("gtm-catalog-backup-*.sqlite3"))
    assert len(backup_files) == 1
    filename = backup_files[0].name
    with sqlite3.connect(db.DATABASE_FILE) as connection:
        connection.execute("CREATE TABLE restore_probe (value TEXT)")

    wrong_confirmation = client.post(
        "/admin/backups/restore",
        data={"filename": filename, "confirmation": "RESTORE wrong-name"},
        follow_redirects=True,
    )
    with sqlite3.connect(db.DATABASE_FILE) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='restore_probe'"
        ).fetchone()

    restored = client.post(
        "/admin/backups/restore",
        data={"filename": filename, "confirmation": f"RESTORE {filename}"},
        follow_redirects=True,
    )
    assert restored.status_code == 200
    assert b"Restore completed." in restored.data
    with sqlite3.connect(db.DATABASE_FILE) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='restore_probe'"
        ).fetchone() is None

    with sqlite3.connect(db.DATABASE_FILE) as connection:
        connection.execute("CREATE TABLE upload_restore_probe (value TEXT)")
    with backup_files[0].open("rb") as backup_file:
        uploaded_restore = client.post(
            "/admin/backups/restore-upload",
            data={
                "backup_file": (backup_file, "downloaded-backup.sqlite3"),
                "confirmation": "RESTORE",
            },
            follow_redirects=True,
        )
    assert uploaded_restore.status_code == 200
    assert b"Restore completed." in uploaded_restore.data
    with sqlite3.connect(db.DATABASE_FILE) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_restore_probe'"
        ).fetchone() is None

    safety_files = list(backup_dir.glob("gtm-catalog-safety-*.sqlite3"))
    assert len(safety_files) == 2
    assert client.get("/admin/backups/../restore_probe").status_code == 404


def test_managed_backup_actions_are_owner_only_even_with_permission(
    communications_client,
):
    role_id = db.create_staff_role(
        "backup_operator", "Backup Operator", ["admin.access", "backup.manage"]
    )
    staff_user_id = db.create_staff_user(
        "backup.operator",
        "Backup Operator",
        generate_password_hash("backup-password-123"),
        role_id,
        actor="communications.admin",
    )
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "backup.operator"
        session["staff_user_id"] = staff_user_id

    assert client.get("/admin/backups").status_code == 403
    assert client.post("/admin/backups/create").status_code == 403
    assert client.get("/admin/backup").status_code == 403
    assert client.get("/admin/audit").status_code == 403


def test_owner_audit_review_aggregates_records_and_marks_them_handled(
    communications_client,
):
    cashbook._ensure_schema()
    conn = db.get_db_connection()
    try:
        catalog_id = conn.execute(
            """
            INSERT INTO activity_log
                (event_type, product_id, product_name, details)
            VALUES ('price_changed', 'AUDIT-1', 'Audit product', 'Retail price updated')
            """
        ).lastrowid
        finance_id = conn.execute(
            """
            INSERT INTO finance_audit_log (actor, event_type, details)
            VALUES ('finance.user', 'money_entry_added', 'Recorded cash movement')
            """
        ).lastrowid
        conn.commit()
    finally:
        conn.close()

    pending = communications_client.get("/admin/audit")
    assert pending.status_code == 200
    assert b"Retail price updated" in pending.data
    assert b"Recorded cash movement" in pending.data

    handled = communications_client.post(
        f"/admin/audit/catalog/{catalog_id}/handled",
        data={"handled": "pending", "source_filter": "", "from": "", "to": ""},
        follow_redirects=True,
    )
    assert handled.status_code == 200
    assert b"Retail price updated" not in handled.data

    history = communications_client.get("/admin/audit?handled=handled")
    assert history.status_code == 200
    assert b"Retail price updated" in history.data
    assert b"communications.admin" in history.data
    assert b"Recorded cash movement" not in history.data
    assert finance_id


def test_insights_tax_and_market_price_workflows(communications_client):
    client = communications_client
    assert client.get("/admin/insights?month=2026-01").status_code == 200
    tax_page = client.get("/admin/tax?month=2026-01")
    assert tax_page.status_code == 200
    assert b"Tax estimate" in tax_page.data

    saved_rate = client.post(
        "/admin/tax/rate",
        data={"month": "2026-01", "rate": "7.5"},
        follow_redirects=True,
    )
    assert saved_rate.status_code == 200
    assert b"7.5%" in saved_rate.data

    product_pk = db.add_product(
        {
            "product_id": "MARKET-001",
            "product_name": "Market note test product",
            "retail": 100,
            "wholesale": 90,
        }
    )
    saved_note = client.post(
        "/admin/market-prices",
        data={
            "product_pk": str(product_pk),
            "market": "Downtown",
            "kind": "sell",
            "price": "120",
            "observed_on": "2026-01-15",
            "source": "Store visit",
            "note": "Shelf price",
        },
        follow_redirects=True,
    )
    assert saved_note.status_code == 200
    notes = db.get_market_price_notes()
    assert len(notes) == 1
    assert notes[0]["price"] == 120
    assert notes[0]["market"] == "Downtown"

    deleted = client.post(
        f"/admin/market-prices/{notes[0]['id']}/delete",
        follow_redirects=True,
    )
    assert deleted.status_code == 200
    assert db.get_market_price_notes() == []
