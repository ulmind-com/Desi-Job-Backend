"""Per-sender message allowances and verified conversation unlocks."""
from datetime import datetime, timezone

from fastapi import HTTPException
from app.services.seed_service import store


def message_access(conv: dict, user_id: str) -> dict:
    from app.services.quota_service import get_monetization_config
    cfg = get_monetization_config()
    limit = max(1, int(cfg.get("chat_free_message_limit", 4)))
    role = (store.users.get(user_id) or {}).get("role")
    sent = sum(1 for m in store.chat_messages.get(conv["id"], []) if m.get("sender_id") == user_id)
    unlocked = role in ("admin", "super_admin") or user_id in (conv.get("message_unlocked_by") or {})
    return {
        "free_limit": limit, "sent_count": sent, "remaining": max(0, limit - sent),
        "unlocked": unlocked, "is_locked": not unlocked and sent >= limit,
        "paid_unlock_enabled": bool(cfg["chat_paid_unlock_enabled"]),
        "unlock_price_usd": cfg["chat_unlock_price_usd"],
    }


def require_conversation_member(conv_id: str, user_id: str) -> dict:
    conv = store.conversations.get(conv_id)
    if not conv or user_id not in (conv.get("participants") or []) or user_id not in store.users:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


def record_message_checkout(conv_id: str, user_id: str, session_id: str, amount_cents: int) -> None:
    conv = require_conversation_member(conv_id, user_id)
    conv.setdefault("message_checkout_sessions", {})[session_id] = {
        "user_id": user_id, "amount_cents": amount_cents, "status": "pending"
    }
    store.save_state(immediate=True)


def credit_message_checkout(conv_id: str, user_id: str, session_id: str, amount_cents: int) -> bool:
    conv = require_conversation_member(conv_id, user_id)
    record = (conv.get("message_checkout_sessions") or {}).get(session_id)
    if not record or record.get("user_id") != user_id or amount_cents < int(record["amount_cents"]):
        raise HTTPException(status_code=400, detail="Invalid conversation unlock payment")
    if record.get("status") == "credited":
        return False
    record["status"] = "credited"
    conv.setdefault("message_unlocked_by", {})[user_id] = datetime.now(timezone.utc).isoformat()
    store.save_state(immediate=True)
    return True
