import hashlib
import hmac
import json
import logging
import re
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.core.config import settings
from app.core.http_client import get_http_client
from app.core.security import require_auth
from app.services.chat_message_access import (
    credit_message_checkout, message_access, record_message_checkout, require_conversation_member,
)
from app.services.quota_service import (
    check_or_unlock_page,
    get_candidate_quota_status,
    get_chat_quota_status,
    get_effective_stripe_secret,
    get_effective_stripe_webhook_secret,
    get_monetization_config,
    get_quota_status,
    grant_paid_batch,
    record_pending_stripe_session,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["Billing & Job Access Quota"])

STRIPE_API_BASE = "https://api.stripe.com/v1"
ALLOWED_ORIGINS = {
    "https://hireadesi.com",
    "https://www.hireadesi.com",
    "https://desi-job-frontend.pages.dev",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
}


class CreateCheckoutRequest(BaseModel):
    return_path: str = "/jobs"
    pending_job_id: Optional[str] = None
    conversation_id: Optional[str] = None
    unlock_type: str = "job"  # "job", "candidate", or "chat"


class VerifySessionRequest(BaseModel):
    session_id: str


def _safe_frontend_origin(request: Request) -> str:
    origin = (request.headers.get("origin") or "").rstrip("/")
    if origin in ALLOWED_ORIGINS or re.match(r"^https://[a-z0-9-]+\.desi-job-frontend\.pages\.dev$", origin):
        return origin
    env_url = (settings.FRONTEND_URL or "").rstrip("/")
    if env_url and env_url != "http://localhost:3000":
        return env_url
    if origin:
        parsed = urlparse(origin)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return "https://hireadesi.com"


def _sanitize_return_path(path: str) -> str:
    clean = (path or "/jobs").strip()
    if not clean.startswith("/") or clean.startswith("//"):
        return "/jobs"
    path_part, _, query_part = clean.partition("?")
    safe_path = path_part or "/jobs"
    if not query_part:
        return safe_path
    kept_pairs = []
    for pair in query_part.split("&"):
        if not pair:
            continue
        key = pair.split("=", 1)[0]
        if key in ("stripe_checkout", "wallet_topup", "session_id"):
            continue
        kept_pairs.append(pair)
    return f"{safe_path}?{'&'.join(kept_pairs)}" if kept_pairs else safe_path


def _require_stripe_secret() -> str:
    cfg = get_monetization_config()
    if not cfg.get("stripe_enabled", True):
        raise HTTPException(
            status_code=503,
            detail="Online Stripe payments are currently disabled by Administrator policy.",
        )
    key = get_effective_stripe_secret()
    if not key.startswith("sk_"):
        raise HTTPException(
            status_code=503,
            detail="Stripe Secret Key (sk_live_... or sk_test_...) is not configured yet in Admin Settings.",
        )
    return key


@router.get("/monetization-config")
async def read_public_monetization_config(request: Request, response: Response):
    cfg = get_monetization_config()
    public_cfg = {
        k: v
        for k, v in cfg.items()
        if k not in ("stripe_secret_masked", "stripe_webhook_masked", "resend_key_masked")
    }
    etag_seed = (
        f"moncfg:{public_cfg.get('updated_at')}:{public_cfg.get('job_free_limit')}:{public_cfg.get('job_cooldown_hours')}:"
        f"{public_cfg.get('job_cooldown_unit')}:{public_cfg.get('job_free_refill_limit')}:{public_cfg.get('chat_free_partner_limit')}:"
        f"{public_cfg.get('allow_job_apply_enabled')}:{public_cfg.get('stripe_enabled')}:{public_cfg.get('stripe_configured')}:"
        f"{public_cfg.get('announcement_bar_enabled')}:{public_cfg.get('announcement_bar_text')}:{public_cfg.get('maintenance_mode_enabled')}:"
        f"{public_cfg.get('early_applicant_threshold')}:{public_cfg.get('featured_jobs_enabled')}:{public_cfg.get('skill_based_free_jobs_enabled')}:{public_cfg.get('portal_timezone')}:{public_cfg.get('wallet_enabled')}:{public_cfg.get('wallet_p2p_enabled')}"
    )
    etag = f'W/"{hashlib.sha1(etag_seed.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return public_cfg


@router.get("/quota")
async def read_quota(user: dict = Depends(require_auth)):
    user_id = user.get("sub") or ""
    return {
        **get_quota_status(user_id),
        "candidate_quota": get_candidate_quota_status(user_id),
        "chat_quota": get_chat_quota_status(user_id),
    }


class PageAccessRequest(BaseModel):
    page: int = 1


