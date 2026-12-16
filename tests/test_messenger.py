import hashlib
import hmac
import json

import db
import app as app_module
import pytest


@pytest.fixture
def messenger_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "messenger-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9601",
        "product_name": "Messenger Order Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "Messenger Supplier",
        "has_image": False,
    })
    outlet_id = db.create_outlet(
        "Messenger Test Outlet", "North", shop_type="wholesale"
    )
    client = app_module.app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    return client, product_pk, outlet_id


def _signed_post(client, event, secret="test-app-secret"):
    body = json.dumps(event).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return client.post(
        "/webhook/messenger",
        data=body,
        content_type="application/json",
        headers={"X-Hub-Signature-256": f"sha256={signature}"},
    )


def _message_event(sender, text, message_id):
    return {
        "object": "page",
        "entry": [{
            "messaging": [{
                "sender": {"id": sender},
                "message": {"mid": message_id, "text": text},
            }]
        }],
    }


def test_messenger_webhook_links_shop_and_creates_idempotent_order(
    messenger_client, monkeypatch
):
    client, _product_pk, outlet_id = messenger_client
    db.save_messenger_config(
        {
            "page_id": "page-1",
            "page_token": "private-page-token",
            "app_secret": "test-app-secret",
            "verify_token": "verify-me",
        },
        actor="owner",
    )
    sent = []
    monkeypatch.setattr(
        app_module,
        "_send_messenger_text",
        lambda recipient, text: sent.append((recipient, text)) or True,
    )
    handshake = client.get(
        "/webhook/messenger?hub.mode=subscribe"
        "&hub.verify_token=verify-me&hub.challenge=challenge-123"
    )
    assert handshake.status_code == 200
    assert handshake.get_data(as_text=True) == "challenge-123"
    assert client.get(
        "/webhook/messenger?hub.mode=subscribe"
        "&hub.verify_token=wrong&hub.challenge=secret"
    ).status_code == 403
    assert client.post(
        "/webhook/messenger",
        data=b"{}",
        content_type="application/json",
        headers={"X-Hub-Signature-256": "sha256=bad"},
    ).status_code == 403

    code = db.issue_messenger_link_code(outlet_id, actor="owner")["code"]
    psid = "123456789012345"
    linked = _signed_post(
        client, _message_event(psid, code, "message-link")
    )
    assert linked.status_code == 200
    assert db.get_messenger_link(psid)["outlet_id"] == outlet_id
    assert "Linked to Messenger Test Outlet" in sent[-1][1]

    app_module._notify_messenger_catalog_change(
        "price", "Messenger Order Product", retail=100, wholesale=80
    )
    assert "Wholesale: 80 Ks" in sent[-1][1]
    assert "100 Ks" not in sent[-1][1]
    sent_count = len(sent)
    _signed_post(client, _message_event(psid, "stop", "message-stop"))
    assert db.get_messenger_link(psid)["subscribed"] == 0
    app_module._notify_messenger_catalog_change(
        "price", "Messenger Order Product", retail=100, wholesale=80
    )
    assert len(sent) == sent_count + 1
    _signed_post(client, _message_event(psid, "start", "message-start"))
    assert db.get_messenger_link(psid)["subscribed"] == 1

    assert _signed_post(
        client, _message_event(psid, "search GTM - 9601", "message-search")
    ).status_code == 200
    assert "GTM - 9601" in sent[-1][1]
    assert "80 Ks wholesale" in sent[-1][1]
    assert _signed_post(
        client, _message_event(psid, "add GTM - 9601 2", "message-add")
    ).status_code == 200
    assert _signed_post(
        client, _message_event(psid, "confirm", "message-confirm")
    ).status_code == 200
    assert "Order submitted" in sent[-1][1], sent

    conn = db.get_db_connection()
    try:
        orders = conn.execute(
            "SELECT id, source, outlet_id, total_due FROM orders"
        ).fetchall()
    finally:
        conn.close()
    assert len(orders) == 1
    assert orders[0]["source"] == "messenger"
    assert orders[0]["outlet_id"] == outlet_id
    assert orders[0]["total_due"] == 160
    assert "Order submitted" in sent[-1][1]

    # Meta retries the same message ID; event claiming prevents replay.
    retry = _signed_post(
        client, _message_event(psid, "confirm", "message-confirm")
    )
    assert retry.status_code == 200
    conn = db.get_db_connection()
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 1
    finally:
        conn.close()


def test_messenger_settings_mask_secrets_and_link_codes_are_one_time(
    messenger_client,
):
    client, _product_pk, outlet_id = messenger_client
    saved = client.post(
        "/admin/integrations/messenger",
        data={
            "action": "save",
            "page_id": "page-2",
            "page_token": "another-secret-token",
            "app_secret": "another-app-secret",
            "verify_token": "other-verify",
        },
    )
    assert saved.status_code == 302
    page = client.get("/admin/integrations/messenger")
    assert page.status_code == 200
    assert b"another-secret-token" not in page.data
    assert b"another-app-secret" not in page.data
    assert b"another-verify" not in page.data
    assert b"oken" in page.data

    issued = client.post(
        "/admin/integrations/messenger",
        data={"action": "issue", "outlet_id": str(outlet_id)},
        follow_redirects=True,
    )
    assert issued.status_code == 200
    # The route issues exactly one live code, reflected in its success flash.
    assert b"Link code for Messenger Test Outlet:" in issued.data
    link_code = issued.data.decode().split("Link code for Messenger Test Outlet: ")[1][:6]
    assert len(link_code) == 6 and link_code.isdigit()
    assert db.link_messenger_outlet(link_code, "123456789012345")[0] == "linked"
    assert db.link_messenger_outlet(link_code, "987654321098765")[0] == "invalid"
