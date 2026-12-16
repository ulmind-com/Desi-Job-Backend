from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from app.core.config import settings
from app.services.seed_service import store


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def ensure_quota_record(user: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure a user dict has a valid persistent job_quota structure."""
    q = user.get("job_quota")
    if not isinstance(q, dict):
        q = {
            "unlocked_job_ids": [],
            "credits_remaining": settings.JOB_VIEW_BATCH_LIMIT,
            "max_unlocked_page": 1,
            "cooldown_until": None,
            "total_paid_unlocks": 0,
            "stripe_sessions": {},
        }
        user["job_quota"] = q
    else:
        q.setdefault("unlocked_job_ids", [])
        if q.get("credits_remaining") is None:
            q["credits_remaining"] = settings.JOB_VIEW_BATCH_LIMIT
        if q.get("max_unlocked_page") is None:
            q["max_unlocked_page"] = 1
        q.setdefault("cooldown_until", None)
        q.setdefault("total_paid_unlocks", 0)
        if not isinstance(q.get("stripe_sessions"), dict):
            q["stripe_sessions"] = {}
    return q


def _refresh_cooldown_if_expired(q: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Reset credits to full batch size and unlock +1 search page once the 24h cooldown expires."""
    now = now or datetime.now(timezone.utc)
    cooldown_dt = _parse_iso(q.get("cooldown_until"))
    if cooldown_dt is not None and now >= cooldown_dt:
        if int(q.get("credits_remaining", 0)) <= 0:
            q["credits_remaining"] = settings.JOB_VIEW_BATCH_LIMIT
        q["max_unlocked_page"] = int(q.get("max_unlocked_page", 1)) + 1
        q["cooldown_until"] = None
        return True
    return False


def build_quota_payload(user: Dict[str, Any]) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    q = ensure_quota_record(user)
    if _refresh_cooldown_if_expired(q, now):
        store.save_state(immediate=False, scope="core")

    cooldown_dt = _parse_iso(q.get("cooldown_until"))
    seconds_remaining = 0
    if cooldown_dt is not None and cooldown_dt > now:
        seconds_remaining = max(0, int((cooldown_dt - now).total_seconds()))

    credits_remaining = max(0, int(q.get("credits_remaining", 0)))
    is_locked = seconds_remaining > 0 and credits_remaining <= 0

    return {
        "credits_remaining": credits_remaining,
        "batch_size": settings.JOB_VIEW_BATCH_LIMIT,
        "max_unlocked_page": max(1, int(q.get("max_unlocked_page", 1))),
        "unlocked_count": len(q["unlocked_job_ids"]),
        "unlocked_job_ids": list(q["unlocked_job_ids"]),
        "cooldown_until": q.get("cooldown_until"),
        "seconds_remaining": seconds_remaining,
        "is_locked": is_locked,
        "page_locked": seconds_remaining > 0,
        "unlock_price_usd": round(settings.STRIPE_PRICE_USD_CENTS / 100, 2),
        "total_paid_unlocks": int(q.get("total_paid_unlocks", 0)),
        "stripe_configured": bool((settings.STRIPE_SECRET_KEY or "").strip().startswith("sk_")),
    }


def get_quota_status(user_id: str) -> Dict[str, Any]:
    user = store.users.get(user_id)
    if not user:
        return {
            "credits_remaining": settings.JOB_VIEW_BATCH_LIMIT,
            "batch_size": settings.JOB_VIEW_BATCH_LIMIT,
            "max_unlocked_page": 1,
            "unlocked_count": 0,
            "unlocked_job_ids": [],
            "cooldown_until": None,
            "seconds_remaining": 0,
            "is_locked": False,
            "page_locked": False,
            "unlock_price_usd": round(settings.STRIPE_PRICE_USD_CENTS / 100, 2),
            "total_paid_unlocks": 0,
            "stripe_configured": bool((settings.STRIPE_SECRET_KEY or "").strip().startswith("sk_")),
        }
    return build_quota_payload(user)


def access_job_for_user(
    user_id: str,
    job_id: str,
    user_role: str,
    job: Dict[str, Any],
) -> Tuple[bool, bool, Dict[str, Any]]:
    """
    Attempt to unlock/view full details for a job.
    Previously unlocked jobs are ALWAYS allowed without consuming credits.
    Returns (allowed, already_unlocked, quota_payload).
    """
    user = store.users.get(user_id)
    if not user:
        return False, False, get_quota_status(user_id)

    # Super-admins and the employer who posted the job are exempt from quota on that listing
    if user_role in ("admin", "super_admin") or job.get("employer_id") == user_id:
        return True, True, build_quota_payload(user)

    now = datetime.now(timezone.utc)
    q = ensure_quota_record(user)

    # Rule: Previously unlocked jobs remain accessible forever at no cost
    if job_id in q["unlocked_job_ids"]:
        return True, True, build_quota_payload(user)

    changed = _refresh_cooldown_if_expired(q, now)
    credits = max(0, int(q.get("credits_remaining", 0)))

    if credits > 0:
        q["unlocked_job_ids"].append(job_id)
        credits -= 1
        q["credits_remaining"] = credits
        if credits == 0 and not q.get("cooldown_until"):
            q["cooldown_until"] = (
                now + timedelta(hours=settings.JOB_VIEW_COOLDOWN_HOURS)
            ).isoformat()

        job["views_count"] = int(job.get("views_count", 0)) + 1
        store.save_state(immediate=False, scope="core")
        return True, False, build_quota_payload(user)

    if changed:
        store.save_state(immediate=False, scope="core")
    return False, False, build_quota_payload(user)


def check_or_unlock_page(user_id: str, page: int, user_role: str = "job_seeker") -> Tuple[bool, Dict[str, Any]]:
    """
    Verify if user can browse search results page `page` (10 jobs per page).
    Page 1 (first 10 jobs) and all previously unlocked pages stay accessible.
    Requesting Next page beyond `max_unlocked_page` enforces the 24h wait or $10 unlock gate.
    """
    user = store.users.get(user_id)
    if not user:
        return False, get_quota_status(user_id)
    if user_role in ("admin", "super_admin") or page <= 1:
        return True, build_quota_payload(user)

    now = datetime.now(timezone.utc)
    q = ensure_quota_record(user)
    changed = _refresh_cooldown_if_expired(q, now)
    max_page = max(1, int(q.get("max_unlocked_page", 1)))

    if page <= max_page:
        if changed:
            store.save_state(immediate=False, scope="core")
        return True, build_quota_payload(user)

    # Start 24-hour cooldown timer if not already running
    if not q.get("cooldown_until"):
        q["cooldown_until"] = (
            now + timedelta(hours=settings.JOB_VIEW_COOLDOWN_HOURS)
        ).isoformat()
        changed = True

    if changed:
        store.save_state(immediate=False, scope="core")
    return False, build_quota_payload(user)


def record_pending_stripe_session(user_id: str, session_id: str, pending_job_id: Optional[str] = None) -> None:
    user = store.users.get(user_id)
    if not user:
        return
    q = ensure_quota_record(user)
    q["stripe_sessions"][session_id] = {
        "status": "pending",
        "pending_job_id": pending_job_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    store.save_state(immediate=True, scope="core")


def grant_paid_batch(
    user_id: str,
    session_id: str,
    amount_cents: int = 1000,
) -> Tuple[bool, Dict[str, Any]]:
    """
    Idempotently grant +10 job views and clear 24h cooldown after Stripe confirms payment.
    Returns (newly_credited, quota_payload).
    """
    user = store.users.get(user_id)
    if not user:
        return False, get_quota_status(user_id)

    q = ensure_quota_record(user)
    existing = q["stripe_sessions"].get(session_id)
    if isinstance(existing, dict) and existing.get("status") == "credited":
        return False, build_quota_payload(user)

    q["credits_remaining"] = max(0, int(q.get("credits_remaining", 0))) + settings.JOB_VIEW_BATCH_LIMIT
    q["max_unlocked_page"] = max(1, int(q.get("max_unlocked_page", 1))) + 1
    q["cooldown_until"] = None
    q["total_paid_unlocks"] = int(q.get("total_paid_unlocks", 0)) + 1
    q["stripe_sessions"][session_id] = {
        "status": "credited",
        "amount_cents": amount_cents,
        "credited_at": datetime.now(timezone.utc).isoformat(),
    }
    store.save_state(immediate=True, scope="core")
    return True, build_quota_payload(user)
