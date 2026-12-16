import hashlib
import json
from typing import Optional
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from app.core.security import get_optional_user_payload
from app.services.telemetry_service import (
    get_cookie_config,
    record_cookie_consent,
    record_telemetry_event,
    validate_and_touch_session,
)

router = APIRouter(prefix="/analytics", tags=["Analytics"])


class VisitPayload(BaseModel):
    path: str = "/"
    visitor_id: Optional[str] = None
    referrer: Optional[str] = None
    page_title: Optional[str] = None
    event_type: str = "pageview"     # "pageview" | "heartbeat"
    user_active: bool = True         # false on passive idle heartbeat so 30m timeout still enforces cleanly


class CookieConsentPayload(BaseModel):
    choice: str                      # "reject" | "accept" | "accept_all"
    visitor_id: Optional[str] = None
    path: str = "/"


@router.get("/cookie-config")
async def read_public_cookie_config(request: Request, response: Response):
    """Return dynamic admin-controlled cookie consent widget settings with ETag."""
    cfg = get_cookie_config()
    etag = f'W/"{hashlib.sha1(json.dumps(cfg, sort_keys=True).encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return cfg


@router.post("/cookie-consent")
async def save_cookie_consent(
    req: CookieConsentPayload,
    request: Request,
    response: Response,
    user_payload: Optional[dict] = Depends(get_optional_user_payload),
):
    """
    Persist visitor's cookie choice (Reject / Accept / Accept All) and trace IP/Country/City/ISP
    regardless of which button was clicked.
    """
    active_user = user_payload
    if user_payload:
        ok, _ = validate_and_touch_session(user_payload, touch_activity=True)
        if not ok:
            active_user = None

    res = await record_cookie_consent(
        request=request,
        choice=req.choice,
        visitor_id=req.visitor_id,
        path=req.path or "/",
        user_payload=active_user,
    )
    response.set_cookie(
        key="desi_cookie_consent",
        value=res["choice"],
        max_age=60 * 60 * 24 * 180,
        samesite="lax",
        httponly=False,
    )
    return res


@router.post("/visit")
async def record_website_visit(
    req: VisitPayload,
    request: Request,
    user_payload: Optional[dict] = Depends(get_optional_user_payload),
):
    """
    Record a real website page visit or active Time-Online heartbeat.
    Returns session_valid so clients can immediately enforce 30-min idle / admin Force Logoff.
    """
    session_valid = True
    session_error: Optional[str] = None
    active_user = user_payload

    if user_payload:
        should_touch = (req.event_type != "heartbeat") or bool(req.user_active)
        session_valid, session_error = validate_and_touch_session(
            user_payload,
            touch_activity=should_touch,
        )
        if not session_valid:
            active_user = None

    stats = await record_telemetry_event(
        request=request,
        path=req.path or "/",
        visitor_id=req.visitor_id,
        referrer=req.referrer,
        page_title=req.page_title,
        event_type=req.event_type,
        user_payload=active_user,
        source="frontend",
        status_code=200,
    )
    return {
        "ok": True,
        "session_valid": session_valid,
        "session_error": session_error,
        **stats,
    }
