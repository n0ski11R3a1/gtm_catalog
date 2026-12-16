import base64
import hashlib
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

import db
import pytest
import app as app_module
from werkzeug.security import generate_password_hash

app = app_module.app


@pytest.fixture
def shop_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "shop-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - SHOP-1",
        "product_name": "Shop Portal Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "Hidden Supplier Name",
        "has_image": False,
    })
    outlet_id = db.create_outlet(
        "Portal Test Outlet", shop_type="retail"
    )
    db.save_shop_account(
        outlet_id,
        "portal.shop",
        generate_password_hash("shop-password-123"),
        actor="owner",
    )
    return product_pk, outlet_id


def _shop_login(client, username="portal.shop", password="shop-password-123"):
    return client.post(
        "/shop/login",
        data={"username": username, "password": password},
    )


def test_shop_login_attempts_lock_and_expire_with_backoff(shop_setup):
    username, remote_addr = "portal.shop", "192.0.2.10"
    now = 10_000

    for offset in range(4):
        assert db.record_shop_login_failure(
            username, remote_addr, now=now + offset
        ) is None
    first_lock = db.record_shop_login_failure(
        username, remote_addr, now=now + 4
    )
    assert first_lock == now + 34
    assert db.is_shop_login_locked(username, remote_addr, now=now + 33)
    assert not db.is_shop_login_locked(username, remote_addr, now=now + 34)

    second_lock = db.record_shop_login_failure(
        username, remote_addr, now=now + 35
    )
    assert second_lock == now + 95
    db.clear_shop_login_failures(username, remote_addr)
    assert not db.is_shop_login_locked(username, remote_addr, now=now + 35)


