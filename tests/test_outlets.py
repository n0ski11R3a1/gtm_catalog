import uuid
from datetime import datetime, timezone

import db
import pytest
from app import app
from werkzeug.security import generate_password_hash


@pytest.fixture
def outlet_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "outlet-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_product({
        "product_id": "GTM - 9101",
        "product_name": "Outlet Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "Test Supplier",
        "has_image": False,
    })
    db.add_rep(
        "T-OUTLET",
        "Outlet Rep",
        username="outlet.rep",
        password_hash=generate_password_hash("test-password-123"),
    )
    return app.test_client()


def _mobile_context(client):
    response = client.post(
        "/api/mobile/login",
        json={"username": "outlet.rep", "password": "test-password-123"},
    )
    assert response.status_code == 200
    token = response.get_json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    catalog = client.get("/api/mobile/catalog", headers=headers).get_json()
    return headers, catalog


def _offline_order(catalog, outlet_name, *, outlet_id=None, visit_location=None):
    order = {
        "client_order_id": str(uuid.uuid4()),
        "catalog_snapshot_id": catalog["snapshot_id"],
        "outlet_name": outlet_name,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "items": [{"product_pk": catalog["products"][0]["id"], "quantity": 2}],
    }
    if outlet_id is not None:
        order["outlet_id"] = outlet_id
    if visit_location is not None:
        order["visit_location"] = visit_location
    return order


def _offline_visit(outlet_name, *, client_visit_id=None, outlet_id=None, visit_location=None):
    visit = {
        "client_visit_id": client_visit_id or str(uuid.uuid4()),
        "outlet_name": outlet_name,
        "visit_type": "follow_up",
        "note": "Discussed next order",
        "visited_at": datetime.now(timezone.utc).isoformat(),
    }
    if outlet_id is not None:
        visit["outlet_id"] = outlet_id
    if visit_location is not None:
        visit["visit_location"] = visit_location
    return visit


def _set_outlet_pin(outlet_id, latitude, longitude):
    conn = db.get_db_connection()
    conn.execute(
        "UPDATE outlets SET lat = ?, lng = ? WHERE id = ?",
        (latitude, longitude, outlet_id),
    )
    conn.commit()
    conn.close()


def test_offline_order_creates_outlet_visit_and_resolves_alias(outlet_client):
    outlet_id = db.create_outlet("Golden Shop", area="Township A")
    db.add_outlet_alias(outlet_id, "Golden Store")
    headers, catalog = _mobile_context(outlet_client)

    response = outlet_client.post(
        "/api/mobile/sync",
        headers=headers,
        json={"orders": [_offline_order(catalog, "Golden Store")]},
    )
    result = response.get_json()["results"][0]
    assert result["ok"] is True

    order, _items = db.get_order(result["order_id"])
    outlet = db.get_outlet(outlet_id)
    assert order["outlet_id"] == outlet_id
    assert order["outlet_name"] == "Golden Shop"
    assert [alias["alias"] for alias in outlet["aliases"]] == ["Golden Store"]
    assert len(outlet["visits"]) == 1
    assert outlet["visits"][0]["order_id"] == result["order_id"]


def test_standalone_offline_visit_resolves_alias_and_is_retry_safe(outlet_client):
    outlet_id = db.create_outlet("Follow-up Shop")
    db.add_outlet_alias(outlet_id, "Follow Up Store")
    headers, _catalog = _mobile_context(outlet_client)
    visit = _offline_visit(
        "Follow Up Store",
        visit_location={"latitude": 16.8, "longitude": 96.2, "accuracy": 12},
    )

    first = outlet_client.post(
        "/api/mobile/visits/sync", headers=headers, json={"visits": [visit]}
    ).get_json()["results"][0]
    retry = outlet_client.post(
        "/api/mobile/visits/sync", headers=headers, json={"visits": [visit]}
    ).get_json()["results"][0]
    outlet = db.get_outlet(outlet_id)

    assert first["ok"] is True
    assert retry["ok"] is True
    assert retry["already_synced"] is True
    assert first["visit_id"] == retry["visit_id"]
    assert len(outlet["visits"]) == 1
    assert outlet["visits"][0]["visit_type"] == "follow_up"
    assert outlet["visits"][0]["note"] == "Discussed next order"
    assert outlet["visits"][0]["latitude"] == 16.8
    assert outlet["orders"] == []


