from datetime import date, datetime

from werkzeug.security import generate_password_hash

import db
import app as app_module

app = app_module.app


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


def test_holiday_blocks_checkin_and_owner_can_manage_attendance_notes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "attendance-admin.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_rep(
        "T-HOLIDAY",
        "Holiday Rep",
        username="holiday.rep",
        password_hash=generate_password_hash("test-password-123"),
    )
    rep_id = db.get_active_reps()[0]["id"]
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "attendance.owner"

    today = date.today().isoformat()
    created = client.post(
        "/admin/attendance/holidays",
        data={"work_date": today, "name": "Company holiday", "date": today},
        follow_redirects=True,
    )
    assert b"Attendance holiday added." in created.data
    with client.session_transaction() as session:
        session.clear()
    login = client.post(
        "/api/mobile/login",
        json={"username": "holiday.rep", "password": "test-password-123"},
    )
    headers = {"Authorization": f"Bearer {login.get_json()['access_token']}"}
    mobile = client.get("/api/mobile/attendance", headers=headers).get_json()
    assert mobile["holiday"]["name"] == "Company holiday"
    blocked = client.post("/api/mobile/attendance", headers=headers, json={})
    assert blocked.status_code == 400
    assert "unavailable on Company holiday" in blocked.get_json()["error"]

    with client.session_transaction() as session:
        session.clear()
        session["admin"] = True
        session["admin_username"] = "attendance.owner"
    note = client.post(
        "/admin/attendance/notes",
        data={"rep_id": rep_id, "date": today, "note": "Missed a scheduled check-in"},
        follow_redirects=True,
    )
    assert b"Attendance note recorded." in note.data
    assert b"Missed a scheduled check-in" in note.data

    connection = db.get_db_connection()
    try:
        holiday_id = connection.execute(
            "SELECT id FROM rep_attendance_holidays WHERE work_date=?", (today,)
        ).fetchone()["id"]
        note_id = connection.execute(
            "SELECT id FROM rep_attendance_notes WHERE rep_id=?", (rep_id,)
        ).fetchone()["id"]
    finally:
        connection.close()
    edited = client.post(
        f"/admin/attendance/notes/{note_id}/edit",
        data={"date": today, "note": "Corrected attendance note"},
        follow_redirects=True,
    )
    assert b"Corrected attendance note" in edited.data
    deleted = client.post(
        f"/admin/attendance/notes/{note_id}/delete",
        data={"date": today},
        follow_redirects=True,
    )
    assert b"No attendance notes for this date." in deleted.data
    removed_holiday = client.post(
        f"/admin/attendance/holidays/{holiday_id}/delete",
        data={"date": today},
        follow_redirects=True,
    )
    assert b"Attendance holiday removed." in removed_holiday.data


def test_office_hours_validate_and_existing_late_status_stays_fixed(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "attendance-hours.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_rep("T-LATE", "Late Rep")
    rep_id = db.get_active_reps()[0]["id"]
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "attendance.owner"

    can_manage_owner_accounts = app_module._can_manage_owner_accounts
    monkeypatch.setattr(app_module, "_can_manage_owner_accounts", lambda _: False)
    forbidden = client.post(
        "/admin/attendance/settings",
        data={"start": "09:00", "end": "17:00"},
    )
    assert forbidden.status_code == 403
    monkeypatch.setattr(
        app_module, "_can_manage_owner_accounts", can_manage_owner_accounts
    )

    invalid = client.post(
        "/admin/attendance/settings",
        data={"start": "17:00", "end": "08:00"},
        follow_redirects=True,
    )
    assert b"Office end time must be later" in invalid.data
    saved = client.post(
        "/admin/attendance/settings",
        data={"start": "09:00", "end": "17:00"},
        follow_redirects=True,
    )
    assert b"Attendance office hours saved." in saved.data

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 15, 9, 37)

    monkeypatch.setattr(db, "datetime", FixedDateTime)
    work_date = FixedDateTime.now().date().isoformat()
    recorded = db.record_rep_attendance(rep_id, work_date)
    assert recorded["is_late"] == 1
    assert recorded["minutes_late"] == 37

    db.save_attendance_settings("08:00", "16:00", actor="attendance.owner")
    retry = db.record_rep_attendance(rep_id, work_date)
    assert retry["already_checked_in"] is True
    assert retry["is_late"] == 1
    assert retry["minutes_late"] == 37
