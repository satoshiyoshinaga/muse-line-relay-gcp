import base64
import hashlib
import hmac
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from google.cloud import firestore
from pydantic import BaseModel

app = FastAPI(title="muse-line-relay")

COLLECTION_NAME = os.environ.get("FIRESTORE_COLLECTION", "muse_line_events")
EVENT_TTL_HOURS = int(os.environ.get("EVENT_TTL_HOURS", "24"))

_db: Optional[firestore.Client] = None


def get_db() -> firestore.Client:
    global _db
    if _db is None:
        _db = firestore.Client()
    return _db


def verify_line_signature(body: bytes, signature: str, secret: str) -> bool:
    if not signature or not secret:
        return False
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(mac).decode("ascii")
    return hmac.compare_digest(expected, signature)


def verify_relay_token(authorization: Optional[str]) -> None:
    expected = os.environ.get("RELAY_API_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=500, detail="RELAY_API_TOKEN is not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization[len("Bearer ") :].strip()
    if not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def parse_allowed_source_ids() -> set[str]:
    raw = os.environ.get("ALLOWED_SOURCE_IDS", "")
    return {item.strip() for item in raw.split(",") if item.strip()}


def is_allowed_source(ev: dict[str, Any], allowed_ids: set[str]) -> bool:
    if not allowed_ids:
        return True
    source = ev.get("source") or {}
    source_type = source.get("type")
    if source_type == "group":
        return source.get("groupId") in allowed_ids
    if source_type == "room":
        return source.get("roomId") in allowed_ids
    return source.get("userId") in allowed_ids


class AckRequest(BaseModel):
    ids: List[str]


@app.get("/", response_class=PlainTextResponse)
async def health() -> str:
    return "muse-line-relay is running"


@app.post("/webhook", response_class=PlainTextResponse)
async def line_webhook(
    request: Request,
    x_line_signature: str = Header(default="", alias="x-line-signature"),
) -> str:
    secret = os.environ.get("LINE_CHANNEL_SECRET", "")
    body = await request.body()

    if not verify_line_signature(body, x_line_signature, secret):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload: dict[str, Any] = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Bad JSON")

    events = payload.get("events") or []
    if not events:
        return "OK"

    db = get_db()
    col = db.collection(COLLECTION_NAME)
    allowed_ids = parse_allowed_source_ids()
    now = datetime.now(timezone.utc)
    now_ms = int(time.time() * 1000)
    expire_at = now + timedelta(hours=EVENT_TTL_HOURS)

    for ev in events:
        if not is_allowed_source(ev, allowed_ids):
            continue
        doc_id = str(ev.get("webhookEventId") or uuid.uuid4())
        col.document(doc_id).set(
            {
                "event": ev,
                "receivedAt": now,
                "receivedAtMs": now_ms,
                "expireAt": expire_at,
            }
        )

    return "OK"


@app.get("/events")
async def list_events(
    limit: int = Query(default=50, ge=1, le=100),
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    verify_relay_token(authorization)
    db = get_db()
    col = db.collection(COLLECTION_NAME)
    now = datetime.now(timezone.utc)

    docs = (
        col.order_by("receivedAtMs", direction=firestore.Query.ASCENDING)
        .limit(limit)
        .stream()
    )

    items = []
    for doc in docs:
        data = doc.to_dict() or {}
        expire_at = data.get("expireAt")
        if isinstance(expire_at, datetime) and expire_at < now:
            continue
        items.append(
            {
                "id": doc.id,
                "receivedAtMs": data.get("receivedAtMs"),
                "event": data.get("event"),
            }
        )

    return {"count": len(items), "events": items}


@app.delete("/events/{event_id}")
async def delete_event(
    event_id: str,
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    verify_relay_token(authorization)
    db = get_db()
    db.collection(COLLECTION_NAME).document(event_id).delete()
    return {"deleted": True, "id": event_id}


@app.post("/events/ack")
async def ack_events(
    req: AckRequest,
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    verify_relay_token(authorization)
    db = get_db()
    col = db.collection(COLLECTION_NAME)
    for event_id in req.ids:
        col.document(event_id).delete()
    return {"deleted": len(req.ids), "ids": req.ids}
