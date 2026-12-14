import uuid

import pytest
from werkzeug.security import generate_password_hash

import db
from app import app


@pytest.fixture
def chat_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "chat-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    password_hash = generate_password_hash("test-password-123")
    db.add_rep(
        "T-CHAT1", "Chat Rep One", username="chat.one",
        password_hash=password_hash,
    )
    db.add_rep(
        "T-CHAT2", "Chat Rep Two", username="chat.two",
        password_hash=password_hash,
    )
    db.add_rep(
        "T-CHAT3", "Chat Rep Three", username="chat.three",
        password_hash=password_hash,
    )
    connection = db.get_db_connection()
    try:
        rep_ids = [
            row["id"] for row in connection.execute(
                "SELECT id FROM sales_reps ORDER BY id"
            ).fetchall()
        ]
    finally:
        connection.close()
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "chat.admin"
    return client, *rep_ids


def _mobile_headers(client, username):
    response = client.post(
        "/api/mobile/login",
        json={"username": username, "password": "test-password-123"},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.get_json()['access_token']}"}


def test_chat_membership_is_private_and_retries_are_idempotent(chat_client):
    client, first_rep_id, second_rep_id, third_rep_id = chat_client
    anonymous = app.test_client()
    assert anonymous.get("/admin/chat").status_code == 302
    assert anonymous.get("/api/mobile/chat").status_code == 401

    created = client.post(
        "/admin/chat",
        data={"name": "Route team", "rep_ids": [str(first_rep_id)]},
        follow_redirects=False,
    )
    assert created.status_code == 302
    group_id = int(created.headers["Location"].rsplit("/", 1)[1])

    first_headers = _mobile_headers(client, "chat.one")
    second_headers = _mobile_headers(client, "chat.two")
    third_headers = _mobile_headers(client, "chat.three")
    assert len(client.get("/api/mobile/chat", headers=first_headers).get_json()["groups"]) == 1
    assert client.get("/api/mobile/chat", headers=second_headers).get_json()["groups"] == []

    message = {
        "client_message_id": str(uuid.uuid4()),
        "body": "Meeting at 8",
    }
    first = client.post(
        f"/api/mobile/chat/{group_id}", headers=first_headers, json=message
    )
    retry = client.post(
        f"/api/mobile/chat/{group_id}", headers=first_headers, json=message
    )
    assert first.status_code == 200
    assert retry.get_json()["already_sent"] is True
    denied = client.post(
        f"/api/mobile/chat/{group_id}",
        headers=second_headers,
        json={**message, "client_message_id": str(uuid.uuid4())},
    )
    assert denied.status_code == 403

    client.post(
        f"/admin/chat/{group_id}/members/add",
        data={"rep_id": str(second_rep_id)},
    )
    admin_reply = client.post(
        f"/admin/chat/{group_id}",
        data={"body": "Confirmed"},
        follow_redirects=True,
    )
    assert admin_reply.status_code == 200
    mobile_messages = client.get(
        f"/api/mobile/chat/{group_id}?after_id=0",
        headers=second_headers,
    )
    assert [row["body"] for row in mobile_messages.get_json()["messages"]] == [
        "Meeting at 8", "Confirmed"
    ]

    client.post(
        f"/admin/chat/{group_id}/members/{second_rep_id}/remove",
    )
    assert client.get(
        f"/api/mobile/chat/{group_id}", headers=second_headers
    ).status_code == 403
    assert client.get(
        f"/api/mobile/chat/{group_id}", headers=third_headers
    ).status_code == 403


def test_chat_group_requires_mobile_enabled_members(chat_client):
    client, _first_rep_id, _second_rep_id, _third_rep_id = chat_client
    db.add_rep("T-NOMOBILE", "No Mobile Rep")
    conn = db.get_db_connection()
    try:
        rep_id = conn.execute(
            "SELECT id FROM sales_reps WHERE code = 'T-NOMOBILE'"
        ).fetchone()["id"]
    finally:
        conn.close()
    with pytest.raises(ValueError, match="active mobile sign-in"):
        db.create_chat_group("Invalid group", [rep_id], actor="admin")
