import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import main


class FakeDocSnapshot:
    def __init__(self, doc_id: str, data: dict):
        self.id = doc_id
        self._data = data

    def to_dict(self) -> dict:
        return self._data


class FakeDocRef:
    def __init__(self, store: dict, doc_id: str):
        self._store = store
        self._doc_id = doc_id

    def set(self, data: dict) -> None:
        self._store[self._doc_id] = data

    def delete(self) -> None:
        self._store.pop(self._doc_id, None)


class FakeQuery:
    def __init__(self, store: dict, field: str, limit_n: int = 50):
        self._store = store
        self._field = field
        self._limit = limit_n

    def limit(self, n: int) -> "FakeQuery":
        return FakeQuery(self._store, self._field, n)

    def stream(self):
        items = sorted(
            self._store.items(),
            key=lambda kv: kv[1].get(self._field, 0),
        )[: self._limit]
        return [FakeDocSnapshot(k, v) for k, v in items]


class FakeCollection:
    def __init__(self, store: dict):
        self._store = store

    def document(self, doc_id: str) -> FakeDocRef:
        return FakeDocRef(self._store, doc_id)

    def order_by(self, field: str, direction=None) -> FakeQuery:
        return FakeQuery(self._store, field)


class FakeFirestore:
    def __init__(self):
        self.store: dict[str, dict] = {}

    def collection(self, name: str) -> FakeCollection:
        return FakeCollection(self.store)


def make_signature(body: bytes, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(mac).decode("ascii")


@pytest.fixture
def client(monkeypatch):
    fake_db = FakeFirestore()
    monkeypatch.setenv("LINE_CHANNEL_SECRET", "test-secret")
    monkeypatch.setenv("RELAY_API_TOKEN", "test-relay-token")
    monkeypatch.setattr(main, "get_db", lambda: fake_db)
    return TestClient(main.app), fake_db


def test_health(client):
    c, _ = client
    res = c.get("/")
    assert res.status_code == 200
    assert res.text == "muse-line-relay is running"


def test_webhook_rejects_invalid_signature(client):
    c, _ = client
    res = c.post(
        "/webhook",
        content=b'{"events":[]}',
        headers={"x-line-signature": "wrong"},
    )
    assert res.status_code == 401


def test_webhook_accepts_empty_verification_event(client):
    c, fake_db = client
    body = b'{"destination":"Uxxx","events":[]}'
    sig = make_signature(body, "test-secret")
    res = c.post("/webhook", content=body, headers={"x-line-signature": sig})
    assert res.status_code == 200
    assert res.text == "OK"
    assert len(fake_db.store) == 0


def test_webhook_stores_and_muse_polls_and_deletes(client):
    c, fake_db = client
    payload = {
        "events": [
            {
                "type": "message",
                "webhookEventId": "01JTESTEVENT001",
                "replyToken": "reply-token-123",
                "source": {"type": "user", "userId": "U12345"},
                "message": {"type": "text", "text": "こんにちは"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    sig = make_signature(body, "test-secret")

    # 1. LINE webhook
    res = c.post("/webhook", content=body, headers={"x-line-signature": sig})
    assert res.status_code == 200
    assert "01JTESTEVENT001" in fake_db.store

    # 2. Unauthorized poll fails
    res = c.get("/events")
    assert res.status_code == 401

    # 3. Authorized poll returns stored event
    auth = {"Authorization": "Bearer test-relay-token"}
    res = c.get("/events", headers=auth)
    assert res.status_code == 200
    data = res.json()
    assert data["count"] == 1
    assert data["events"][0]["id"] == "01JTESTEVENT001"
    assert data["events"][0]["event"]["message"]["text"] == "こんにちは"

    # 4. Delete event
    res = c.delete("/events/01JTESTEVENT001", headers=auth)
    assert res.status_code == 200
    assert len(fake_db.store) == 0


def test_expired_events_are_skipped(client):
    c, fake_db = client
    fake_db.store["old-1"] = {
        "event": {"type": "message"},
        "receivedAtMs": 1000,
        "expireAt": datetime.now(timezone.utc) - timedelta(minutes=1),
    }
    auth = {"Authorization": "Bearer test-relay-token"}
    res = c.get("/events", headers=auth)
    assert res.status_code == 200
    assert res.json()["count"] == 0


def test_webhook_filters_by_allowed_source_ids(client, monkeypatch):
    c, fake_db = client
    monkeypatch.setenv("ALLOWED_SOURCE_IDS", "Uallowed,CallowedGroup")
    payload = {
        "events": [
            {
                "type": "message",
                "webhookEventId": "ev-blocked-user",
                "source": {"type": "user", "userId": "Ustranger"},
                "message": {"type": "text", "text": "ignore me"},
            },
            {
                "type": "message",
                "webhookEventId": "ev-allowed-user",
                "source": {"type": "user", "userId": "Uallowed"},
                "message": {"type": "text", "text": "hello"},
            },
            {
                "type": "message",
                "webhookEventId": "ev-allowed-group",
                "source": {"type": "group", "groupId": "CallowedGroup", "userId": "Ufamily"},
                "message": {"type": "text", "text": "group msg"},
            },
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    sig = make_signature(body, "test-secret")
    res = c.post("/webhook", content=body, headers={"x-line-signature": sig})
    assert res.status_code == 200
    assert "ev-blocked-user" not in fake_db.store
    assert "ev-allowed-user" in fake_db.store
    assert "ev-allowed-group" in fake_db.store
