from typing import Optional
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from app.core.security import get_optional_user_payload
from app.services.telemetry_service import record_telemetry_event, validate_and_touch_session

router = APIRouter(prefix="/analytics", tags=["Analytics"])


class VisitPayload(BaseModel):
    path: str = "/"
    visitor_id: Optional[str] = None
    referrer: Optional[str] = None
    page_title: Optional[str] = None
    event_type: str = "pageview"     # "pageview" | "heartbeat"
    user_active: bool = True         # false on passive idle heartbeat so 30m timeout still enforces cleanly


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