@router.post("/unlock-page")
async def request_page_access(req: PageAccessRequest, user: dict = Depends(require_auth)):
    user_id = user.get("sub") or ""
    user_role = user.get("role") or "job_seeker"
    allowed, quota = check_or_unlock_page(user_id, max(1, req.page), user_role)
    return {
        "allowed": allowed,
        "reason": None if allowed else "page_quota_exceeded",
        "quota": quota,
    }


@router.post("/create-checkout-session")
async def create_checkout_session(
    req: CreateCheckoutRequest,
    request: Request,
    user: dict = Depends(require_auth),
):
    secret_key = _require_stripe_secret()
    user_id = user.get("sub") or ""
    user_email = user.get("email") or ""

    base_url = _safe_frontend_origin(request)
    safe_path = _sanitize_return_path(req.return_path)
    sep = "&" if "?" in safe_path else "?"
    success_url = f"{base_url}{safe_path}{sep}stripe_checkout=success&session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{base_url}{safe_path}{sep}stripe_checkout=cancelled"

    mon_cfg = get_monetization_config()
    u_type = req.unlock_type if req.unlock_type in ("candidate", "chat", "chat_message") else "job"
    if u_type in ("chat", "chat_message") and not mon_cfg.get("chat_paid_unlock_enabled", True):
        raise HTTPException(
            status_code=403,
            detail="Paid chat expansion is currently disabled by Administrator policy.",
        )
    if u_type == "chat_message":
        if not req.conversation_id:
            raise HTTPException(status_code=400, detail="Conversation is required")
        conv = require_conversation_member(req.conversation_id, user_id)
        if not message_access(conv, user_id)["is_locked"]:
            raise HTTPException(status_code=400, detail="This conversation does not need an unlock")
    batch_size = (
        mon_cfg["candidate_free_contact_limit"]
        if u_type == "candidate"
        else mon_cfg["chat_free_partner_limit"]
        if u_type == "chat"
        else 1 if u_type == "chat_message"
        else mon_cfg["job_free_limit"]
    )
    price_cents = int(
        round(
            (
                mon_cfg["candidate_unlock_price_usd"]
                if u_type == "candidate"
                else mon_cfg["chat_unlock_price_usd"]
                if u_type in ("chat", "chat_message")
                else mon_cfg["job_unlock_price_usd"]
            )
            * 100
        )
    )
    product_title = (
        f"Desi Jobs — Unlock Next {batch_size} Candidate Contacts"
        if u_type == "candidate"
        else f"Desi Jobs — Unlock Next {batch_size} Chat Partners"
        if u_type == "chat"
        else f"Desi Jobs — Unlock Next {batch_size} Job Details"
    )
    product_desc = (
        f"Unlock Phone & Email contacts for {batch_size} more Job Seekers on HireADesi."
        if u_type == "candidate"
        else f"Start live chats with {batch_size} additional employers or candidates on HireADesi."
        if u_type == "chat"
        else f"Instant access to view full job details and apply to {batch_size} more jobs on HireADesi. Previously viewed jobs stay unlocked forever."
    )
    if u_type == "chat_message":
        product_title = "Desi Jobs — Unlock conversation messages"
        product_desc = "Continue sending messages in this conversation."

    form_data = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][unit_amount]": str(price_cents),
        "line_items[0][price_data][product_data][name]": product_title,
        "line_items[0][price_data][product_data][description]": product_desc,
        "line_items[0][quantity]": "1",
        "metadata[user_id]": user_id,
        "metadata[unlock_type]": u_type,
        "metadata[unlock_batch]": str(batch_size),
        "metadata[pending_job_id]": req.pending_job_id or "",
        "metadata[conversation_id]": req.conversation_id if u_type == "chat_message" else "",
    }
    if user_email:
        form_data["customer_email"] = user_email

    client = get_http_client()
    resp = await client.post(
        f"{STRIPE_API_BASE}/checkout/sessions",
        headers={"Authorization": f"Bearer {secret_key}"},
        data=form_data,
        timeout=15.0,
    )

    if resp.status_code >= 400:
        err_body = resp.text
        logger.error(f"Stripe checkout session creation failed ({resp.status_code}): {err_body}")
        try:
            err_msg = resp.json().get("error", {}).get("message") or "Stripe error"
        except Exception:
            err_msg = "Could not create Stripe Checkout session"
        raise HTTPException(status_code=502, detail=err_msg)

    session = resp.json()
    session_id = session.get("id")
    checkout_url = session.get("url")
    if not session_id or not checkout_url:
        raise HTTPException(status_code=502, detail="Stripe returned an incomplete checkout session")

    if u_type == "chat_message":
        record_message_checkout(req.conversation_id, user_id, session_id, price_cents)
    else:
        record_pending_stripe_session(
            user_id, session_id, req.pending_job_id, unlock_type=u_type,
            amount_cents=price_cents, batch_size=batch_size,
        )
    return {"checkout_url": checkout_url, "session_id": session_id}