def test_standalone_visit_rejects_ambiguous_outlet_and_invalid_gps(outlet_client):
    db.create_outlet("Shared Visit Shop", area="North")
    db.create_outlet("Shared Visit Shop", area="South")
    headers, _catalog = _mobile_context(outlet_client)
    ambiguous = _offline_visit("Shared Visit Shop")
    invalid_gps = _offline_visit(
        "New Visit Shop",
        visit_location={"latitude": 0, "longitude": 181, "accuracy": 2},
    )

    response = outlet_client.post(
        "/api/mobile/visits/sync",
        headers=headers,
        json={"visits": [ambiguous, invalid_gps]},
    )
    results = response.get_json()["results"]

    assert all(result["ok"] is False for result in results)
    assert "multiple outlets" in results[0]["error"]
    assert "coordinate ranges" in results[1]["error"]
    outlets = db.get_all_outlets()
    assert len(outlets) == 2
    assert all(not db.get_outlet(outlet["id"])["visits"] for outlet in outlets)


def test_standalone_visit_sync_requires_rep_authentication(outlet_client):
    response = outlet_client.post(
        "/api/mobile/visits/sync",
        json={"visits": [_offline_visit("Unauthenticated Shop")]},
    )

    assert response.status_code == 401
    assert db.get_all_outlets() == []


def test_offline_order_can_select_between_same_named_outlets(outlet_client):
    first_id = db.create_outlet("Corner Shop", area="North")
    second_id = db.create_outlet("Corner Shop", area="South")
    headers, catalog = _mobile_context(outlet_client)
    order = _offline_order(catalog, "Corner Shop", outlet_id=second_id)

    response = outlet_client.post(
        "/api/mobile/sync",
        headers=headers,
        json={"orders": [order]},
    )
    result = response.get_json()["results"][0]

    assert result["ok"] is True
    saved, _items = db.get_order(result["order_id"])
    assert saved["outlet_id"] == second_id
    assert db.get_outlet(first_id)["orders"] == []


def test_ambiguous_unselected_outlet_is_not_guessed(outlet_client):
    first_id = db.create_outlet("Market Shop", area="North")
    second_id = db.create_outlet("Market Shop", area="South")
    headers, catalog = _mobile_context(outlet_client)

    response = outlet_client.post(
        "/api/mobile/sync",
        headers=headers,
        json={"orders": [_offline_order(catalog, "Market Shop")]},
    )
    result = response.get_json()["results"][0]
    saved, _items = db.get_order(result["order_id"])

    assert result["ok"] is True
    assert saved["outlet_id"] is None
    assert db.get_outlet(first_id)["orders"] == []
    assert db.get_outlet(second_id)["orders"] == []


def test_offline_order_saves_opt_in_gps_to_visit_and_outlet(outlet_client):
    outlet_id = db.create_outlet("GPS Shop")
    headers, catalog = _mobile_context(outlet_client)
    location = {"latitude": 16.8661, "longitude": 96.1951, "accuracy": 8.5}

    response = outlet_client.post(
        "/api/mobile/sync",
        headers=headers,
        json={"orders": [_offline_order(
            catalog, "GPS Shop", outlet_id=outlet_id, visit_location=location
        )]},
    )
    result = response.get_json()["results"][0]
    outlet = db.get_outlet(outlet_id)

    assert result["ok"] is True
    assert outlet["lat"] == location["latitude"]
    assert outlet["lng"] == location["longitude"]
    assert outlet["visits"][0]["latitude"] == location["latitude"]
    assert outlet["visits"][0]["longitude"] == location["longitude"]
    assert outlet["visits"][0]["accuracy"] == location["accuracy"]


def test_mobile_order_near_office_saves_order_without_visit_or_learned_pin(outlet_client):
    db.save_outlet_location_settings(
        100,
        office_latitude="16.8",
        office_longitude="96.2",
        actor="admin",
    )
    headers, catalog = _mobile_context(outlet_client)
    order = _offline_order(
        catalog,
        "Office-side Shop",
        visit_location={"latitude": 16.80005, "longitude": 96.2, "accuracy": 8},
    )

    response = outlet_client.post(
        "/api/mobile/sync", headers=headers, json={"orders": [order]}
    )
    result = response.get_json()["results"][0]
    saved_order, _items = db.get_order(result["order_id"])
    outlet = db.get_outlet(saved_order["outlet_id"])

    assert result["ok"] is True
    assert result["visit_ignored_near_office"] is True
    assert saved_order["status"] == "New"
    assert outlet["visits"] == []
    assert outlet["lat"] is None
    assert outlet["lng"] is None


