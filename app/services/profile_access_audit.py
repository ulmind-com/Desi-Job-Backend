"""Record profile access without storing contact details."""
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from app.core.database import db_manager
from app.services.seed_service import store


def credit_lots(quota):
    """Reconcile credit balances, keeping unknown legacy credits explicitly unknown."""
    balance = max(0, int(quota.get("credits_remaining") or 0))
    lots = quota.setdefault("credit_lots", [])
    known = sum(max(0, int(l.get("remaining") or 0)) for l in lots)
    if known < balance:
        lots.append({"source": "free" if quota.get("credit_lots_initialized") else "legacy",
                     "remaining": balance - known})
    quota["credit_lots_initialized"] = True
    return lots


def consume_credit(quota):
    for lot in credit_lots(quota):
        if int(lot.get("remaining") or 0) > 0:
            lot["remaining"] -= 1
            return {"source": lot.get("source", "legacy"), "payment_id": lot.get("payment_id")}
    return {"source": "legacy", "payment_id": None}


async def record_access(viewer_id, target_id, event, source, payment_id=None):
    if not viewer_id or viewer_id == target_id:
        return
    viewer = store.users.get(viewer_id) or {}
    target = store.users.get(target_id) or {}
    row = {
        "_id": uuid4().hex, "timestamp": datetime.now(timezone.utc).isoformat(),
        "viewer_id": viewer_id, "target_id": target_id, "event": event,
        "source": source, "payment_id": payment_id,
        "viewer_name": viewer.get("name") or "Member", "viewer_role": viewer.get("role") or "",
        "target_name": target.get("name") or "Member", "target_role": target.get("role") or "",
    }
    if db_manager.is_connected and db_manager.db is not None:
        try:
            await db_manager.db.profile_access_events.insert_one(row)
            return
        except Exception as exc:
            raise HTTPException(503, "Profile access history is temporarily unavailable.") from exc
    store.profile_access_events.append(row)
    store.save_state(immediate=False, scope="core")


def access_source(viewer_id, target_id, free_visible=False, admin=False, applicant=False):
    if admin:
        return "admin", None
    if free_visible or applicant:
        return "free", None
    viewer = store.users.get(viewer_id) or {}
    grant = ((viewer.get("candidate_quota") or {}).get("access_grants") or {}).get(target_id)
    if isinstance(grant, dict):
        return grant.get("source", "legacy"), grant.get("payment_id")
    return "legacy", None
