from werkzeug.security import generate_password_hash

import db
from app import app


def test_mobile_attendance_is_once_daily_and_admin_visible(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "attendance-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_rep(
        "T-ATTEND",
        "Attendance Rep",
        username="attendance.rep",
        password_hash=generate_password_hash("test-password-123"),
    )
    client = app.test_client()
    assert client.get("/api/mobile/attendance").status_code == 401
    login = client.post(
        "/api/mobile/login",
        json={"username": "attendance.rep", "password": "test-password-123"},
    )
    headers = {"Authorization": f"Bearer {login.get_json()['access_token']}"}

    before = client.get("/api/mobile/attendance", headers=headers).get_json()
    assert before["attendance"] is None
    first = client.post("/api/mobile/attendance", headers=headers, json={})
    retry = client.post("/api/mobile/attendance", headers=headers, json={})
    assert first.status_code == retry.status_code == 200
    assert first.get_json()["attendance"]["already_checked_in"] is False
    assert retry.get_json()["attendance"]["already_checked_in"] is True
    assert first.get_json()["attendance"]["checked_in_at"] == retry.get_json()["attendance"]["checked_in_at"]

    with client.session_transaction() as session:
        session["admin"] = True
    report = client.get(f"/admin/attendance?date={before['work_date']}")
    assert report.status_code == 200
    assert b"active reps checked in" in report.data
    assert report.data.count(b"<strong>1</strong>") == 2
    assert b"Attendance Rep" in report.data

    connection = db.get_db_connection()
    try:
        assert connection.execute(
            "SELECT COUNT(*) FROM rep_attendance"
        ).fetchone()[0] == 1
    finally:
        connection.close()
