import base64
import hashlib
import hmac
import json
import logging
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
        self.collection_calls: int = 0

    def collection(self, name: str) -> FakeCollection:
        self.collection_calls += 1
        return FakeCollection(self.store)


def make_signature(body: bytes, secret: str = "test-secret") -> str:
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(mac).decode("ascii")


@pytest.fixture
def client(monkeypatch):
    fake_db = FakeFirestore()
    monkeypatch.setenv("LINE_CHANNEL_SECRET", "test-secret")
    monkeypatch.setenv("RELAY_API_TOKEN", "test-relay-token")
    monkeypatch.setenv("ALLOWED_SOURCE_IDS", "U12345")
    monkeypatch.setattr(main, "get_db", lambda: fake_db)
    return TestClient(main.app), fake_db


def test_health(client):
    c, _ = client
    res = c.get("/")
    assert res.status_code == 200
    assert res.text == "muse-line-relay is running"


def test_openapi_and_docs_are_disabled(client):
    c, _ = client
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert c.get(path).status_code == 404


def test_webhook_rejects_invalid_or_non_ascii_signature(client, monkeypatch):
    c, fake_db = client
    body = b'{"events":[]}'

    # Wrong signature
    assert c.post("/webhook", content=body, headers={"x-line-signature": "wrong"}).status_code == 401
    # Missing signature
    assert c.post("/webhook", content=body).status_code == 401
    # Non-ASCII header bytes (decoded as latin-1 by ASGI) and non-ASCII strings must return 401, not 500 TypeError
    assert c.post("/webhook", content=body, headers={"x-line-signature": b"\xff\xfe"}).status_code == 401
    assert main.verify_line_signature(body, "署名エラー", "test-secret") is False

    # Unset LINE_CHANNEL_SECRET must fail closed even with empty signature
    monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
    assert c.post("/webhook", content=body, headers={"x-line-signature": ""}).status_code == 401
    assert fake_db.collection_calls == 0


@pytest.mark.parametrize(
    "raw_body",
    [
        b"{invalid-json",
        b"[]",
        b'"just-a-string"',
        b'{"events": "not-a-list"}',
    ],
)
def test_webhook_rejects_malformed_or_non_object_json(client, raw_body):
    c, _ = client
    sig = make_signature(raw_body)
    res = c.post("/webhook", content=raw_body, headers={"x-line-signature": sig})
    assert res.status_code == 400


def test_webhook_accepts_empty_verification_event(client):
    c, fake_db = client
    body = b'{"destination":"Uxxx","events":[]}'
    sig = make_signature(body)
    res = c.post("/webhook", content=body, headers={"x-line-signature": sig})
    assert res.status_code == 200
    assert res.text == "OK"
    assert len(fake_db.store) == 0
    assert fake_db.collection_calls == 0


