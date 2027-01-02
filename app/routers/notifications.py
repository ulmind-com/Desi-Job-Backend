import re
import uuid
from html import escape
from datetime import datetime, timezone
from typing import Literal, Optional
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, EmailStr, Field
from app.schemas.notification import NotificationOut, NotificationMarkRead
from app.core.pagination import paginate_items
from app.core.media import slim_media_ref
from app.core.security import require_auth
from app.services.digest_service import verify_unsubscribe_token
from app.services.seed_service import store
from app.services.email_service import trigger_email_background, _simple_html
from app.services.contact_verification import (
    normalize_contact_phone, send_contact_code, verify_contact_code, consume_contact_verification,
)

router = APIRouter(prefix="/notifications", tags=["Notifications"])
contact_router = APIRouter(tags=["Contact"])


class ContactSubmissionRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    email: EmailStr
    phone: str = Field(..., max_length=30)
    subject: str = Field(..., min_length=3, max_length=160)
    message: str = Field(..., min_length=10, max_length=3000)
    verification_token: str = Field(..., min_length=20, max_length=128)
    job_id: Optional[str] = Field(None, max_length=120)


class ContactEmailRequest(BaseModel):
    email: EmailStr


class ContactPhoneRequest(BaseModel):
    phone: str = Field(..., max_length=30)


async def _contact_phone(value: str) -> str:
    from app.routers.content import get_cms_section

    content = await get_cms_section("contact")
    regions = content.get("phone_regions")
    if not isinstance(regions, list):
        raise ValueError("Phone validation is temporarily unavailable.")
    return normalize_contact_phone(value, regions)


@contact_router.post("/contact/validate-phone")
async def validate_contact_phone(req: ContactPhoneRequest, user: dict = Depends(require_auth)):
    try:
        return {"valid": True, "phone": await _contact_phone(req.phone)}
    except ValueError as exc:
        return {"valid": False, "message": str(exc)}


class ContactCodeRequest(ContactEmailRequest):
    code: str = Field(..., pattern=r"^\d{6}$")


@contact_router.post("/contact/email-code")
async def request_contact_code(req: ContactEmailRequest, user: dict = Depends(require_auth)):
    await send_contact_code(user["sub"], str(req.email).lower())
    return {"message": "Verification code sent.", "expires_in": 600, "resend_after": 60}


@contact_router.post("/contact/verify-email")
async def verify_contact_email(req: ContactCodeRequest, user: dict = Depends(require_auth)):
    token = verify_contact_code(user["sub"], str(req.email).lower(), req.code)
    return {"verification_token": token}


@contact_router.post("/contact")
async def submit_contact_message(
    req: ContactSubmissionRequest,
    user: dict = Depends(require_auth),
):
    """Save contact inquiry or job report / update request into Admin Panel inbox and alert admins."""
    name = " ".join(req.name.split())
    subject = req.subject.strip()
    message = req.message.strip()
    if len(name) < 2 or not any(c.isalpha() for c in name):
        raise HTTPException(422, "Enter your full name.")
    if len(subject) < 3 or "\r" in subject or "\n" in subject or len(message) < 10:
        raise HTTPException(422, "Enter a subject and a message of at least 10 characters.")
    try:
        phone = await _contact_phone(req.phone)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    email = str(req.email).lower()
    consume_contact_verification(user["sub"], email, req.verification_token)
    now = datetime.now(timezone.utc)
    job = store.jobs.get(req.job_id) if req.job_id else None
    is_owner = bool(job and user and job.get("employer_id") == user.get("sub"))
    record = {
        "id": f"req_{uuid.uuid4().hex[:10]}",
        "job_id": req.job_id or "",
        "job_title": job.get("title", "") if job else subject,
        "company": job.get("company", "") if job else "",
        "requester_id": user.get("sub") if user else None,
        "requester_name": name,
        "requester_email": email,
        "requester_email_verified": True,
        "requester_phone": phone,
        "is_employer_owner": is_owner,
        "request_type": "update_request" if is_owner else ("report" if req.job_id else "contact"),
        "subject": subject,
        "message": message,
        "status": "pending",
        "admin_note": None,
        "created_at": now,
        "updated_at": now,
    }
    store.job_requests.append(record)

    admin_emails = [
        u["email"] for u in store.users.values()
        if u.get("role") in ("admin", "super_admin") and u.get("email")
    ]
    if admin_emails:
        trigger_email_background(
            to=list(dict.fromkeys(admin_emails)),
            subject=f"Desi Jobs Contact / Request: {' '.join(record['job_title'].split())}",
            html=_simple_html(
                f"<p><strong>From:</strong> {escape(name)} ({escape(email)})</p>"
                f"<p><strong>Phone:</strong> {escape(phone)}</p>"
                f"<p><strong>Related Job ID:</strong> {escape(record['job_id'] or 'N/A')}</p>"
                f"<p><strong>Subject:</strong> {escape(subject)}</p>"
                f"<p><strong>Message:</strong><br/>{escape(message)}</p>"
            ),
            reply_to=record["requester_email"],
        )

    store.save_state()
    return {"message": "Thanks! Your message has been sent to the Desi Jobs Admin team.", "request": record}