@router.post("/verify-session")
async def verify_checkout_session(
    req: VerifySessionRequest,
    user: dict = Depends(require_auth),
):
    secret_key = _require_stripe_secret()
    user_id = user.get("sub") or ""
    session_id = (req.session_id or "").strip()
    if not session_id.startswith("cs_"):
        raise HTTPException(status_code=400, detail="Invalid Stripe Checkout session ID")

    client = get_http_client()
    resp = await client.get(
        f"{STRIPE_API_BASE}/checkout/sessions/{session_id}",
        headers={"Authorization": f"Bearer {secret_key}"},
        timeout=15.0,
    )

    if resp.status_code >= 400:
        logger.warning(f"Stripe session retrieve failed ({resp.status_code}): {resp.text}")
        raise HTTPException(status_code=400, detail="Unable to verify Stripe payment session")

    session = resp.json()
    metadata = session.get("metadata") or {}
    if metadata.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="This payment session does not belong to your account")

    if session.get("payment_status") != "paid" or session.get("status") != "complete":
        raise HTTPException(status_code=402, detail="Payment has not been completed yet")

    if metadata.get("unlock_type") == "wallet_topup":
        from app.services.wallet_service import credit_wallet_topup

        amt_cents = int(session.get("amount_total") or metadata.get("amount_cents") or 0)
        if amt_cents < 100:
            raise HTTPException(status_code=400, detail="Invalid top-up amount")
        newly_credited, overview = credit_wallet_topup(user_id, session_id, amt_cents)
        return {
            "credited": True,
            "newly_credited": newly_credited,
            "unlock_type": "wallet_topup",
            "overview": overview,
        }

    if metadata.get("unlock_type") == "chat_message":
        newly_credited = credit_message_checkout(
            metadata.get("conversation_id") or "", user_id, session_id, int(session.get("amount_total") or 0)
        )
        return {"credited": True, "newly_credited": newly_credited, "unlock_type": "chat_message",
                "quota": get_chat_quota_status(user_id)}
    u_type = metadata.get("unlock_type") if metadata.get("unlock_type") in ("candidate", "chat") else "job"
    mon_cfg = get_monetization_config()
    expected_cents = int(
        round(
            (
                mon_cfg["candidate_unlock_price_usd"]
                if u_type == "candidate"
                else mon_cfg["chat_unlock_price_usd"]
                if u_type == "chat"
                else mon_cfg["job_unlock_price_usd"]
            )
            * 100
        )
    )
    amount_total = int(session.get("amount_total") or expected_cents)
    if amount_total < expected_cents:
        raise HTTPException(status_code=400, detail="Payment amount does not match required unlock fee")

    newly_credited, quota = grant_paid_batch(user_id, session_id, amount_total, unlock_type=u_type)
    return {
        "credited": True,
        "newly_credited": newly_credited,
        "unlock_type": u_type,
        "quota": quota,
    }


def _verify_stripe_signature(payload: bytes, sig_header: str, secret: str) -> bool:
    if not sig_header or not secret:
        return False
    parts = {}
    for item in sig_header.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            parts.setdefault(k.strip(), []).append(v.strip())
    timestamps = parts.get("t") or []
    sigs = parts.get("v1") or []
    if not timestamps or not sigs:
        return False
    signed_payload = f"{timestamps[0]}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


@router.post("/webhook")
async def stripe_webhook(request: Request):
    webhook_secret = get_effective_stripe_webhook_secret()
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Stripe webhook secret is not configured")

    raw_body = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    if not _verify_stripe_signature(raw_body, sig_header, webhook_secret):
        raise HTTPException(status_code=400, detail="Invalid Stripe webhook signature")

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    if event.get("type") == "checkout.session.completed":
        session = (event.get("data") or {}).get("object") or {}
        if session.get("payment_status") == "paid":
            session_id = session.get("id") or ""
            metadata = session.get("metadata") or {}
            user_id = metadata.get("user_id") or ""
            raw_u_type = metadata.get("unlock_type")
            if raw_u_type == "wallet_topup" and session_id and user_id:
                from app.services.wallet_service import credit_wallet_topup

                amt_cents = int(session.get("amount_total") or metadata.get("amount_cents") or 0)
                if amt_cents >= 100:
                    credit_wallet_topup(user_id, session_id, amt_cents)
                return {"received": True}
            if raw_u_type == "chat_message" and session_id and user_id:
                credit_message_checkout(metadata.get("conversation_id") or "", user_id, session_id,
                                        int(session.get("amount_total") or 0))
                return {"received": True}
            u_type = raw_u_type if raw_u_type in ("candidate", "chat") else "job"
            amount_total = int(session.get("amount_total") or settings.STRIPE_PRICE_USD_CENTS)
            if session_id and user_id:
                grant_paid_batch(user_id, session_id, amount_total, unlock_type=u_type)

    return {"received": True}
