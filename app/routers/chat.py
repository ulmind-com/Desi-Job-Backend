import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set
from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from app.core.media import slim_media_ref
from app.core.pagination import paginate_items
from app.core.security import decode_access_token, require_admin, require_auth
from app.services.email_service import _simple_html, trigger_email_background
from app.services.quota_service import (
    access_chat_partner_for_user,
    access_job_for_user,
    can_access_chat_partner,
    get_chat_quota_status,
)
from app.services.seed_service import store
from app.services.chat_message_access import message_access

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["Chat"])


class StartConversationRequest(BaseModel):
    job_id: Optional[str] = None
    recipient_id: Optional[str] = None


class SendMessageRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)


class ChatConnectionManager:
    def __init__(self) -> None:
        self.active: Dict[str, Set[WebSocket]] = {}
        self.admin_monitors: Set[WebSocket] = set()

    async def connect(self, user_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active.setdefault(user_id, set()).add(websocket)

    def disconnect(self, user_id: str, websocket: WebSocket) -> None:
        conns = self.active.get(user_id)
        if not conns:
            return
        conns.discard(websocket)
        if not conns:
            self.active.pop(user_id, None)

    async def connect_admin(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.admin_monitors.add(websocket)

    def disconnect_admin(self, websocket: WebSocket) -> None:
        self.admin_monitors.discard(websocket)

    def has_active_connection(self, user_id: str) -> bool:
        return bool(self.active.get(user_id))

    async def close_user(self, user_id: str) -> None:
        for websocket in list(self.active.get(user_id) or []):
            try:
                await websocket.close(code=4401)
            except Exception:
                pass
            self.disconnect(user_id, websocket)

    async def send_to_user(self, user_id: str, payload: Dict[str, Any]) -> None:
        conns = list(self.active.get(user_id) or [])
        if not conns:
            return
        dead: List[WebSocket] = []
        raw = json.dumps(payload, default=str)
        for ws in conns:
            try:
                await ws.send_text(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(user_id, ws)

    async def broadcast_to_admins(self, payload: Dict[str, Any]) -> None:
        conns = list(self.admin_monitors)
        if not conns:
            return
        dead: List[WebSocket] = []
        raw = json.dumps(payload, default=str)
        for ws in conns:
            try:
                await ws.send_text(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect_admin(ws)


manager = ChatConnectionManager()


def _serialize_participant(uid: str, job: Optional[Dict[str, Any]], unread_map: Dict[str, Any]) -> Dict[str, Any]:
    u = store.users.get(uid, {})
    call_phone = (
        (job.get("contact_phone") if job else None)
        if job and job.get("employer_id") == uid
        else None
    ) or u.get("phone") or ""
    return {
        "id": uid,
        "name": u.get("name") or "User",
        "email": u.get("email") or "",
        "role": u.get("role") or "job_seeker",
        "avatar_url": slim_media_ref(u.get("avatar_url")),
        "location": u.get("location") or "",
        "phone": call_phone,
        "online": manager.has_active_connection(uid),
        "unread_count": int(unread_map.get(uid, 0)),
    }


def _serialize_admin_conversation(conv: Dict[str, Any]) -> Dict[str, Any]:
    participants = conv.get("participants") or []
    job = store.jobs.get(conv.get("job_id") or "")
    unread_map = conv.get("unread") or {}
    serialized_participants = [
        _serialize_participant(str(pid), job, unread_map) for pid in participants
    ]
    # Order candidate first, employer second when both are present
    serialized_participants.sort(key=lambda p: 1 if p.get("role") == "employer" else 0)
    msgs = store.chat_messages.get(conv["id"], [])
    return {
        "id": conv["id"],
        "job_id": conv.get("job_id"),
        "job_title": (job.get("title") if job else None) or conv.get("job_title") or "Direct Chat",
        "company": (job.get("company") if job else None) or (job.get("company_name") if job else None) or conv.get("company") or "",
        "job_location": (job.get("location") if job else None) or "",
        "participants": serialized_participants,
        "message_count": len(msgs),
        "last_message": conv.get("last_message") or "",
        "last_message_at": conv.get("last_message_at") or conv.get("created_at"),
        "created_at": conv.get("created_at"),
    }


def _enrich_message_for_admin(msg: Dict[str, Any]) -> Dict[str, Any]:
    sender = store.users.get(msg.get("sender_id") or "", {})
    return {
        **msg,
        "sender_role": msg.get("sender_role") or sender.get("role") or "job_seeker",
        "sender_location": sender.get("location") or "",
        "sender_email": sender.get("email") or "",
    }


def _conversation_has_valid_participants(conv: Dict[str, Any]) -> bool:
    participants = [str(pid) for pid in (conv.get("participants") or []) if pid]
    return bool(participants) and all(pid in store.users for pid in participants)


def _serialize_conversation(conv: Dict[str, Any], viewer_id: str) -> Dict[str, Any]:
    participants = conv.get("participants") or []
    other_id = next((pid for pid in participants if pid != viewer_id), viewer_id)
    other_user = store.users.get(other_id, {})
    job = store.jobs.get(conv.get("job_id") or "")
    unread_map = conv.get("unread") or {}
    call_phone = (
        (job.get("contact_phone") if job else None)
        if job and job.get("employer_id") == other_id
        else None
    ) or other_user.get("phone") or ""

    return {
        "id": conv["id"],
        "job_id": conv.get("job_id"),
        "job_title": (job.get("title") if job else None) or conv.get("job_title") or "Direct Chat",
        "company": (job.get("company") if job else None) or (job.get("company_name") if job else None) or conv.get("company") or "",
        "other_user": {
            "id": other_id,
            "name": other_user.get("name") or "User",
            "role": other_user.get("role") or "job_seeker",
            "avatar_url": slim_media_ref(other_user.get("avatar_url")),
            "location": other_user.get("location") or "",
            "phone": call_phone,
            "online": manager.has_active_connection(other_id),
        },
        "last_message": conv.get("last_message") or "",
        "last_message_at": conv.get("last_message_at") or conv.get("created_at"),
        "unread_count": int(unread_map.get(viewer_id, 0)),
        "starred": viewer_id in (conv.get("starred_by") or []),
        "message_access": message_access(conv, viewer_id),
        "created_at": conv.get("created_at"),
    }


@router.websocket("/ws")
async def chat_websocket(websocket: WebSocket, token: Optional[str] = Query(default=None)):
    payload = decode_access_token(token) if token else None
    user_id = payload.get("sub") if payload else None
    if not user_id or user_id not in store.users:
        await websocket.close(code=4401)
        return

    await manager.connect(user_id, websocket)
    try:
        await websocket.send_text(json.dumps({"type": "connected", "user_id": user_id}))
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except Exception:
                continue
            msg_type = data.get("type")
            if msg_type == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
            elif msg_type == "typing" and data.get("conversation_id"):
                conv = store.conversations.get(str(data["conversation_id"]))
                if conv and user_id in (conv.get("participants") or []):
                    for pid in conv["participants"]:
                        if pid != user_id:
                            await manager.send_to_user(
                                pid,
                                {
                                    "type": "typing",
                                    "conversation_id": conv["id"],
                                    "user_id": user_id,
                                    "is_typing": bool(data.get("is_typing", True)),
                                },
                            )
    except WebSocketDisconnect:
        manager.disconnect(user_id, websocket)
    except Exception:
        manager.disconnect(user_id, websocket)


@router.post("/conversations")
async def start_or_get_conversation(
    req: StartConversationRequest,
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    user_role = str(user.get("role") or "job_seeker")

    job = store.jobs.get(req.job_id) if req.job_id else None
    if req.job_id and not job:
        raise HTTPException(status_code=404, detail="Job not found")

    recipient_id = (req.recipient_id or (job.get("employer_id") if job else "") or "").strip()
    if not recipient_id or recipient_id not in store.users:
        raise HTTPException(status_code=404, detail="Recipient account not found")
    if recipient_id == user_id:
        raise HTTPException(status_code=400, detail="You cannot start a chat with yourself")

    # 1. Dry-check unique chat partner limit (max 10 free people by default) before consuming job quota
    chat_allowed_preview, _, chat_quota_preview = can_access_chat_partner(
        user_id=user_id,
        partner_id=recipient_id,
        user_role=user_role,
    )
    if not chat_allowed_preview:
        limit_n = chat_quota_preview["batch_size"]
        price_n = chat_quota_preview["unlock_price_usd"]
        msg = (
            f"You have reached the {limit_n}-person chat limit. Unlock {limit_n} more chat partners for ${price_n}."
            if chat_quota_preview.get("paid_unlock_enabled", True)
            else f"Maximum {limit_n} unique chat partners allowed per account."
        )
        raise HTTPException(
            status_code=402,
            detail={
                "code": "CHAT_QUOTA_EXCEEDED",
                "message": msg,
                "chat_quota": chat_quota_preview,
            },
        )

    # 2. Enforce job view/unlock quota when a candidate opens chat from an unseen job listing
    if job and job.get("employer_id") != user_id and user_role not in ("admin", "super_admin"):
        has_applied = any(
            a.get("job_id") == job["id"] and a.get("user_id") == user_id
            for a in store.applications.values()
        )
        if not has_applied:
            allowed, _, quota = access_job_for_user(
                user_id=user_id,
                job_id=job["id"],
                user_role=user_role,
                job=job,
            )
            if not allowed:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "code": "QUOTA_EXCEEDED",
                        "message": "Unlock this job first to chat or call the recruiter.",
                        "quota": quota,
                    },
                )

    # 3. Record/verify unique chat partner slot consumption cleanly
    chat_allowed, _, chat_quota = access_chat_partner_for_user(
        user_id=user_id,
        partner_id=recipient_id,
        user_role=user_role,
    )
    if not chat_allowed:
        limit_n = chat_quota["batch_size"]
        price_n = chat_quota["unlock_price_usd"]
        msg = (
            f"You have reached the {limit_n}-person chat limit. Unlock {limit_n} more chat partners for ${price_n}."
            if chat_quota.get("paid_unlock_enabled", True)
            else f"Maximum {limit_n} unique chat partners allowed per account."
        )
        raise HTTPException(
            status_code=402,
            detail={
                "code": "CHAT_QUOTA_EXCEEDED",
                "message": msg,
                "chat_quota": chat_quota,
            },
        )

    pair = sorted([user_id, recipient_id])
    target_job_id = job["id"] if job else None

    existing = next(
        (
            c
            for c in store.conversations.values()
            if sorted(c.get("participants") or []) == pair and c.get("job_id") == target_job_id
        ),
        None,
    )
    if existing:
        existing.setdefault("unread", {})[user_id] = 0
        messages = store.chat_messages.get(existing["id"], [])
        store.save_state()
        return {
            "conversation": _serialize_conversation(existing, user_id),
            "messages": messages,
            "chat_quota": chat_quota,
        }

    now = datetime.now(timezone.utc)
    conv_id = f"conv_{uuid.uuid4().hex[:12]}"
    conv = {
        "id": conv_id,
        "participants": pair,
        "job_id": target_job_id,
        "job_title": job.get("title") if job else None,
        "company": job.get("company") if job else None,
        "unread": {pair[0]: 0, pair[1]: 0},
        "last_message": "",
        "last_message_at": now,
        "created_at": now,
    }
    store.conversations[conv_id] = conv
    store.chat_messages[conv_id] = []
    store.save_state()

    await manager.broadcast_to_admins(
        {
            "type": "admin_chat_created",
            "conversation": _serialize_admin_conversation(conv),
        }
    )

    return {
        "conversation": _serialize_conversation(conv, user_id),
        "messages": [],
        "chat_quota": chat_quota,
    }


@router.get("/conversations")
async def list_my_conversations(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    q: str = Query("", max_length=200),
    scope: str = Query("all", pattern="^(all|unread|starred|jobs)$"),
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    mine = [
        c for c in store.conversations.values()
        if user_id in (c.get("participants") or []) and _conversation_has_valid_participants(c)
    ]
    mine.sort(key=lambda c: str(c.get("last_message_at") or c.get("created_at") or ""), reverse=True)
    total_unread = sum(int((c.get("unread") or {}).get(user_id, 0)) for c in mine)
    if scope == "unread":
        mine = [c for c in mine if int((c.get("unread") or {}).get(user_id, 0)) > 0]
    elif scope == "starred":
        mine = [c for c in mine if user_id in (c.get("starred_by") or [])]
    elif scope == "jobs":
        mine = [c for c in mine if c.get("job_id")]
    needle = q.strip().casefold()
    if needle:
        def matches(c: Dict[str, Any]) -> bool:
            other = next((p for p in c.get("participants", []) if p != user_id), "")
            fields = [store.users.get(other, {}).get("name"), c.get("job_title"),
                      c.get("company"), c.get("last_message")]
            return any(needle in str(value or "").casefold() for value in fields)
        mine = [c for c in mine if matches(c)]
    paged_convs, meta = paginate_items(mine, page, limit)
    serialized = [_serialize_conversation(c, user_id) for c in paged_convs]
    return {"conversations": serialized, "unread_total": total_unread, "chat_quota": get_chat_quota_status(user_id), **meta}


@router.get("/unread-count")
async def get_chat_unread_count(user: dict = Depends(require_auth)):
    user_id = str(user.get("sub") or "")
    total = sum(
        int((c.get("unread") or {}).get(user_id, 0))
        for c in store.conversations.values()
        if user_id in (c.get("participants") or []) and _conversation_has_valid_participants(c)
    )
    return {"unread_total": total}


class ConversationStarRequest(BaseModel):
    starred: bool


@router.put("/conversations/{conv_id}/star")
async def star_conversation(
    conv_id: str, req: ConversationStarRequest, user: dict = Depends(require_auth)
):
    user_id = str(user.get("sub") or "")
    conv = store.conversations.get(conv_id)
    if not conv or not _conversation_has_valid_participants(conv):
        raise HTTPException(status_code=404, detail="Conversation not found")
    if user_id not in (conv.get("participants") or []):
        raise HTTPException(status_code=403, detail="Unauthorized to update this conversation")
    starred = set(conv.get("starred_by") or [])
    if req.starred:
        starred.add(user_id)
    else:
        starred.discard(user_id)
    conv["starred_by"] = sorted(starred)
    store.save_state()
    return {"conversation": _serialize_conversation(conv, user_id)}


@router.get("/conversations/{conv_id}/messages")
async def get_conversation_messages(
    conv_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    conv = store.conversations.get(conv_id)
    if not conv or not _conversation_has_valid_participants(conv):
        raise HTTPException(status_code=404, detail="Conversation not found")
    if user_id not in (conv.get("participants") or []):
        raise HTTPException(status_code=403, detail="Unauthorized to read this conversation")

    unread_map = conv.setdefault("unread", {})
    if int(unread_map.get(user_id, 0)) > 0:
        unread_map[user_id] = 0
        store.save_state()

    msgs = store.chat_messages.get(conv_id, [])
    # Page 1 returns the newest `limit` messages in chronological order
    reversed_msgs = list(reversed(msgs))
    paged_desc, meta = paginate_items(reversed_msgs, page, limit)
    paged_chrono = list(reversed(paged_desc))
    return {
        "conversation": _serialize_conversation(conv, user_id),
        "messages": paged_chrono,
        **meta,
    }


@router.post("/conversations/{conv_id}/messages")
async def send_chat_message(
    conv_id: str,
    req: SendMessageRequest,
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    conv = store.conversations.get(conv_id)
    if not conv or not _conversation_has_valid_participants(conv) or user_id not in store.users:
        raise HTTPException(status_code=404, detail="Conversation not found")
    participants = conv.get("participants") or []
    if user_id not in participants:
        raise HTTPException(status_code=403, detail="Unauthorized to message in this conversation")

    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    access = message_access(conv, user_id)
    if access["is_locked"]:
        raise HTTPException(status_code=402, detail={
            "code": "CHAT_MESSAGE_LIMIT",
            "message": "Your free messages for this conversation have been used. Unlock to continue.",
            "message_access": access,
        })

    recipient_id = next((pid for pid in participants if pid != user_id), "")
    sender_role = str(user.get("role") or "job_seeker")
    if recipient_id:
        chat_allowed, _, chat_quota = access_chat_partner_for_user(
            user_id=user_id,
            partner_id=recipient_id,
            user_role=sender_role,
        )
        if not chat_allowed:
            limit_n = chat_quota["batch_size"]
            price_n = chat_quota["unlock_price_usd"]
            err_msg = (
                f"You have reached the {limit_n}-person chat limit. Unlock {limit_n} more chat partners for ${price_n}."
                if chat_quota.get("paid_unlock_enabled", True)
                else f"Maximum {limit_n} unique chat partners allowed per account."
            )
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "CHAT_QUOTA_EXCEEDED",
                    "message": err_msg,
                    "chat_quota": chat_quota,
                },
            )

    now = datetime.now(timezone.utc)
    sender_user = store.users.get(user_id, {})
    msg = {
        "id": f"msg_{uuid.uuid4().hex[:12]}",
        "conversation_id": conv_id,
        "sender_id": user_id,
        "sender_name": sender_user.get("name") or user.get("name") or "User",
        "sender_role": sender_user.get("role") or user.get("role") or "job_seeker",
        "text": text,
        "created_at": now.isoformat(),
    }
    store.chat_messages.setdefault(conv_id, []).append(msg)
    conv["last_message"] = text[:160]
    conv["last_message_at"] = now

    unread = conv.setdefault("unread", {})
    unread[user_id] = 0
    if recipient_id:
        unread[recipient_id] = int(unread.get(recipient_id, 0)) + 1

    store.save_state()

    # Push live over WebSockets to all active tabs for both participants
    await manager.send_to_user(
        user_id,
        {"type": "chat_message", "conversation_id": conv_id, "message": msg},
    )
    if recipient_id:
        await manager.send_to_user(
            recipient_id,
            {"type": "chat_message", "conversation_id": conv_id, "message": msg},
        )
        # Send offline notification email once when recipient is offline and unread transitions 0->1
        if not manager.has_active_connection(recipient_id) and unread.get(recipient_id, 0) == 1:
            rec_user = store.users.get(recipient_id, {})
            if rec_user.get("email"):
                job_title = conv.get("job_title") or "Desi Jobs Chat"
                trigger_email_background(
                    to=rec_user["email"],
                    subject=f"New message from {msg['sender_name']} on Desi Jobs",
                    html=_simple_html(
                        f"<p><strong>{msg['sender_name']}</strong> sent you a message regarding <strong>{job_title}</strong>:</p>"
                        f"<blockquote style='padding:10px;background:#f8fafc;border-left:3px solid #17324D;'>{text[:400]}</blockquote>"
                        "<p>Sign in to your Desi Jobs Dashboard &rarr; Messages to reply or call.</p>"
                    ),
                )

    await manager.broadcast_to_admins(
        {
            "type": "admin_chat_message",
            "conversation_id": conv_id,
            "conversation": _serialize_admin_conversation(conv),
            "message": _enrich_message_for_admin(msg),
        }
    )

    return {"message": msg, "conversation": _serialize_conversation(conv, user_id), "chat_quota": get_chat_quota_status(user_id)}


# ── Super Admin Live Chat Monitoring ──────────────────────────────────────────


@router.websocket("/admin/ws")
async def admin_chat_websocket(websocket: WebSocket, token: Optional[str] = Query(default=None)):
    payload = decode_access_token(token) if token else None
    user_id = payload.get("sub") if payload else None
    role = str((payload or {}).get("role") or "")
    if not user_id or role not in ("admin", "super_admin"):
        await websocket.close(code=4403)
        return

    await manager.connect_admin(websocket)
    try:
        await websocket.send_text(json.dumps({"type": "admin_connected", "admin_id": user_id}))
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except Exception:
                continue
            if data.get("type") == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
    except WebSocketDisconnect:
        manager.disconnect_admin(websocket)
    except Exception:
        manager.disconnect_admin(websocket)


@router.get("/admin/conversations")
async def admin_list_all_conversations(
    search: str = "",
    page: int = Query(1, ge=1),
    limit: int = Query(30, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    all_convs = sorted(
        (c for c in store.conversations.values() if _conversation_has_valid_participants(c)),
        key=lambda c: str(c.get("last_message_at") or c.get("created_at") or ""),
        reverse=True,
    )
    serialized = [_serialize_admin_conversation(c) for c in all_convs]

    q = (search or "").strip().lower()
    if q:
        filtered = []
        for item in serialized:
            haystack_parts = [
                item.get("job_title") or "",
                item.get("company") or "",
                item.get("last_message") or "",
                item.get("job_location") or "",
            ]
            for p in item.get("participants") or []:
                haystack_parts.extend([
                    p.get("name") or "",
                    p.get("email") or "",
                    p.get("phone") or "",
                    p.get("location") or "",
                ])
            if q in " ".join(haystack_parts).lower():
                filtered.append(item)
        serialized = filtered

    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    active_24h = 0
    for c in all_convs:
        ts = c.get("last_message_at") or c.get("created_at")
        if isinstance(ts, str):
            try:
                ts_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except Exception:
                ts_dt = None
        else:
            ts_dt = ts
        if ts_dt and ts_dt.tzinfo is None:
            ts_dt = ts_dt.replace(tzinfo=timezone.utc)
        if ts_dt and ts_dt >= cutoff:
            active_24h += 1

    total_messages = sum(len(msgs) for msgs in store.chat_messages.values())
    online_user_ids = [uid for uid in manager.active.keys()]
    paged_convs, meta = paginate_items(serialized, page, limit)

    return {
        "conversations": paged_convs,
        **meta,
        "summary": {
            "total_conversations": len(all_convs),
            "total_messages": total_messages,
            "active_24h": active_24h,
            "online_users_count": len(online_user_ids),
        },
    }


@router.get("/admin/conversations/{conv_id}/messages")
async def admin_get_conversation_messages(
    conv_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    admin: dict = Depends(require_admin),
):
    conv = store.conversations.get(conv_id)
    if not conv or not _conversation_has_valid_participants(conv):
        raise HTTPException(status_code=404, detail="Conversation not found")

    raw_msgs = store.chat_messages.get(conv_id, [])
    paged_desc, meta = paginate_items(list(reversed(raw_msgs)), page, limit)
    msgs = [_enrich_message_for_admin(m) for m in reversed(paged_desc)]
    return {
        "conversation": _serialize_admin_conversation(conv),
        "messages": msgs,
        **meta,
    }


@router.post("/admin/conversations/{conv_id}/messages")
async def admin_send_intervention_message(
    conv_id: str,
    req: SendMessageRequest,
    admin: dict = Depends(require_admin),
):
    conv = store.conversations.get(conv_id)
    if not conv or not _conversation_has_valid_participants(conv):
        raise HTTPException(status_code=404, detail="Conversation not found")

    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    admin_id = str(admin.get("sub") or "admin")
    admin_user = store.users.get(admin_id, {})
    now = datetime.now(timezone.utc)

    msg = {
        "id": f"msg_{uuid.uuid4().hex[:12]}",
        "conversation_id": conv_id,
        "sender_id": admin_id,
        "sender_name": f"{admin_user.get('name') or 'Desi Jobs Admin'} (Admin)",
        "sender_role": "admin",
        "is_admin": True,
        "text": text,
        "created_at": now.isoformat(),
    }
    store.chat_messages.setdefault(conv_id, []).append(msg)
    conv["last_message"] = text[:160]
    conv["last_message_at"] = now

    participants = conv.get("participants") or []
    unread = conv.setdefault("unread", {})
    for pid in participants:
        unread[pid] = int(unread.get(pid, 0)) + 1

    store.save_state()

    for pid in participants:
        await manager.send_to_user(
            pid,
            {"type": "chat_message", "conversation_id": conv_id, "message": msg},
        )

    enriched = _enrich_message_for_admin(msg)
    await manager.broadcast_to_admins(
        {
            "type": "admin_chat_message",
            "conversation_id": conv_id,
            "conversation": _serialize_admin_conversation(conv),
            "message": enriched,
        }
    )

    return {
        "conversation": _serialize_admin_conversation(conv),
        "message": enriched,
    }