def test_legacy_login_attempts_migrate_once(tmp_path, monkeypatch):
    database_file = tmp_path / "legacy-login-attempts.db"
    legacy_timezone = timezone(timedelta(hours=6, minutes=30))
    expected_staff_lock = (
        datetime.now(legacy_timezone).replace(microsecond=0)
        + timedelta(seconds=60)
    )
    staff_locked_until = expected_staff_lock.strftime("%Y-%m-%d %H:%M:%S")
    expected_staff_lock_epoch = expected_staff_lock.timestamp()
    shop_locked_until = time.time() + 60
    shop_username_key, shop_ip_key = db._login_attempt_keys(
        "legacy.shop", "192.0.2.31"
    )
    conn = sqlite3.connect(database_file)
    conn.execute(
        """
        CREATE TABLE login_attempts (
            scope TEXT NOT NULL, username TEXT NOT NULL, ip TEXT NOT NULL,
            fails INTEGER NOT NULL DEFAULT 0, locked_until TEXT, updated_at TEXT,
            PRIMARY KEY (scope, username, ip)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO login_attempts
            (scope, username, ip, fails, locked_until, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "staff",
            "legacy.staff",
            "192.0.2.30",
            5,
            str(staff_locked_until),
            str(time.time()),
        ),
    )
    conn.execute(
        """
        CREATE TABLE shop_login_attempts (
            username_key TEXT NOT NULL, ip_key TEXT NOT NULL,
            failed_attempts INTEGER NOT NULL DEFAULT 0, locked_until REAL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (username_key, ip_key)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO shop_login_attempts
            (username_key, ip_key, failed_attempts, locked_until, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (shop_username_key, shop_ip_key, 5, shop_locked_until, time.time()),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DATABASE_FILE", str(database_file))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()

    assert db.is_staff_login_locked(
        "legacy.staff", "192.0.2.30", now=time.time()
    )
    conn = db.get_db_connection()
    try:
        migrated_staff_lock = conn.execute(
            """
            SELECT locked_until FROM auth_login_attempts
            WHERE scope = 'staff'
            """
        ).fetchone()["locked_until"]
    finally:
        conn.close()
    assert abs(migrated_staff_lock - expected_staff_lock_epoch) < 1
    assert db.is_shop_login_locked(
        "legacy.shop", "192.0.2.31", now=time.time()
    )
    db.clear_staff_login_failures("legacy.staff", "192.0.2.30")
    db.init_db()
    assert not db.is_staff_login_locked(
        "legacy.staff", "192.0.2.30", now=time.time()
    )


def test_locked_shop_login_is_generic_and_scoped_to_ip(shop_setup):
    remote_addr = "192.0.2.11"
    for _ in range(5):
        response = app.test_client().post(
            "/shop/login",
            data={"username": "portal.shop", "password": "wrong-password"},
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        assert response.status_code == 200
        assert b"Invalid username or password." in response.data

    locked_response = app.test_client().post(
        "/shop/login",
        data={"username": "portal.shop", "password": "shop-password-123"},
        environ_overrides={"REMOTE_ADDR": remote_addr},
    )
    assert locked_response.status_code == 200
    assert b"Invalid username or password." in locked_response.data

    other_ip_response = app.test_client().post(
        "/shop/login",
        data={"username": "portal.shop", "password": "shop-password-123"},
        environ_overrides={"REMOTE_ADDR": "192.0.2.12"},
    )
    assert other_ip_response.status_code == 302


def test_passkey_begin_throttles_unknown_user_and_ip(shop_setup):
    remote_addr = "192.0.2.41"
    for _ in range(20):
        response = app.test_client().post(
            "/shop/login/begin",
            json={"username": "unknown.passkey"},
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        assert response.status_code == 200
        assert response.get_json() == {"ok": False, "error": "not_ready"}

    locked_response = app.test_client().post(
        "/shop/login/begin",
        json={"username": "unknown.passkey"},
        environ_overrides={"REMOTE_ADDR": remote_addr},
    )
    assert locked_response.status_code == 200
    assert locked_response.get_json() == {"ok": False, "error": "not_ready"}
    assert db.is_login_locked("passkey", "unknown.passkey", remote_addr)
    assert not db.is_login_locked(
        "passkey", "unknown.passkey", "192.0.2.42"
    )


def test_shop_catalog_shows_only_own_tier_and_server_prices(shop_setup):
    product_pk, outlet_id = shop_setup
    client = app.test_client()

    unauthorized = client.get("/shop/catalog")
    assert unauthorized.status_code == 302
    assert unauthorized.location.endswith("/shop/login")

    login = _shop_login(client)
    assert login.status_code == 302
    page = client.get("/shop/catalog")
    assert page.status_code == 200
    assert b"Shop Portal Test Product" in page.data
    assert b"100 Ks" in page.data
    assert b"Hidden Supplier Name" not in page.data
    assert b"80 Ks" not in page.data
    assert b"60 Ks" not in page.data

    order_key = str(uuid.uuid4())
    response = client.post(
        "/shop/order",
        data={
            "client_order_key": order_key,
            f"qty_{product_pk}": "2",
            "tier": "wholesale",
            "price": "1",
        },
    )
    assert response.status_code == 302
    order_id = int(response.location.rsplit("/", 1)[1])

    conn = db.get_db_connection()
    try:
        order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        item = conn.execute(
            "SELECT * FROM order_items WHERE order_id = ?", (order_id,)
        ).fetchone()
    finally:
        conn.close()
    assert order["outlet_id"] == outlet_id
    assert order["shop_account_id"] is not None
    assert order["source"] == "shop-account"
    assert order["total_due"] == 200
    assert order["overstock"] == 0
    assert item["selected_tier"] == "retail"
    assert item["unit_price"] == 100
    retry = client.post(
        "/shop/order",
        data={
            "client_order_key": order_key,
            f"qty_{product_pk}": "2",
        },
    )
    assert retry.status_code == 302
    assert retry.location == response.location

    detail = client.get(response.location)
    assert detail.status_code == 200
    assert b"100 Ks" in detail.data
    assert b"80 Ks" not in detail.data
    safe_order, safe_items = db.get_shop_order(order["shop_account_id"], order_id)
    assert safe_order["total_due"] == 200
    assert "actual_base_snapshot" not in safe_items[0]
    assert "unit_wholesale" not in safe_items[0]

    other_outlet_id = db.create_outlet(
        "Other Portal Outlet", shop_type="retail"
    )
    db.save_shop_account(
        other_outlet_id,
        "other.shop",
        generate_password_hash("other-shop-password"),
        actor="owner",
    )
    other_client = app.test_client()
    assert _shop_login(
        other_client, "other.shop", "other-shop-password"
    ).status_code == 302
    assert other_client.get(response.location).status_code == 404
    assert (
        f'href="/shop/orders/{order_id}"'.encode()
        not in other_client.get("/shop/orders").data
    )


def test_wholesale_shop_gets_only_server_selected_wholesale_price(shop_setup):
    product_pk, _retail_outlet_id = shop_setup
    wholesale_outlet_id = db.create_outlet(
        "Wholesale Portal Outlet", shop_type="area_wholesale"
    )
    db.save_shop_account(
        wholesale_outlet_id,
        "wholesale.shop",
        generate_password_hash("wholesale-password"),
        actor="owner",
    )
    client = app.test_client()
    assert _shop_login(
        client, "wholesale.shop", "wholesale-password"
    ).status_code == 302

    page = client.get("/shop/catalog")
    assert b"wholesale price list" in page.data
    assert b"80 Ks" in page.data
    assert b"100 Ks" not in page.data

    order = client.post(
        "/shop/order",
        data={
            "client_order_key": str(uuid.uuid4()),
            f"qty_{product_pk}": "1",
            "tier": "retail",
        },
    )
    assert order.status_code == 302
    detail = client.get(order.location)
    assert b"80 Ks" in detail.data
    assert b"100 Ks" not in detail.data


def test_offline_shop_order_sync_is_account_scoped_and_retry_safe(shop_setup):
    product_pk, _outlet_id = shop_setup
    client = app.test_client()
    assert _shop_login(client).status_code == 302
    account = db.get_shop_account_for_login("portal.shop")
    client_order_key = str(uuid.uuid4())
    payload = {
        "shop_account_id": account["id"],
        "orders": [
            {
                "client_order_key": client_order_key,
                "items": [
                    {
                        "product_pk": product_pk,
                        "quantity": 2,
                        "unit_price": 1,
                        "tier": "wholesale",
                    }
                ],
            }
        ],
    }

    offline_shell = app.test_client().get("/shop/offline")
    assert offline_shell.status_code == 200
    assert b"Offline shop orders" in offline_shell.data

    response = client.post("/shop/offline-orders/sync", json=payload)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    result = response.get_json()["results"][0]
    assert result["ok"] is True
    assert result["total_due"] == 200
    conn = db.get_db_connection()
    try:
        saved = conn.execute(
            "SELECT overstock FROM orders WHERE id = ?", (result["order_id"],)
        ).fetchone()
    finally:
        conn.close()
    assert saved["overstock"] == 1
    assert "total_retail" not in result
    assert "total_wholesale" not in result

    retry = client.post("/shop/offline-orders/sync", json=payload)
    assert retry.get_json()["results"][0]["order_id"] == result["order_id"]

    wrong_account = client.post(
        "/shop/offline-orders/sync",
        json={**payload, "shop_account_id": account["id"] + 1000},
    )
    assert wrong_account.status_code == 403


def test_shop_password_update_revokes_existing_session(shop_setup):
    _, outlet_id = shop_setup
    client = app.test_client()
    assert _shop_login(client).status_code == 302

    account = db.get_shop_account_for_outlet(outlet_id)
    auth = db.get_shop_account_for_login("portal.shop")
    with client.session_transaction() as session:
        session["shop_account_id"] = account["id"]
        session["shop_session_version"] = auth["session_version"]
    admin = app.test_client()
    with admin.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    update = admin.post(
        f"/admin/outlets/{outlet_id}/shop-account",
        data={
            "username": "portal.shop",
            "password": "replacement-password",
            "active": "on",
        },
    )
    assert update.status_code == 302

    stale_session = client.get("/shop/catalog")
    assert stale_session.status_code == 302
    assert stale_session.location.endswith("/shop/login")

    assert _shop_login(client, password="shop-password-123").status_code == 200
    assert _shop_login(client, password="replacement-password").status_code == 302


def test_owner_can_revoke_all_shop_sessions(shop_setup):
    _, outlet_id = shop_setup
    shop_client = app.test_client()
    assert _shop_login(shop_client).status_code == 302
    owner_client = app.test_client()
    with owner_client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"

    response = owner_client.post(
        f"/admin/outlets/{outlet_id}/shop-sessions/revoke",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"All active shop sessions have been revoked." in response.data
    revoked = shop_client.get("/shop/catalog")
    assert revoked.status_code == 302
    assert revoked.location.endswith("/shop/login")


def test_shop_account_limits_to_one_device_and_owner_can_release_it(shop_setup):
    _, outlet_id = shop_setup
    first_client = app.test_client()
    second_client = app.test_client()
    assert _shop_login(first_client).status_code == 302
    blocked_login = _shop_login(second_client)
    assert blocked_login.status_code == 200
    assert b"already signed in on another device" in blocked_login.data
    account = db.get_shop_account_for_login("portal.shop")
    assert len(db.get_shop_active_sessions(account["id"])) == 1

    with first_client.session_transaction() as session:
        first_token = session["shop_session_token"]
    conn = db.get_db_connection()
    try:
        first_session = conn.execute(
            "SELECT id FROM shop_sessions WHERE token_hash = ?",
            (hashlib.sha256(first_token.encode("utf-8")).hexdigest(),),
        ).fetchone()
    finally:
        conn.close()
    assert first_session is not None

    owner_client = app.test_client()
    with owner_client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    detail = owner_client.get(f"/admin/outlets/{outlet_id}")
    assert detail.status_code == 200
    assert b"Active shop sessions" in detail.data
    assert b"Device " in detail.data

    rename = owner_client.post(
        f"/admin/outlets/{outlet_id}/shop-sessions/{first_session['id']}/rename",
        data={"device_name": "Front counter"},
        follow_redirects=True,
    )
    assert rename.status_code == 200
    assert b"Front counter" in rename.data

    revoke = owner_client.post(
        f"/admin/outlets/{outlet_id}/shop-sessions/{first_session['id']}/revoke",
        follow_redirects=True,
    )
    assert revoke.status_code == 200
    assert b"The selected shop session has been revoked." in revoke.data
    assert first_client.get("/shop/catalog").location.endswith("/shop/login")
    assert _shop_login(second_client).status_code == 302
    assert second_client.get("/shop/catalog").status_code == 200


def test_shop_account_merge_moves_account_and_revokes_old_session(shop_setup):
    _, source_id = shop_setup
    target_id = db.create_outlet("Merge Target", shop_type="retail")
    account = db.get_shop_account_for_outlet(source_id)
    auth = db.get_shop_account_for_login("portal.shop")

    db.merge_outlets(source_id, target_id, actor="owner")

    moved = db.get_shop_account_for_outlet(target_id)
    assert moved["id"] == account["id"]
    assert db.get_shop_account_by_id(account["id"])["session_version"] == (
        auth["session_version"] + 1
    )


def test_owner_passkey_link_resets_credential_and_revokes_shop_session(
    shop_setup, monkeypatch
):
    _, outlet_id = shop_setup
    monkeypatch.setattr(app_module, "FIDO2_AVAILABLE", True)
    account = db.get_shop_account_for_outlet(outlet_id)
    conn = db.get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO shop_credentials (shop_account_id, credential_data, sign_count)
            VALUES (?, ?, 0)
            """,
            (account["id"], b"existing-credential"),
        )
        conn.commit()
    finally:
        conn.close()
    shop_client = app.test_client()
    assert _shop_login(shop_client).status_code == 302

    owner_client = app.test_client()
    with owner_client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    response = owner_client.post(
        f"/admin/outlets/{outlet_id}/shop-passkey-link",
        follow_redirects=True,
    )
    assert response.status_code == 200
    match = re.search(rb"/shop/passkey-setup/([A-Za-z0-9_-]+)", response.data)
    assert match
    token = match.group(1).decode("ascii")
    assert db.get_shop_setup_details(token)["username"] == "portal.shop"
    assert db.get_shop_credential(account["id"]) is None

    conn = db.get_db_connection()
    try:
        saved_hashes = conn.execute(
            "SELECT token_hash FROM shop_setup_tokens"
        ).fetchall()
    finally:
        conn.close()
    assert hashlib.sha256(token.encode("ascii")).hexdigest() == saved_hashes[0][0]
    assert token not in saved_hashes[0][0]

    stale = shop_client.get("/shop/catalog")
    assert stale.status_code == 302
    assert stale.location.endswith("/shop/login")


@pytest.mark.skipif(
    not app_module.FIDO2_AVAILABLE,
    reason="FIDO2 dependency is not installed in this test environment",
)
def test_passkey_setup_begin_returns_webauthn_options(shop_setup):
    _, outlet_id = shop_setup
    account = db.get_shop_account_for_outlet(outlet_id)
    token = "test-one-use-setup-token"
    db.issue_shop_setup_token(account["id"], token, actor="owner")

    client = app.test_client()
    page = client.get(f"/shop/passkey-setup/{token}")
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "private, no-store"
    assert b"Create passkey" in page.data

    response = client.post(f"/shop/passkey-setup/{token}/begin", json={})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["options"]["challenge"]
    assert payload["options"]["rp"]["id"] == "localhost"
    assert payload["options"]["user"]["name"] == "portal.shop"


@pytest.mark.skipif(
    not app_module.FIDO2_AVAILABLE,
    reason="FIDO2 dependency is not installed in this test environment",
)
def test_shop_passkey_authentication_verifies_and_starts_account_session(shop_setup):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from fido2.cose import ES256
    from fido2.webauthn import AttestedCredentialData

    account = db.get_shop_account_for_login("portal.shop")
    credential_id = b"shop-test-credential"
    private_key = ec.generate_private_key(ec.SECP256R1())
    credential_data = AttestedCredentialData.create(
        b"\x00" * 16,
        credential_id,
        ES256.from_cryptography_key(private_key.public_key()),
    )
    conn = db.get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO shop_credentials (shop_account_id, credential_data, sign_count)
            VALUES (?, ?, 0)
            """,
            (account["id"], bytes(credential_data)),
        )
        conn.commit()
    finally:
        conn.close()

    client = app.test_client()
    db.record_login_failure(
        "passkey", "portal.shop", "127.0.0.1", threshold=20
    )
    begin = client.post("/shop/login/begin", json={"username": "portal.shop"})
    assert begin.status_code == 200
    options = begin.get_json()["options"]
    assert begin.headers["Cache-Control"] == "private, no-store"
    assert options["allowCredentials"][0]["id"]

    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")
    client_data = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": options["challenge"],
            "origin": "http://localhost",
            "crossOrigin": False,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    authenticator_data = (
        hashlib.sha256(b"localhost").digest()
        + b"\x05"
        + (1).to_bytes(4, "big")
    )
    signature = private_key.sign(
        authenticator_data + hashlib.sha256(client_data).digest(),
        ec.ECDSA(hashes.SHA256()),
    )
    assertion = {
        "id": encode(credential_id),
        "rawId": encode(credential_id),
        "type": "public-key",
        "response": {
            "clientDataJSON": encode(client_data),
            "authenticatorData": encode(authenticator_data),
            "signature": encode(signature),
            "userHandle": None,
        },
    }
    with client.session_transaction() as session:
        replay_session_data = dict(session)
    replay_client = app.test_client()
    with replay_client.session_transaction() as session:
        session.update(replay_session_data)

    response = client.post("/shop/login/finish", json=assertion)
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "redirect": "/shop/catalog"}
    assert not db.is_login_locked(
        "passkey", "portal.shop", "127.0.0.1"
    )
    replay = replay_client.post("/shop/login/finish", json=assertion)
    assert replay.status_code == 400
    assert replay.get_json()["error"] == "stale"
    assert db.get_shop_credential(account["id"])["sign_count"] == 1
    assert not db.update_shop_passkey_sign_count(
        account["id"],
        account["session_version"],
        expected_count=1,
        new_count=0,
    )
    assert db.get_shop_credential(account["id"])["sign_count"] == 1
    assert client.get("/shop/catalog").status_code == 200
