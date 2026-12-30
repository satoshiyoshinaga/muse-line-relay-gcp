import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

from fastapi import FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse
from google.cloud import firestore
from pydantic import BaseModel, Field, field_validator

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("muse-line-relay")
logger.setLevel(logging.INFO)

# Disable public Swagger/OpenAPI endpoints on unauthenticated Cloud Run
app = FastAPI(
    title="muse-line-relay",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

COLLECTION_NAME = os.environ.get("FIRESTORE_COLLECTION", "muse_line_events")
EVENT_TTL_HOURS = int(os.environ.get("EVENT_TTL_HOURS", "24"))
VALID_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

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
    expected = base64.b64encode(mac)
    return hmac.compare_digest(expected, signature.encode("utf-8"))


def verify_relay_token(authorization: Optional[str]) -> None:
    expected = os.environ.get("RELAY_API_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=500, detail="RELAY_API_TOKEN is not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization[len("Bearer ") :].strip()
    if not token or not hmac.compare_digest(
        token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


def parse_allowed_source_ids() -> set[str]:
    raw = os.environ.get("ALLOWED_SOURCE_IDS", "")
    return {item.strip() for item in raw.split(",") if item.strip()}


def extract_source_info(ev: dict[str, Any]) -> tuple[str, str]:
    source = ev.get("source")
    if not isinstance(source, dict):
        return ("unknown", "")
    source_type = str(source.get("type") or "user")
    if source_type == "group":
        raw_id = source.get("groupId")
    elif source_type == "room":
        raw_id = source.get("roomId")
    else:
        raw_id = source.get("userId")
    safe_type = source_type[:16].replace("\n", "").replace("\r", "")
    safe_id = str(raw_id or "")[:64].replace("\n", "").replace("\r", "")
    return (safe_type, safe_id)


def is_allowed_source(ev: dict[str, Any], allowed_ids: set[str]) -> bool:
    source_type, source_id = extract_source_info(ev)
    if not allowed_ids:
        logger.warning(
            "ALLOWED_SOURCE_IDS is empty; dropping event (source_type=%s, source_id=%s)",
            source_type,
            source_id,
        )
        return False
    if not source_id or source_id not in allowed_ids:
        logger.info(
            "Dropping event from unallowed source (source_type=%s, source_id=%s)",
            source_type,
            source_id,
        )
        return False
    return True


def resolve_doc_id(ev: dict[str, Any]) -> str:
    raw_id = ev.get("webhookEventId")
    if isinstance(raw_id, str) and VALID_EVENT_ID_RE.match(raw_id):
        return raw_id
    return str(uuid.uuid4())


def _store_events(
    events: List[dict[str, Any]],
    now: datetime,
    now_ms: int,
    expire_at: datetime,
) -> None:
    db = get_db()
    col = db.collection(COLLECTION_NAME)
    for idx, ev in enumerate(events):
        doc_id = resolve_doc_id(ev)
        col.document(doc_id).set(
            {
                "event": ev,
                "receivedAt": now,
                "receivedAtMs": now_ms + idx,
                "expireAt": expire_at,
            }
        )


class AckRequest(BaseModel):
    ids: List[str] = Field(default_factory=list, max_length=100)

    @field_validator("ids")
    @classmethod
    def validate_ids(cls, ids: List[str]) -> List[str]:
        for item in ids:
            if not VALID_EVENT_ID_RE.match(item):
                raise ValueError(f"Invalid event id: {item!r}")
        return ids


@app.get("/", response_class=PlainTextResponse)
def health() -> str:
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
        payload = json.loads(body)
    except Exception:
        raise HTTPException(status_code=400, detail="Bad JSON")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Bad JSON")

    events = payload.get("events")
    if events is None:
        return "OK"
    if not isinstance(events, list):
        raise HTTPException(status_code=400, detail="Bad events payload")
    if not events:
        return "OK"

    allowed_ids = parse_allowed_source_ids()
    allowed_events = [
        ev for ev in events if isinstance(ev, dict) and is_allowed_source(ev, allowed_ids)
    ]
    if not allowed_events:
        return "OK"

    now = datetime.now(timezone.utc)
    now_ms = int(time.time() * 1000)
    expire_at = now + timedelta(hours=EVENT_TTL_HOURS)

    await run_in_threadpool(_store_events, allowed_events, now, now_ms, expire_at)
    return "OK"


@app.get("/events")
def list_events(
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
def delete_event(
    event_id: str = Path(..., pattern=r"^[A-Za-z0-9_-]{1,128}$"),
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    verify_relay_token(authorization)
    db = get_db()
    db.collection(COLLECTION_NAME).document(event_id).delete()
    return {"deleted": True, "id": event_id}


@app.post("/events/ack")
def ack_events(
    req: AckRequest,
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    verify_relay_token(authorization)
    if not req.ids:
        return {"deleted": 0, "ids": []}
    db = get_db()
    col = db.collection(COLLECTION_NAME)
    for event_id in req.ids:
        col.document(event_id).delete()
    return {"deleted": len(req.ids), "ids": req.ids}