def test_standalone_visit_near_office_is_acknowledged_without_creating_outlet(outlet_client):
    db.save_outlet_location_settings(
        100,
        office_latitude="16.8",
        office_longitude="96.2",
        actor="admin",
    )
    headers, _catalog = _mobile_context(outlet_client)
    visit = _offline_visit(
        "Office-only Draft Shop",
        visit_location={"latitude": 16.80005, "longitude": 96.2, "accuracy": 8},
    )

    response = outlet_client.post(
        "/api/mobile/visits/sync", headers=headers, json={"visits": [visit]}
    )
    result = response.get_json()["results"][0]

    assert result["ok"] is True
    assert result["ignored_near_office"] is True
    assert db.get_all_outlets() == []


def test_inaccurate_visit_location_is_saved_but_not_learned_as_outlet_pin(outlet_client):
    outlet_id = db.create_outlet("Low Accuracy Shop")
    headers, _catalog = _mobile_context(outlet_client)
    visit = _offline_visit(
        "Low Accuracy Shop",
        outlet_id=outlet_id,
        visit_location={"latitude": 16.8, "longitude": 96.2, "accuracy": 80},
    )

    response = outlet_client.post(
        "/api/mobile/visits/sync", headers=headers, json={"visits": [visit]}
    )
    outlet = db.get_outlet(outlet_id)

    assert response.get_json()["results"][0]["ok"] is True
    assert len(outlet["visits"]) == 1
    assert outlet["visits"][0]["latitude"] == 16.8
    assert outlet["lat"] is None


def test_mobile_sync_rejects_out_of_range_gps_without_creating_order(outlet_client):
    headers, catalog = _mobile_context(outlet_client)
    order = _offline_order(
        catalog,
        "Invalid GPS Shop",
        visit_location={"latitude": 91, "longitude": 0, "accuracy": 1},
    )

    response = outlet_client.post(
        "/api/mobile/sync", headers=headers, json={"orders": [order]}
    )

    result = response.get_json()["results"][0]
    assert result["ok"] is False
    assert "coordinate ranges" in result["error"]
    assert db.get_all_orders() == []
    assert db.get_all_outlets() == []


