import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set
from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from app.core.security import decode_access_token, require_auth
from app.services.email_service import _simple_html, trigger_email_background
from app.services.quota_service import access_job_for_user
from app.services.seed_service import store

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

    def has_active_connection(self, user_id: str) -> bool:
        return bool(self.active.get(user_id))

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


manager = ChatConnectionManager()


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
        "company": (job.get("company") if job else None) or conv.get("company") or "",
        "other_user": {
            "id": other_id,
            "name": other_user.get("name") or "User",
            "role": other_user.get("role") or "job_seeker",
            "avatar_url": other_user.get("avatar_url"),
            "location": other_user.get("location") or "",
            "phone": call_phone,
            "online": manager.has_active_connection(other_id),
        },
        "last_message": conv.get("last_message") or "",
        "last_message_at": conv.get("last_message_at") or conv.get("created_at"),
        "unread_count": int(unread_map.get(viewer_id, 0)),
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

    # Enforce 10-job view/unlock quota when a candidate opens chat from a job listing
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

    return {
        "conversation": _serialize_conversation(conv, user_id),
        "messages": [],
    }


@router.get("/conversations")
async def list_my_conversations(user: dict = Depends(require_auth)):
    user_id = str(user.get("sub") or "")
    mine = [c for c in store.conversations.values() if user_id in (c.get("participants") or [])]
    mine.sort(key=lambda c: str(c.get("last_message_at") or c.get("created_at") or ""), reverse=True)
    serialized = [_serialize_conversation(c, user_id) for c in mine]
    total_unread = sum(c["unread_count"] for c in serialized)
    return {"conversations": serialized, "unread_total": total_unread}


@router.get("/unread-count")
async def get_chat_unread_count(user: dict = Depends(require_auth)):
    user_id = str(user.get("sub") or "")
    total = sum(
        int((c.get("unread") or {}).get(user_id, 0))
        for c in store.conversations.values()
        if user_id in (c.get("participants") or [])
    )
    return {"unread_total": total}


@router.get("/conversations/{conv_id}/messages")
async def get_conversation_messages(conv_id: str, user: dict = Depends(require_auth)):
    user_id = str(user.get("sub") or "")
    conv = store.conversations.get(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if user_id not in (conv.get("participants") or []):
        raise HTTPException(status_code=403, detail="Unauthorized to read this conversation")

    conv.setdefault("unread", {})[user_id] = 0
    msgs = store.chat_messages.get(conv_id, [])
    store.save_state()
    return {
        "conversation": _serialize_conversation(conv, user_id),
        "messages": msgs,
    }


@router.post("/conversations/{conv_id}/messages")
async def send_chat_message(
    conv_id: str,
    req: SendMessageRequest,
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    conv = store.conversations.get(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    participants = conv.get("participants") or []
    if user_id not in participants:
        raise HTTPException(status_code=403, detail="Unauthorized to message in this conversation")

    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    now = datetime.now(timezone.utc)
    sender_user = store.users.get(user_id, {})
    msg = {
        "id": f"msg_{uuid.uuid4().hex[:12]}",
        "conversation_id": conv_id,
        "sender_id": user_id,
        "sender_name": sender_user.get("name") or user.get("name") or "User",
        "text": text,
        "created_at": now.isoformat(),
    }
    store.chat_messages.setdefault(conv_id, []).append(msg)
    conv["last_message"] = text[:160]
    conv["last_message_at"] = now

    unread = conv.setdefault("unread", {})
    unread[user_id] = 0
    recipient_id = next((pid for pid in participants if pid != user_id), "")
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

    return {"message": msg, "conversation": _serialize_conversation(conv, user_id)}
