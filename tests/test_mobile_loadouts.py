import uuid

import db
import pytest
from app import app
from werkzeug.security import generate_password_hash


@pytest.fixture
def loadout_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "loadouts.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - LOADOUT-1",
        "product_name": "Load-out test product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "category": "Test",
        "status": "In Stock",
    })
    db.add_rep(
        "T-LOADOUT",
        "Load-out Rep",
        username="loadout.rep",
        password_hash=generate_password_hash("test-password-123"),
    )
    db.add_rep(
        "T-OTHER",
        "Other Rep",
        username="other.rep",
        password_hash=generate_password_hash("other-password-123"),
    )
    return app.test_client(), product_pk


def _login(client, username="loadout.rep", password="test-password-123"):
    response = client.post(
        "/api/mobile/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.get_json()['access_token']}"}


def test_mobile_loadout_is_idempotent_owned_and_does_not_move_stock(loadout_setup):
    client, product_pk = loadout_setup
    assert client.get("/api/mobile/loadouts").status_code == 401
    auth = _login(client)
    catalog = client.get("/api/mobile/catalog", headers=auth).get_json()
    product = next(item for item in catalog["products"] if item["id"] == product_pk)
    payload = {
        "client_loadout_id": str(uuid.uuid4()),
        "load_date": "2026-12-16",
        "area": "North market",
        "items": [{"product_pk": product_pk, "quantity": 3}],
    }

    created = client.post("/api/mobile/loadouts", json=payload, headers=auth)
    assert created.status_code == 201
    loadout_id = created.get_json()["loadout_id"]
    repeated = client.post("/api/mobile/loadouts", json=payload, headers=auth)
    assert repeated.status_code == 200
    assert repeated.get_json() == {
        "ok": True,
        "loadout_id": loadout_id,
        "already_exists": True,
    }
    assert db.get_inventory_products(1)[0]["quantity"] == 0

    lists = client.get(
        "/api/mobile/loadouts?date=2026-12-16", headers=auth
    ).get_json()["loadouts"]
    assert len(lists) == 1
    assert lists[0]["area"] == "North market"
    assert lists[0]["items"][0]["product_id"] == product["product_id"]
    assert lists[0]["items"][0]["quantity"] == 3

    other_auth = _login(client, "other.rep", "other-password-123")
    forbidden = client.post(
        f"/api/mobile/loadouts/{loadout_id}/taken",
        headers=other_auth,
    )
    assert forbidden.status_code == 403
    assert client.get(
        "/api/mobile/loadouts", headers=other_auth
    ).get_json()["loadouts"] == []

    taken = client.post(
        f"/api/mobile/loadouts/{loadout_id}/taken",
        headers=auth,
    )
    assert taken.status_code == 200
    assert taken.get_json()["status"] == "taken"
    cannot_delete = client.delete(
        f"/api/mobile/loadouts/{loadout_id}",
        headers=auth,
    )
    assert cannot_delete.status_code == 409


def test_mobile_loadout_validation_delete_and_office_review(loadout_setup):
    client, product_pk = loadout_setup
    auth = _login(client)
    invalid_date = client.get(
        "/api/mobile/loadouts?date=2026-02-30", headers=auth
    )
    assert invalid_date.status_code == 400
    invalid_payload = client.post(
        "/api/mobile/loadouts",
        json={
            "client_loadout_id": str(uuid.uuid4()),
            "load_date": "2026-12-16",
            "area": "North market",
            "items": [{"product_pk": product_pk, "quantity": 0}],
        },
        headers=auth,
    )
    assert invalid_payload.status_code == 400

    payload = {
        "client_loadout_id": str(uuid.uuid4()),
        "load_date": "2026-12-16",
        "area": "North market",
        "items": [{"product_pk": product_pk, "quantity": 1}],
    }
    created = client.post("/api/mobile/loadouts", json=payload, headers=auth)
    loadout_id = created.get_json()["loadout_id"]

    office_client = app.test_client()
    with office_client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "loadout.office"
    review = office_client.get(
        "/admin/mobile-loadouts?date=2026-12-16"
    )
    assert review.status_code == 200
    assert b"North market" in review.data
    assert b"Load-out test product" in review.data

    deleted = client.delete(
        f"/api/mobile/loadouts/{loadout_id}",
        headers=auth,
    )
    assert deleted.status_code == 200
    assert client.get(
        "/api/mobile/loadouts", headers=auth
    ).get_json()["loadouts"] == []
