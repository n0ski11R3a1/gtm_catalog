import app as app_module
import db
import pytest


@pytest.fixture
def printer_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "printers.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = app_module.app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    return client


def test_printer_profiles_are_user_and_device_scoped(printer_client):
    page = printer_client.get("/admin/printers")
    assert page.status_code == 200
    assert b"browser still handles printer pairing" in page.data

    added = printer_client.post(
        "/admin/printers",
        data={
            "action": "add",
            "device_key": "device-A",
            "name": "Office A5",
            "connection": "network",
            "paper": "a5",
            "is_default": "on",
        },
    )
    assert added.status_code == 302
    owner_profiles = db.get_printer_profiles("legacy:owner")
    first = owner_profiles[0]
    assert first["device_key"] == "device-A"
    assert first["is_default"] == 1

    db.add_printer_profile(
        "legacy:owner", "device-A", "Thermal", "bluetooth", "custom", 76
    )
    profiles = db.get_printer_profiles("legacy:owner")
    second = next(profile for profile in profiles if profile["name"] == "Thermal")
    assert second["is_default"] == 0
    db.set_printer_default("legacy:owner", second["id"])
    profiles = db.get_printer_profiles("legacy:owner")
    assert next(p for p in profiles if p["id"] == second["id"])["is_default"] == 1

    db.delete_printer_profile("legacy:owner", second["id"])
    profiles = db.get_printer_profiles("legacy:owner")
    assert len(profiles) == 1
    assert profiles[0]["is_default"] == 1
    assert db.get_printer_profiles("staff:another-user") == []


def test_printer_custom_width_and_connection_are_validated():
    with pytest.raises(ValueError, match="20 and 300"):
        db.add_printer_profile(
            "staff:1", "device-A", "Bad width", "cable", "custom", 301
        )
    with pytest.raises(ValueError, match="connection"):
        db.add_printer_profile(
            "staff:1", "device-A", "Bad connection", "serial", "a5"
        )