def notification_category(notification: dict) -> str:
    explicit = notification.get("category")
    if explicit in ("jobs", "posts", "mentions"):
        return explicit
    kind = str(notification.get("type") or "").lower()
    if kind in ("mention", "mentions", "post_mention", "comment_mention"):
        return "mentions"
    if kind in ("post", "comment", "reaction", "post_reply", "post_reaction"):
        return "posts"
    if kind in ("application", "status_update", "job_alert", "job_match") or kind.startswith("job_"):
        return "jobs"
    return "other"


@router.get("")
async def get_my_notifications(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=50),
    category: Literal["all", "jobs", "posts", "mentions"] = "all",
    user: dict = Depends(require_auth),
):
    user_id = user.get("sub")
    notifs = [n for n in store.notifications.values() if n["user_id"] == user_id]
    if category != "all":
        notifs = [n for n in notifs if notification_category(n) == category]
    notifs.sort(key=lambda x: x["created_at"], reverse=True)
    paged, meta = paginate_items(notifs, page, limit)
    names = set()
    identities = {}
    for account in store.users.values():
        for key in ("name", "full_name", "company", "company_name"):
            value = account.get(key)
            if isinstance(value, str) and len(value.strip()) >= 3:
                names.add(value.strip())
        name = str(account.get("name") or "").strip()
        if name:
            identities.setdefault(name.casefold(), []).append({
                "name": name, "image": slim_media_ref(account.get("avatar_url")), "kind": "person",
            })
    for job in store.jobs.values():
        value = job.get("company")
        if isinstance(value, str) and len(value.strip()) >= 3:
            names.add(value.strip())
            logo = slim_media_ref(job.get("company_logo"))
            if logo:
                entries = identities.setdefault(value.strip().casefold(), [])
                if not any(e["kind"] == "company" for e in entries):
                    entries.append({"name": value.strip(), "image": logo, "kind": "company"})

    items = []
    for notification in paged:
        text = f"{notification.get('title') or ''}\n{notification.get('message') or ''}"
        folded = text.casefold()
        matches = [
            name for name in names
            if name.casefold() in folded
            and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.IGNORECASE)
        ]
        actor = None
        account = store.users.get(notification.get("actor_id"))
        if account:
            actor = {"name": account.get("name"), "image": slim_media_ref(account.get("avatar_url")), "kind": "person"}
        else:
            candidates = [
                (text.casefold().find(name.casefold()), identities.get(name.casefold(), []))
                for name in matches
            ]
            candidates.sort(key=lambda entry: entry[0])
            actor = next((entries[0] for _, entries in candidates if len(entries) == 1), None)
        items.append({**notification, "category": notification_category(notification),
                      "actor": actor, "emphasis_names": sorted(matches, key=len, reverse=True)})
    return {"items": items, **meta}

@router.get("/unread-count")
async def get_unread_count(user: dict = Depends(require_auth)):
    user_id = user.get("sub")
    count = sum(1 for n in store.notifications.values() if n["user_id"] == user_id and not n.get("is_read", False))
    return {"unread_count": count}

@router.patch("/mark-read")
async def mark_notifications_read(req: NotificationMarkRead, user: dict = Depends(require_auth)):
    user_id = user.get("sub")
    ids_to_mark = set(req.notification_ids)
    
    for n in store.notifications.values():
        if n["user_id"] == user_id:
            if not ids_to_mark or n["id"] in ids_to_mark:
                n["is_read"] = True

    store.save_state(immediate=False, scope="core")
    return {"message": "Notifications marked as read"}


@router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_digest_email(uid: str = Query(...), sig: str = Query(...)):
    """One-click signed unsubscribe from weekly job alert digests."""
    user = store.users.get(uid)
    if not user or not verify_unsubscribe_token(uid, str(user.get("email") or ""), sig):
        return HTMLResponse(
            "<div style='font-family:sans-serif;max-width:480px;margin:48px auto;text-align:center;'>"
            "<h2>Invalid or expired unsubscribe link</h2>"
            "<p>Please manage your alert preferences inside your HireADesi Account Settings.</p></div>",
            status_code=400,
        )
    subs = dict(user.get("email_subscriptions") or {})
    subs.update({
        "weekly_digest": False,
        "job_alerts": False,
        "marketing_announcements": False,
        "unsubscribed_at": datetime.now(timezone.utc).isoformat(),
    })
    user["email_subscriptions"] = subs
    store.save_state(immediate=False, scope="core")
    return HTMLResponse(
        "<div style='font-family:sans-serif;max-width:480px;margin:48px auto;padding:24px;border:1px solid #e2e8f0;border-radius:16px;text-align:center;'>"
        "<h2 style='color:#17324D;'>Unsubscribed Successfully</h2>"
        "<p style='color:#475569;font-size:14px;'>You have been unsubscribed from Desi Jobs alert digests. You can re-enable alerts anytime from your dashboard settings.</p>"
        "<a href='https://hireadesi.com/dashboard?tab=settings' style='display:inline-block;margin-top:12px;padding:10px 20px;background:#17324D;color:#fff;border-radius:999px;text-decoration:none;font-weight:700;font-size:13px;'>Manage Preferences</a>"
        "</div>"
    )
