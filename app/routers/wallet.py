import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.core.http_client import get_http_client
from app.core.security import require_auth
from app.routers.billing import (
    STRIPE_API_BASE,
    _require_stripe_secret,
    _safe_frontend_origin,
    _sanitize_return_path,
)
from app.services.quota_service import get_monetization_config
from app.services.wallet_service import (
    credit_wallet_topup,
    get_wallet_overview,
    get_wallet_policy,
    pay_unlock_from_wallet,
    search_wallet_recipients,
    transfer_wallet_funds,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/wallet", tags=["HireADesi Wallet & P2P Transfers"])


class WalletTransferRequest(BaseModel):
    recipient: str = Field(..., min_length=2, max_length=160)
    amount_usd: float = Field(..., gt=0)
    note: Optional[str] = Field(default="", max_length=160)


class WalletTopupCheckoutRequest(BaseModel):
    amount_usd: float = Field(..., gt=0)
    return_path: str = "/wallet"


class WalletVerifyTopupRequest(BaseModel):
    session_id: str


class WalletPayUnlockRequest(BaseModel):
    unlock_type: str = "job"  # "job", "candidate", or "chat"


@router.get("/me")
async def read_my_wallet(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=50),
    tx_type: str = Query("all"),
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    return get_wallet_overview(user_id, page=page, limit=limit, tx_type=tx_type)


@router.get("/recipients")
async def list_wallet_recipients(
    q: str = Query(""),
    limit: int = Query(12, ge=1, le=30),
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    pol = get_wallet_policy()
    if not pol["wallet_enabled"] or not pol["wallet_p2p_enabled"]:
        return {"items": [], "p2p_enabled": False}
    return {
        "items": search_wallet_recipients(user_id, q=q, limit=limit),
        "p2p_enabled": True,
    }


@router.post("/transfer")
async def send_money_to_user(
    req: WalletTransferRequest,
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    return transfer_wallet_funds(
        sender_id=user_id,
        recipient_identifier=req.recipient,
        amount_usd=req.amount_usd,
        note=req.note or "",
    )


@router.post("/topup/checkout")
async def create_wallet_topup_checkout(
    req: WalletTopupCheckoutRequest,
    request: Request,
    user: dict = Depends(require_auth),
):
    mon_cfg = get_monetization_config()
    pol = get_wallet_policy(mon_cfg)
    if not pol["wallet_enabled"] or not pol["wallet_topup_enabled"]:
        raise HTTPException(status_code=403, detail="Wallet top-ups are currently disabled by Administrator.")

    amt = round(float(req.amount_usd), 2)
    if amt < pol["wallet_min_topup_usd"] or amt > pol["wallet_max_topup_usd"]:
        raise HTTPException(
            status_code=400,
            detail=f"Top-up amount must be between ${pol['wallet_min_topup_usd']:.2f} and ${pol['wallet_max_topup_usd']:.2f}.",
        )

    secret_key = _require_stripe_secret()
    user_id = str(user.get("sub") or "")
    user_email = str(user.get("email") or "")
    amount_cents = int(round(amt * 100))

    base_url = _safe_frontend_origin(request)
    safe_path = _sanitize_return_path(req.return_path or "/wallet")
    sep = "&" if "?" in safe_path else "?"
    success_url = f"{base_url}{safe_path}{sep}wallet_topup=success&session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{base_url}{safe_path}{sep}wallet_topup=cancelled"

    form_data = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][unit_amount]": str(amount_cents),
        "line_items[0][price_data][product_data][name]": f"HireADesi Wallet Top-Up (${amt:.2f})",
        "line_items[0][price_data][product_data][description]": "Add USD funds to your HireADesi Wallet to send P2P transfers or unlock jobs and contacts.",
        "line_items[0][quantity]": "1",
        "metadata[user_id]": user_id,
        "metadata[unlock_type]": "wallet_topup",
        "metadata[amount_cents]": str(amount_cents),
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
        logger.error("Stripe wallet topup failed (%s): %s", resp.status_code, resp.text)
        raise HTTPException(status_code=502, detail="Could not create Stripe Checkout session for wallet top-up.")

    session = resp.json()
    session_id = session.get("id")
    checkout_url = session.get("url")
    if not session_id or not checkout_url:
        raise HTTPException(status_code=502, detail="Stripe returned an incomplete checkout session.")

    return {"checkout_url": checkout_url, "session_id": session_id}


@router.post("/topup/verify")
async def verify_wallet_topup_session(
    req: WalletVerifyTopupRequest,
    user: dict = Depends(require_auth),
):
    secret_key = _require_stripe_secret()
    user_id = str(user.get("sub") or "")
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
        raise HTTPException(status_code=400, detail="Unable to verify Stripe payment session")

    session = resp.json()
    metadata = session.get("metadata") or {}
    if metadata.get("user_id") != user_id or metadata.get("unlock_type") != "wallet_topup":
        raise HTTPException(status_code=403, detail="This wallet top-up session does not belong to your account")
    if session.get("payment_status") != "paid" or session.get("status") != "complete":
        raise HTTPException(status_code=402, detail="Payment has not been completed yet")

    amount_cents = int(session.get("amount_total") or metadata.get("amount_cents") or 0)
    if amount_cents < 100:
        raise HTTPException(status_code=400, detail="Invalid top-up payment amount")

    newly_credited, overview = credit_wallet_topup(user_id, session_id, amount_cents)
    return {
        "credited": True,
        "newly_credited": newly_credited,
        **overview,
    }


@router.post("/pay-unlock")
async def pay_quota_unlock_with_wallet(
    req: WalletPayUnlockRequest,
    user: dict = Depends(require_auth),
):
    user_id = str(user.get("sub") or "")
    return pay_unlock_from_wallet(user_id, unlock_type=req.unlock_type)
