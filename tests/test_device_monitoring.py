import db
from app import app
from werkzeug.security import generate_password_hash


def _init_database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "device-monitor.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()


def _owner_client():
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "monitor.owner"
    return client


def test_device_monitor_lists_and_renames_rep_and_shop_sessions(
    tmp_path, monkeypatch
):
    _init_database(tmp_path, monkeypatch)
    db.add_rep(
        "T-DEVICE",
        "Device Rep",
        username="device.rep",
        password_hash=generate_password_hash("device-password-123"),
    )
    mobile = app.test_client()
    response = mobile.post(
        "/api/mobile/login",
        json={
            "username": "device.rep",
            "password": "device-password-123",
            "device_name": "Delivery handset",
        },
    )
    assert response.status_code == 200
    token = response.get_json()["access_token"]
    assert mobile.get(
        "/api/mobile/catalog",
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 200

    outlet_id = db.create_outlet("Monitored outlet", shop_type="retail")
    db.save_shop_account(
        outlet_id,
        "monitor.shop",
        generate_password_hash("shop-password-123"),
        actor="owner",
    )
    account = db.get_shop_account_for_outlet(outlet_id)
    account = db.get_shop_account_by_id(account["id"])
    db.create_shop_session(
        account["id"],
        account["session_version"],
        "opaque-shop-session-token",
        3600,
        user_agent="Mobile browser",
    )

    client = _owner_client()
    page = client.get("/admin/devices")
    assert page.status_code == 200
    assert b"Device Rep" in page.data
    assert b"Monitored outlet" in page.data
    assert b"opaque-shop-session-token" not in page.data
    staff_session = db.get_active_staff_sessions()[0]
    assert staff_session["username"] == "monitor.owner"
    assert client.post(
        f"/admin/devices/staff/{staff_session['session_id']}/rename",
        data={"device_name": "Office desktop"},
    ).status_code == 302
    assert db.get_active_staff_sessions()[0]["device_name"] == "Office desktop"

    rep = db.get_mobile_device_sessions()[0]
    renamed = client.post(
        f"/admin/devices/mobile/{rep['rep_id']}/rename",
        data={"device_name": "Rep tablet"},
    )
    assert renamed.status_code == 302
    assert db.get_mobile_device_sessions()[0]["mobile_device_name"] == "Rep tablet"
    assert client.post(
        f"/admin/devices/staff/{staff_session['session_id']}/revoke"
    ).status_code == 302
    assert client.get("/admin/devices").status_code == 302


def test_push_monitor_tracks_outcomes_without_exposing_subscription_keys(
    tmp_path, monkeypatch
):
    _init_database(tmp_path, monkeypatch)
    client = _owner_client()
    endpoint = "https://push.example.test/private-endpoint"
    subscribe = client.post(
        "/api/push/subscribe",
        json={
            "endpoint": endpoint,
            "keys": {"p256dh": "private-p256dh", "auth": "private-auth"},
            "device_name": "Owner laptop",
        },
    )
    assert subscribe.status_code == 200
    monitor = db.get_push_monitor_data()
    assert len(monitor["subscriptions"]) == 1
    subscription = monitor["subscriptions"][0]
    assert subscription["user_label"] == "monitor.owner"
    assert subscription["device_name"] == "Owner laptop"
    assert endpoint not in subscription
    assert "p256dh" not in subscription
    assert "auth" not in subscription

    db.log_push_delivery(
        subscription["id"],
        subscription["user_label"],
        subscription["device_name"],
        "Price update",
        "A product changed",
        "/product/GTM-1",
        sent=False,
    )
    page = client.get("/admin/push-monitor")
    assert page.status_code == 200
    assert b"Failed" in page.data
    assert b"private-endpoint" not in page.data
    assert b"private-p256dh" not in page.data

    role_id = db.create_staff_role(
        "catalog-only", "Catalog only", ["catalog.view"]
    )
    staff_user_id = db.create_staff_user(
        "catalog.reader",
        "Catalog Reader",
        generate_password_hash("reader-password-123"),
        role_id,
    )
    restricted = app.test_client()
    with restricted.session_transaction() as session:
        session["admin"] = True
        session["staff_user_id"] = staff_user_id
    assert restricted.get("/admin/push-monitor").status_code == 403
    assert restricted.post(
        "/api/push/unsubscribe", json={"endpoint": endpoint}
    ).status_code == 200
    assert len(db.get_push_monitor_data()["subscriptions"]) == 1
