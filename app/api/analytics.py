"""
Public analytics ingestion API — receives batched storefront events via fetch or sendBeacon.
"""
import json
import logging
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.middleware.auth import get_optional_user
from app.services.analytics_service import analytics_service

logger = logging.getLogger("tiana-bff.analytics")

router = APIRouter(prefix="/analytics", tags=["analytics"])

MAX_BATCH_SIZE = 50


class AnalyticsEventIn(BaseModel):
    event_id: Optional[str] = None
    event_name: str = Field(..., min_length=1, max_length=80)
    event_type: str = Field(default="track", max_length=32)
    session_id: str = Field(..., min_length=1, max_length=96)
    anonymous_id: str = Field(..., min_length=1, max_length=96)
    user_id: Optional[str] = None
    path: Optional[str] = "/"
    title: Optional[str] = ""
    properties: Dict[str, Any] = Field(default_factory=dict)
    context: Dict[str, Any] = Field(default_factory=dict)
    timestamp: Optional[str] = None


class AnalyticsBatchIn(BaseModel):
    events: List[AnalyticsEventIn] = Field(..., max_length=MAX_BATCH_SIZE)


@router.post("/events", status_code=status.HTTP_202_ACCEPTED)
async def ingest_analytics_events(
    request: Request,
    optional_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Ingest a batch of analytics events.
    Accepts application/json as well as text/plain (used by navigator.sendBeacon).
    """
    try:
        raw_body = await request.body()
        if not raw_body:
            return {"accepted": 0}
        if len(raw_body) > 256_000:
            raise HTTPException(status_code=413, detail="Payload too large")
        payload = json.loads(raw_body.decode("utf-8"))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid analytics JSON payload")

    # Normalize single event or batch
    if isinstance(payload, dict) and "events" in payload:
        raw_events = payload.get("events") or []
    elif isinstance(payload, dict) and "event_name" in payload:
        raw_events = [payload]
    elif isinstance(payload, list):
        raw_events = payload
    else:
        raise HTTPException(status_code=400, detail="Expected { events: [...] }")

    if not isinstance(raw_events, list) or len(raw_events) > MAX_BATCH_SIZE:
        raise HTTPException(status_code=400, detail=f"Batch must contain at most {MAX_BATCH_SIZE} events")

    validated_events: List[Dict[str, Any]] = []
    auth_user_id = str(optional_user.get("sub")) if optional_user and optional_user.get("sub") else None

    for item in raw_events:
        try:
            ev = AnalyticsEventIn.model_validate(item)
            d = ev.model_dump()
            if auth_user_id and not d.get("user_id"):
                d["user_id"] = auth_user_id
            d["source"] = "client"
            validated_events.append(d)
        except Exception:
            continue

    if not validated_events:
        return {"accepted": 0}

    ua = request.headers.get("user-agent", "")
    forwarded_for = request.headers.get("x-forwarded-for", "")
    client_ip = forwarded_for.split(",")[0].strip() if forwarded_for else (request.client.host if request.client else "")

    accepted = await analytics_service.ingest_events(
        validated_events,
        user_agent=ua,
        client_ip=client_ip,
    )
    return {"accepted": accepted}
