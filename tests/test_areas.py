import hashlib

import app as app_module
import db
import pytest


@pytest.fixture
def area_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "areas.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = app_module.app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    return client


def test_area_directory_and_mobile_catalog_include_managed_and_outlet_areas(
    area_client,
):
    db.create_outlet("Outlet", "Outlet-only Area")
    db.add_area("Managed Area")
    db.add_rep("AREA-REP", "Area API Rep")
    conn = db.get_db_connection()
    try:
        rep_id = conn.execute(
            "SELECT id FROM sales_reps WHERE code = 'AREA-REP'"
        ).fetchone()["id"]
    finally:
        conn.close()
    token = "area-api-token"
    db.set_mobile_token_hash(
        rep_id, hashlib.sha256(token.encode("utf-8")).hexdigest()
    )

    response = area_client.get(
        "/api/mobile/catalog",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert response.json["areas"] == ["Managed Area", "Outlet-only Area"]


def test_admin_can_add_and_remove_managed_areas(area_client):
    assert area_client.get("/admin/areas").status_code == 200
    added = area_client.post("/admin/areas", data={"name": "Market Area"})
    assert added.status_code == 302
    assert db.add_area("market area") is False

    area_id = next(
        area["id"] for area in db.get_area_directory()
        if area["name"] == "Market Area"
    )
    response = area_client.post(f"/admin/areas/{area_id}/delete")
    assert response.status_code == 302
    assert db.get_area_directory() == []