def test_outlet_admin_requires_login_and_renders_directory(outlet_client):
    assert outlet_client.get("/admin/outlets").status_code == 302
    with outlet_client.session_transaction() as session:
        session["admin"] = True

    response = outlet_client.post(
        "/admin/outlets",
        data={"name": "Admin Shop", "area": "Downtown", "shop_type": "retail"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Admin Shop" in response.data
    outlet = db.get_all_outlets()[0]
    detail = outlet_client.get(f"/admin/outlets/{outlet['id']}")
    assert detail.status_code == 200
    assert b"Visit history" in detail.data


def test_outlet_merge_preserves_orders_visits_aliases_and_profile(outlet_client):
    target_id = db.create_outlet(
        "Central Shop", area="North", credit_limit=1000
    )
    source_id = db.create_outlet(
        "Central Shop Branch",
        area="South",
        note="Former branch",
        shop_type="retail",
        credit_limit=500,
    )
    db.add_outlet_alias(target_id, "Central")
    db.add_outlet_alias(source_id, "Old Central")
    db.add_outlet_alias(source_id, "Central Shop")
    headers, catalog = _mobile_context(outlet_client)
    order = _offline_order(
        catalog,
        "Central Shop Branch",
        outlet_id=source_id,
        visit_location={"latitude": 16.8, "longitude": 96.2, "accuracy": 10},
    )
    synced = outlet_client.post(
        "/api/mobile/sync", headers=headers, json={"orders": [order]}
    ).get_json()["results"][0]
    assert synced["ok"] is True

    merged = db.merge_outlets(source_id, target_id, actor="finance-user")
    target = db.get_outlet(target_id)
    saved_order, _items = db.get_order(synced["order_id"])

    assert merged == {
        "source_name": "Central Shop Branch",
        "target_name": "Central Shop",
        "orders_moved": 1,
        "visits_moved": 1,
    }
    assert db.get_outlet(source_id) is None
    assert saved_order["outlet_id"] == target_id
    assert saved_order["outlet_name"] == "Central Shop"
    assert target["area"] == "North"
    assert target["note"] == "Former branch"
    assert target["shop_type"] == "retail"
    assert target["credit_limit"] == 1000
    assert {alias["alias"] for alias in target["aliases"]} == {
        "Central",
        "Old Central",
        "Central Shop Branch",
    }
    assert len(target["orders"]) == 1
    assert len(target["visits"]) == 1
    assert target["merged_sources"][0]["source_name"] == "Central Shop Branch"
    assert target["merged_sources"][0]["merged_by"] == "finance-user"
    assert target["merged_sources"][0]["source_profile"]["note"] == "Former branch"
    assert db.get_outlet_merge_candidates() == []

    follow_up_order = _offline_order(catalog, "Central Shop Branch")
    follow_up = outlet_client.post(
        "/api/mobile/sync",
        headers=headers,
        json={"orders": [follow_up_order]},
    ).get_json()["results"][0]
    resolved, _items = db.get_order(follow_up["order_id"])
    assert follow_up["ok"] is True
    assert resolved["outlet_id"] == target_id


def test_outlet_merge_refuses_alias_collisions_with_other_outlets(outlet_client):
    target_id = db.create_outlet("North Shop", area="North")
    source_id = db.create_outlet("North Shop", area="South")
    other_id = db.create_outlet("Other Shop")
    db.add_outlet_alias(source_id, "Shared Name")
    db.add_outlet_alias(other_id, "Shared Name")

    with pytest.raises(ValueError, match="assigned to another outlet"):
        db.merge_outlets(source_id, target_id, actor="owner")

    assert db.get_outlet(source_id) is not None
    assert db.get_outlet(target_id) is not None
    assert db.get_outlet_merge_candidates()


def test_outlet_merge_route_requires_permission_and_confirmation(outlet_client):
    source_id = db.create_outlet("Duplicate Shop", area="West")
    target_id = db.create_outlet("Duplicate Shop", area="East")
    assert outlet_client.post(
        "/admin/outlets/merge",
        data={"source_id": source_id, "target_id": target_id},
    ).status_code == 302

    with outlet_client.session_transaction() as session:
        session["admin"] = True
    page = outlet_client.get("/admin/outlets")
    assert b"Possible duplicate outlets" in page.data
    assert b"data-confirm-message=" in page.data

    response = outlet_client.post(
        "/admin/outlets/merge",
        data={"source_id": source_id, "target_id": target_id},
    )
    assert response.status_code == 302
    assert db.get_outlet(source_id) is None
    assert db.get_outlet(target_id)["merged_sources"][0]["source_name"] == "Duplicate Shop"
    detail = outlet_client.get(f"/admin/outlets/{target_id}")
    assert b"Merged outlet history" in detail.data
    assert b"Original profile" in detail.data


def test_gps_proximity_suggests_only_outlets_within_review_radius(outlet_client):
    nearby_id = db.create_outlet("River Market", area="North")
    close_id = db.create_outlet("Hill Grocery", area="South")
    far_id = db.create_outlet("Lake Store", area="East")
    _set_outlet_pin(nearby_id, 16.8, 96.2)
    _set_outlet_pin(close_id, 16.8001, 96.2)
    _set_outlet_pin(far_id, 16.805, 96.2)

    candidates = db.get_outlet_merge_candidates()
    pairs = {
        frozenset((candidate["left"]["id"], candidate["right"]["id"]))
        for candidate in candidates
    }

    assert frozenset((nearby_id, close_id)) in pairs
    assert frozenset((nearby_id, far_id)) not in pairs
    nearby = next(
        candidate for candidate in candidates
        if {candidate["left"]["id"], candidate["right"]["id"]}
        == {nearby_id, close_id}
    )
    assert any("GPS pins within 100 m" in reason for reason in nearby["reasons"])


def test_duplicate_suggestion_can_be_dismissed_and_restored(outlet_client):
    first_id = db.create_outlet("Market Outlet", area="West")
    second_id = db.create_outlet("Market Outlet", area="East")
    with outlet_client.session_transaction() as session:
        session["admin"] = True

    assert b"Possible duplicate outlets" in outlet_client.get("/admin/outlets").data
    dismissed = outlet_client.post(
        "/admin/outlets/duplicates/dismiss",
        data={"first_id": first_id, "second_id": second_id},
        follow_redirects=True,
    )
    assert dismissed.status_code == 200
    assert b"Possible duplicate outlets" not in dismissed.data
    assert db.get_outlet_merge_candidates() == []

    review = outlet_client.get("/admin/outlets?show_dismissed=1")
    assert b"Marked as separate outlets" in review.data
    restored = outlet_client.post(
        "/admin/outlets/duplicates/restore",
        data={"first_id": second_id, "second_id": first_id},
        follow_redirects=True,
    )
    assert restored.status_code == 200
    assert db.get_outlet_merge_candidates()


def test_resetting_outlet_pin_keeps_visit_location_history(outlet_client):
    outlet_id = db.create_outlet("Pin Reset Shop")
    headers, _catalog = _mobile_context(outlet_client)
    visit = _offline_visit(
        "Pin Reset Shop",
        outlet_id=outlet_id,
        visit_location={"latitude": 16.8, "longitude": 96.2, "accuracy": 8},
    )
    result = outlet_client.post(
        "/api/mobile/visits/sync", headers=headers, json={"visits": [visit]}
    ).get_json()["results"][0]
    assert result["ok"] is True
    assert outlet_client.post(
        f"/admin/outlets/{outlet_id}/location/reset"
    ).status_code == 302

    with outlet_client.session_transaction() as session:
        session["admin"] = True
    detail = outlet_client.get(f"/admin/outlets/{outlet_id}")
    assert b"Reset map pin" in detail.data
    reset = outlet_client.post(
        f"/admin/outlets/{outlet_id}/location/reset",
        follow_redirects=True,
    )
    outlet = db.get_outlet(outlet_id)

    assert reset.status_code == 200
    assert outlet["lat"] is None
    assert outlet["lng"] is None
    assert outlet["visits"][0]["latitude"] == 16.8
    assert outlet["visits"][0]["longitude"] == 96.2


def test_outlet_location_settings_change_radius_and_validate_office_pin(outlet_client):
    first_id = db.create_outlet("GPS Market", area="North")
    second_id = db.create_outlet("GPS Grocery", area="South")
    _set_outlet_pin(first_id, 16.8, 96.2)
    _set_outlet_pin(second_id, 16.8002, 96.2)
    with outlet_client.session_transaction() as session:
        session["admin"] = True

    page = outlet_client.get("/admin/outlets/location-settings")
    assert page.status_code == 200
    assert b'value="100"' in page.data

    saved = outlet_client.post(
        "/admin/outlets/location-settings",
        data={
            "duplicate_radius_m": "10",
            "office_latitude": "16.85",
            "office_longitude": "96.15",
        },
    )
    assert saved.status_code == 302
    settings = db.get_outlet_location_settings()
    assert settings == {
        "duplicate_radius_m": 10,
        "office_latitude": 16.85,
        "office_longitude": 96.15,
    }
    assert not db.get_outlet_merge_candidates()
    conn = db.get_db_connection()
    actor_count = conn.execute(
        "SELECT COUNT(*) FROM business_settings WHERE updated_by != ''"
    ).fetchone()[0]
    conn.close()
    assert actor_count == 3

    wider_radius = outlet_client.post(
        "/admin/outlets/location-settings",
        data={
            "duplicate_radius_m": "30",
            "office_latitude": "16.85",
            "office_longitude": "96.15",
        },
    )
    assert wider_radius.status_code == 302
    assert db.get_outlet_merge_candidates()
    assert b"within 30 meters" in outlet_client.get("/admin/outlets").data

    invalid = outlet_client.post(
        "/admin/outlets/location-settings",
        data={
            "duplicate_radius_m": "50",
            "office_latitude": "91",
            "office_longitude": "96",
        },
    )
    assert invalid.status_code == 200
    assert b"outside valid latitude/longitude ranges" in invalid.data
    assert db.get_outlet_location_settings()["duplicate_radius_m"] == 30

    disabled = outlet_client.post(
        "/admin/outlets/location-settings",
        data={
            "duplicate_radius_m": "0",
            "office_latitude": "",
            "office_longitude": "",
        },
    )
    assert disabled.status_code == 302
    assert db.get_outlet_location_settings() == {
        "duplicate_radius_m": 0,
        "office_latitude": None,
        "office_longitude": None,
    }
    assert not db.get_outlet_merge_candidates()