@pytest.mark.parametrize("empty_value", ["", "   ,  "])
def test_webhook_fails_closed_when_allowed_source_ids_empty(
    client, monkeypatch, caplog, empty_value
):
    c, fake_db = client
    monkeypatch.setenv("ALLOWED_SOURCE_IDS", empty_value)
    payload = {
        "events": [
            {
                "type": "message",
                "webhookEventId": "01JFAILCLOSED",
                "source": {"type": "user", "userId": "U12345"},
                "message": {"type": "text", "text": "should be dropped"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    sig = make_signature(body)
    with caplog.at_level(logging.INFO, logger="muse-line-relay"):
        res = c.post("/webhook", content=body, headers={"x-line-signature": sig})
    assert res.status_code == 200
    assert len(fake_db.store) == 0
    assert fake_db.collection_calls == 0
    assert any(
        r.levelno == logging.WARNING and "ALLOWED_SOURCE_IDS is empty" in r.getMessage()
        for r in caplog.records
    )
    assert "should be dropped" not in caplog.text


def test_webhook_stores_and_muse_polls_and_deletes(client):
    c, fake_db = client
    payload = {
        "events": [
            {
                "type": "message",
                "webhookEventId": "01JTESTEVENT001",
                "replyToken": "reply-token-123",
                "source": {"type": "user", "userId": "U12345"},
                "message": {"type": "text", "text": "こんにちは 1"},
            },
            {
                "type": "message",
                "webhookEventId": "01JTESTEVENT002",
                "replyToken": "reply-token-456",
                "source": {"type": "user", "userId": "U12345"},
                "message": {"type": "text", "text": "こんにちは 2"},
            },
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    sig = make_signature(body)

    # 1. LINE webhook stores both events in arrival order
    res = c.post("/webhook", content=body, headers={"x-line-signature": sig})
    assert res.status_code == 200
    assert set(fake_db.store.keys()) == {"01JTESTEVENT001", "01JTESTEVENT002"}

    # 2. Authorized poll respects ordering and limit query param
    auth = {"Authorization": "Bearer test-relay-token"}
    res_limited = c.get("/events?limit=1", headers=auth)
    assert res_limited.status_code == 200
    assert res_limited.json()["count"] == 1
    assert res_limited.json()["events"][0]["id"] == "01JTESTEVENT001"

    # Out-of-bounds limit is rejected by query validation
    assert c.get("/events?limit=101", headers=auth).status_code == 422

    # 3. Single delete removes only target event
    res = c.delete("/events/01JTESTEVENT001", headers=auth)
    assert res.status_code == 200
    assert set(fake_db.store.keys()) == {"01JTESTEVENT002"}


def test_webhook_redelivery_is_idempotent_and_sanitizes_unsafe_ids(client):
    c, fake_db = client
    payload = {
        "events": [
            {
                "type": "message",
                "webhookEventId": "01JREDELIVERY01",
                "source": {"type": "user", "userId": "U12345"},
                "message": {"type": "text", "text": "hello"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    sig = make_signature(body)

    # Duplicate delivery of the same webhookEventId overwrites rather than duplicating
    assert c.post("/webhook", content=body, headers={"x-line-signature": sig}).status_code == 200
    assert c.post("/webhook", content=body, headers={"x-line-signature": sig}).status_code == 200
    assert list(fake_db.store.keys()) == ["01JREDELIVERY01"]

    # Unsafe webhookEventId containing slashes falls back to generated UUID
    unsafe_payload = {
        "events": [
            {
                "type": "message",
                "webhookEventId": "../subcol/evil",
                "source": {"type": "user", "userId": "U12345"},
                "message": {"type": "text", "text": "path test"},
            }
        ]
    }
    unsafe_body = json.dumps(unsafe_payload).encode("utf-8")
    unsafe_sig = make_signature(unsafe_body)
    assert c.post("/webhook", content=unsafe_body, headers={"x-line-signature": unsafe_sig}).status_code == 200
    assert "../subcol/evil" not in fake_db.store
    assert len(fake_db.store) == 2


def test_ack_events_batch_delete_and_validation(client):
    c, fake_db = client
    auth = {"Authorization": "Bearer test-relay-token"}
    now_exp = datetime.now(timezone.utc) + timedelta(hours=1)
    for idx, ev_id in enumerate(("ev-1", "ev-2", "ev-3")):
        fake_db.store[ev_id] = {
            "event": {"type": "message"},
            "receivedAtMs": 1000 + idx,
            "expireAt": now_exp,
        }

    # Empty ack is a safe no-op
    res_empty = c.post("/events/ack", json={"ids": []}, headers=auth)
    assert res_empty.status_code == 200
    assert res_empty.json() == {"deleted": 0, "ids": []}
    assert len(fake_db.store) == 3

    # Batch ack deletes specified IDs and leaves ev-3 intact
    res = c.post("/events/ack", json={"ids": ["ev-1", "ev-2"]}, headers=auth)
    assert res.status_code == 200
    assert res.json() == {"deleted": 2, "ids": ["ev-1", "ev-2"]}
    assert list(fake_db.store.keys()) == ["ev-3"]

    # Unsafe IDs (e.g., slash traversal) and oversized batches (>100) return 422
    assert c.post("/events/ack", json={"ids": ["bad/path"]}, headers=auth).status_code == 422
    assert c.post("/events/ack", json={"ids": [f"id-{i}" for i in range(101)]}, headers=auth).status_code == 422


def test_auth_guards_across_all_event_endpoints(client, monkeypatch):
    c, _ = client
    bad_headers_list = [
        {},
        {"Authorization": "Basic dGVzdA=="},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": b"Bearer \xff\xfe"},
    ]
    for headers in bad_headers_list:
        assert c.get("/events", headers=headers).status_code == 401
        assert c.delete("/events/ev-1", headers=headers).status_code == 401
        assert c.post("/events/ack", json={"ids": ["ev-1"]}, headers=headers).status_code == 401

    # Invalid event_id format on DELETE is rejected
    valid_auth = {"Authorization": "Bearer test-relay-token"}
    assert c.delete("/events/invalid.id", headers=valid_auth).status_code == 422

    # Unset RELAY_API_TOKEN fails closed with 500
    monkeypatch.delenv("RELAY_API_TOKEN", raising=False)
    assert c.get("/events", headers=valid_auth).status_code == 500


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


def test_webhook_filters_by_allowed_source_ids(client, monkeypatch, caplog):
    c, fake_db = client
    monkeypatch.setenv("ALLOWED_SOURCE_IDS", "Uallowed, CallowedGroup , RallowedRoom")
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
                "webhookEventId": "ev-blocked-group",
                "source": {"type": "group", "groupId": "CotherGroup", "userId": "Uallowed"},
                "message": {"type": "text", "text": "unallowed group even if user is allowed"},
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
            {
                "type": "message",
                "webhookEventId": "ev-allowed-room",
                "source": {"type": "room", "roomId": "RallowedRoom", "userId": "Ufamily"},
                "message": {"type": "text", "text": "room msg"},
            },
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    sig = make_signature(body)
    with caplog.at_level(logging.INFO, logger="muse-line-relay"):
        res = c.post("/webhook", content=body, headers={"x-line-signature": sig})
    assert res.status_code == 200
    assert set(fake_db.store.keys()) == {
        "ev-allowed-user",
        "ev-allowed-group",
        "ev-allowed-room",
    }

    # Dropped unallowed sources emit WARNING with source_type/source_id for audit & groupId discovery
    warning_messages = [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    assert any("source_type=user, source_id=Ustranger" in m for m in warning_messages)
    assert any("source_type=group, source_id=CotherGroup" in m for m in warning_messages)

    # Allowed sources and message bodies must never be logged in production
    for secret_text in (
        "source_id=Uallowed",
        "source_id=CallowedGroup",
        "source_id=RallowedRoom",
        "ignore me",
        "unallowed group even if user is allowed",
        "hello",
        "group msg",
        "room msg",
    ):
        assert secret_text not in caplog.text
