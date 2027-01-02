from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

from app.core.pagination import paginate_items
from app.core.timezone_utils import format_portal_datetime, portal_day_key
from app.services.email_service import _simple_html, trigger_email_background
from app.services.quota_service import (
    get_monetization_config,
    grant_paid_batch,
    mask_email,
)
from app.services.seed_service import store

logger = logging.getLogger(__name__)


def get_wallet_policy(mon_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = mon_cfg or get_monetization_config()
    presets = cfg.get("wallet_preset_amounts_usd") or [10, 25, 50, 100]
    clean_presets = [
        round(float(x), 2)
        for x in presets
        if isinstance(x, (int, float)) and float(x) > 0
    ] or [10.0, 25.0, 50.0, 100.0]
    return {
        "wallet_enabled": bool(cfg.get("wallet_enabled", True)),
        "wallet_p2p_enabled": bool(cfg.get("wallet_p2p_enabled", True)),
        "wallet_topup_enabled": bool(cfg.get("wallet_topup_enabled", True)),
        "wallet_pay_for_unlocks_enabled": bool(cfg.get("wallet_pay_for_unlocks_enabled", True)),
        "wallet_min_transfer_usd": max(0.5, float(cfg.get("wallet_min_transfer_usd") or 1.0)),
        "wallet_max_transfer_usd": max(1.0, float(cfg.get("wallet_max_transfer_usd") or 500.0)),
        "wallet_daily_transfer_limit_usd": max(1.0, float(cfg.get("wallet_daily_transfer_limit_usd") or 1000.0)),
        "wallet_transfer_fee_pct": max(0.0, min(25.0, float(cfg.get("wallet_transfer_fee_pct") or 0.0))),
        "wallet_min_topup_usd": max(1.0, float(cfg.get("wallet_min_topup_usd") or 5.0)),
        "wallet_max_topup_usd": max(5.0, float(cfg.get("wallet_max_topup_usd") or 500.0)),
        "wallet_preset_amounts_usd": clean_presets[:8],
        "wallet_welcome_bonus_usd": max(0.0, float(cfg.get("wallet_welcome_bonus_usd") or 0.0)),
        "stripe_configured": bool(cfg.get("stripe_configured")),
    }


def _cents_to_usd(cents: int) -> float:
    return round(int(cents or 0) / 100.0, 2)


def _record_tx(tx: Dict[str, Any]) -> Dict[str, Any]:
    store.wallet_transactions.append(tx)
    if len(store.wallet_transactions) > 2500:
        store.wallet_transactions = store.wallet_transactions[-2500:]
    return tx


def _serialize_tx(tx: Dict[str, Any]) -> Dict[str, Any]:
    copy = dict(tx)
    copy["amount_usd"] = _cents_to_usd(int(copy.get("amount_cents") or 0))
    copy["fee_usd"] = _cents_to_usd(int(copy.get("fee_cents") or 0))
    copy["balance_after_usd"] = _cents_to_usd(int(copy.get("balance_after_cents") or 0))
    copy["created_at_display"] = format_portal_datetime(copy.get("created_at"))
    return copy


def get_or_create_wallet(user_id: str) -> Dict[str, Any]:
    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="User authentication required")
    wallets = store.wallets
    w = wallets.get(uid)
    now = datetime.now(timezone.utc)
    if not isinstance(w, dict):
        pol = get_wallet_policy()
        bonus_cents = int(round(pol["wallet_welcome_bonus_usd"] * 100))
        w = {
            "user_id": uid,
            "balance_cents": bonus_cents,
            "currency": "USD",
            "total_credited_cents": bonus_cents,
            "total_sent_cents": 0,
            "total_received_cents": 0,
            "total_spent_cents": 0,
            "is_frozen": False,
            "credited_sessions": [],
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
        wallets[uid] = w
        if bonus_cents > 0:
            _record_tx({
                "id": f"wtx_{uuid.uuid4().hex[:12]}",
                "user_id": uid,
                "type": "welcome_bonus",
                "direction": "in",
                "amount_cents": bonus_cents,
                "fee_cents": 0,
                "balance_after_cents": bonus_cents,
                "note": "HireADesi Wallet Welcome Bonus",
                "counterparty_id": None,
                "counterparty_name": "HireADesi",
                "counterparty_email": None,
                "reference_id": "welcome_bonus",
                "status": "completed",
                "created_at": now.isoformat(),
            })
        store.save_state(immediate=False, scope="core")
    return w


def _daily_sent_cents_est(user_id: str) -> int:
    today_est = portal_day_key()
    total = 0
    for tx in store.wallet_transactions:
        if tx.get("user_id") == user_id and tx.get("type") == "transfer_out" and tx.get("status") == "completed":
            if portal_day_key(tx.get("created_at")) == today_est:
                total += int(tx.get("amount_cents") or 0)
    return total


def get_wallet_overview(
    user_id: str,
    page: int = 1,
    limit: int = 20,
    tx_type: str = "all",
) -> Dict[str, Any]:
    w = get_or_create_wallet(user_id)
    pol = get_wallet_policy()
    daily_sent_cents = _daily_sent_cents_est(user_id)
    daily_limit_cents = int(round(pol["wallet_daily_transfer_limit_usd"] * 100))
    daily_rem_cents = max(0, daily_limit_cents - daily_sent_cents)

    type_filter = (tx_type or "all").strip().lower()
    user_txs = [
        tx for tx in reversed(store.wallet_transactions)
        if tx.get("user_id") == user_id
        and (
            type_filter in ("all", "")
            or tx.get("type") == type_filter
            or (type_filter == "sent" and tx.get("type") == "transfer_out")
            or (type_filter == "received" and tx.get("type") == "transfer_in")
        )
    ]
    paged, meta = paginate_items(user_txs, page, limit)
    return {
        "wallet": {
            "user_id": user_id,
            "currency": w.get("currency") or "USD",
            "balance_cents": int(w.get("balance_cents") or 0),
            "balance_usd": _cents_to_usd(int(w.get("balance_cents") or 0)),
            "total_credited_usd": _cents_to_usd(int(w.get("total_credited_cents") or 0)),
            "total_sent_usd": _cents_to_usd(int(w.get("total_sent_cents") or 0)),
            "total_received_usd": _cents_to_usd(int(w.get("total_received_cents") or 0)),
            "total_spent_usd": _cents_to_usd(int(w.get("total_spent_cents") or 0)),
            "daily_sent_usd": _cents_to_usd(daily_sent_cents),
            "daily_remaining_usd": _cents_to_usd(daily_rem_cents),
            "is_frozen": bool(w.get("is_frozen", False)),
            "updated_at": w.get("updated_at"),
            "updated_at_display": format_portal_datetime(w.get("updated_at")),
        },
        "config": pol,
        "transactions": [_serialize_tx(t) for t in paged],
        **meta,
    }


def search_wallet_recipients(caller_id: str, q: str = "", limit: int = 12) -> List[Dict[str, Any]]:
    needle = (q or "").strip().lower()
    digits_needle = re.sub(r"\D", "", needle)
    candidates: List[Dict[str, Any]] = []
    for u in store.users.values():
        uid = str(u.get("id") or "")
        if not uid or uid == caller_id:
            continue
        if not u.get("is_active", True) or u.get("role") in ("admin", "super_admin"):
            continue
        name = str(u.get("name") or "").strip()
        email = str(u.get("email") or "").strip()
        phone = str(u.get("phone") or "").strip()
        phone_digits = re.sub(r"\D", "", phone)
        if needle:
            matches = (
                needle in name.lower()
                or needle in email.lower()
                or (digits_needle and len(digits_needle) >= 4 and digits_needle in phone_digits)
            )
            if not matches:
                continue
        exact_email = bool(needle and "@" in needle and needle == email.lower())
        candidates.append({
            "id": uid,
            "name": name or "HireADesi Member",
            "email_hint": email if exact_email else mask_email(email),
            "role": u.get("role") or "job_seeker",
            "location": u.get("location") or "",
            "avatar_url": u.get("avatar_url"),
            "is_verified": bool(u.get("is_verified", False)),
        })
    candidates.sort(key=lambda c: (0 if c["is_verified"] else 1, c["name"].lower()))
    return candidates[: max(1, min(limit, 30))]


def _resolve_recipient_user(caller_id: str, identifier: str) -> Dict[str, Any]:
    raw = str(identifier or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Please enter or select a recipient user.")
    if raw in store.users:
        u = store.users[raw]
    else:
        low = raw.lower()
        digits = re.sub(r"\D", "", raw)
        u = None
        for cand in store.users.values():
            if str(cand.get("email") or "").strip().lower() == low:
                u = cand
                break
        if u is None and len(digits) >= 7:
            for cand in store.users.values():
                cand_d = re.sub(r"\D", "", str(cand.get("phone") or ""))
                if cand_d and (cand_d == digits or cand_d.endswith(digits[-10:])):
                    u = cand
                    break
    if not u:
        raise HTTPException(status_code=404, detail="Recipient account not found on HireADesi.")
    if str(u.get("id") or "") == caller_id:
        raise HTTPException(status_code=400, detail="You cannot send funds to your own wallet.")
    if not u.get("is_active", True) or u.get("role") in ("admin", "super_admin"):
        raise HTTPException(status_code=400, detail="Recipient account is not eligible for wallet transfers.")
    return u


def transfer_wallet_funds(
    sender_id: str,
    recipient_identifier: str,
    amount_usd: float,
    note: str = "",
) -> Dict[str, Any]:
    mon_cfg = get_monetization_config()
    pol = get_wallet_policy(mon_cfg)
    if not pol["wallet_enabled"]:
        raise HTTPException(status_code=403, detail="HireADesi Wallet is currently disabled by Administrator.")
    if not pol["wallet_p2p_enabled"]:
        raise HTTPException(status_code=403, detail="Peer-to-peer transfers are currently disabled by Administrator.")

    sender_user = store.users.get(sender_id)
    if not sender_user or not sender_user.get("is_active", True):
        raise HTTPException(status_code=403, detail="Sender account is inactive.")

    try:
        amount_clean = round(float(amount_usd), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Enter a valid dollar amount.")

    if amount_clean < pol["wallet_min_transfer_usd"] or amount_clean > pol["wallet_max_transfer_usd"]:
        raise HTTPException(
            status_code=400,
            detail=f"Transfer amount must be between ${pol['wallet_min_transfer_usd']:.2f} and ${pol['wallet_max_transfer_usd']:.2f}.",
        )

    recipient_user = _resolve_recipient_user(sender_id, recipient_identifier)
    recipient_id = str(recipient_user["id"])

    sender_wallet = get_or_create_wallet(sender_id)
    recipient_wallet = get_or_create_wallet(recipient_id)

    if sender_wallet.get("is_frozen"):
        raise HTTPException(status_code=403, detail="Your wallet is currently frozen. Please contact Support.")
    if recipient_wallet.get("is_frozen"):
        raise HTTPException(status_code=400, detail="Recipient wallet cannot accept transfers right now.")

    amount_cents = int(round(amount_clean * 100))
    fee_cents = int(round(amount_cents * (pol["wallet_transfer_fee_pct"] / 100.0)))
    total_debit_cents = amount_cents + fee_cents

    daily_sent = _daily_sent_cents_est(sender_id)
    daily_limit_cents = int(round(pol["wallet_daily_transfer_limit_usd"] * 100))
    if daily_sent + amount_cents > daily_limit_cents:
        rem = max(0.0, _cents_to_usd(daily_limit_cents - daily_sent))
        raise HTTPException(
            status_code=400,
            detail=f"Daily P2P transfer limit (${pol['wallet_daily_transfer_limit_usd']:.2f}) exceeded. Remaining today: ${rem:.2f}.",
        )

    if int(sender_wallet.get("balance_cents") or 0) < total_debit_cents:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient wallet balance (${_cents_to_usd(int(sender_wallet.get('balance_cents') or 0)):.2f} available, ${_cents_to_usd(total_debit_cents):.2f} needed). Please add funds first.",
        )

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    ref_id = f"p2p_{uuid.uuid4().hex[:12]}"
    clean_note = re.sub(r"\s+", " ", str(note or "")).strip()[:160]

    sender_wallet["balance_cents"] = int(sender_wallet.get("balance_cents") or 0) - total_debit_cents
    sender_wallet["total_sent_cents"] = int(sender_wallet.get("total_sent_cents") or 0) + amount_cents
    sender_wallet["updated_at"] = now_iso

    recipient_wallet["balance_cents"] = int(recipient_wallet.get("balance_cents") or 0) + amount_cents
    recipient_wallet["total_received_cents"] = int(recipient_wallet.get("total_received_cents") or 0) + amount_cents
    recipient_wallet["updated_at"] = now_iso

    tx_out = _record_tx({
        "id": f"wtx_{uuid.uuid4().hex[:12]}",
        "user_id": sender_id,
        "type": "transfer_out",
        "direction": "out",
        "amount_cents": amount_cents,
        "fee_cents": fee_cents,
        "balance_after_cents": sender_wallet["balance_cents"],
        "note": clean_note or f"Sent to {recipient_user.get('name') or 'Member'}",
        "counterparty_id": recipient_id,
        "counterparty_name": recipient_user.get("name") or "HireADesi Member",
        "counterparty_email": mask_email(recipient_user.get("email")),
        "reference_id": ref_id,
        "status": "completed",
        "created_at": now_iso,
    })

    _record_tx({
        "id": f"wtx_{uuid.uuid4().hex[:12]}",
        "user_id": recipient_id,
        "type": "transfer_in",
        "direction": "in",
        "amount_cents": amount_cents,
        "fee_cents": 0,
        "balance_after_cents": recipient_wallet["balance_cents"],
        "note": clean_note or f"Received from {sender_user.get('name') or 'Member'}",
        "counterparty_id": sender_id,
        "counterparty_name": sender_user.get("name") or "HireADesi Member",
        "counterparty_email": mask_email(sender_user.get("email")),
        "reference_id": ref_id,
        "status": "completed",
        "created_at": now_iso,
    })

    notif_id = f"notif_{uuid.uuid4().hex[:10]}"
    store.notifications[notif_id] = {
        "id": notif_id,
        "user_id": recipient_id,
        "actor_id": sender_id,
        "title": f"You received ${amount_clean:.2f}!",
        "message": f"{sender_user.get('name') or 'A member'} sent you ${amount_clean:.2f} via HireADesi Wallet." + (f" Note: {clean_note}" if clean_note else ""),
        "link": "/wallet",
        "is_read": False,
        "created_at": now,
    }

    if mon_cfg.get("email_notifications_enabled", True) and recipient_user.get("email"):
        import html as _html_mod
        safe_rec_name = _html_mod.escape(str(recipient_user.get("name") or "Member"))
        safe_sender_name = _html_mod.escape(str(sender_user.get("name") or "A HireADesi member"))
        safe_note_html = f"<p><strong>Note:</strong> {_html_mod.escape(clean_note)}</p>" if clean_note else ""
        trigger_email_background(
            to=recipient_user["email"],
            subject=f"You received ${amount_clean:.2f} on HireADesi Wallet",
            html=_simple_html(
                f"<h2>You Received ${amount_clean:.2f}</h2>"
                f"<p>Hi {safe_rec_name},</p>"
                f"<p><strong>{safe_sender_name}</strong> just sent you <strong>${amount_clean:.2f} USD</strong>.</p>"
                f"{safe_note_html}"
                f"<p>Your new Wallet balance is <strong>${_cents_to_usd(recipient_wallet['balance_cents']):.2f} USD</strong>.</p>"
            ),
        )

    store.save_state(immediate=True, scope="core")
    return {
        "status": "success",
        "reference_id": ref_id,
        "transaction": _serialize_tx(tx_out),
        "overview": get_wallet_overview(sender_id),
    }


def credit_wallet_topup(user_id: str, session_id: str, amount_cents: int) -> Tuple[bool, Dict[str, Any]]:
    """Idempotently credit wallet after verified Stripe top-up checkout session."""
    sid = str(session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="Missing Stripe session ID")
    w = get_or_create_wallet(user_id)
    credited = w.setdefault("credited_sessions", [])
    if sid in credited:
        return (False, get_wallet_overview(user_id))

    cents = max(100, int(amount_cents or 0))
    now_iso = datetime.now(timezone.utc).isoformat()
    w["balance_cents"] = int(w.get("balance_cents") or 0) + cents
    w["total_credited_cents"] = int(w.get("total_credited_cents") or 0) + cents
    w["updated_at"] = now_iso
    credited.append(sid)
    if len(credited) > 100:
        w["credited_sessions"] = credited[-100:]

    _record_tx({
        "id": f"wtx_{uuid.uuid4().hex[:12]}",
        "user_id": user_id,
        "type": "topup",
        "direction": "in",
        "amount_cents": cents,
        "fee_cents": 0,
        "balance_after_cents": w["balance_cents"],
        "note": "Added funds via Stripe",
        "counterparty_id": None,
        "counterparty_name": "Stripe Top-Up",
        "counterparty_email": None,
        "reference_id": sid,
        "status": "completed",
        "created_at": now_iso,
    })
    store.save_state(immediate=True, scope="core")
    return (True, get_wallet_overview(user_id))


def pay_unlock_from_wallet(user_id: str, unlock_type: str = "job") -> Dict[str, Any]:
    mon_cfg = get_monetization_config()
    pol = get_wallet_policy(mon_cfg)
    if not pol["wallet_enabled"] or not pol["wallet_pay_for_unlocks_enabled"]:
        raise HTTPException(status_code=403, detail="Paying with HireADesi Wallet is currently disabled.")

    u_type = unlock_type if unlock_type in ("candidate", "chat") else "job"
    price_usd = float(
        mon_cfg["candidate_unlock_price_usd"]
        if u_type == "candidate"
        else mon_cfg["chat_unlock_price_usd"]
        if u_type == "chat"
        else mon_cfg["job_unlock_price_usd"]
    )
    price_cents = int(round(price_usd * 100))

    w = get_or_create_wallet(user_id)
    if w.get("is_frozen"):
        raise HTTPException(status_code=403, detail="Your wallet is currently frozen.")
    if int(w.get("balance_cents") or 0) < price_cents:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient wallet balance (${_cents_to_usd(int(w.get('balance_cents') or 0)):.2f} available, ${price_usd:.2f} needed).",
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    ref_id = f"wunlock_{uuid.uuid4().hex[:12]}"
    w["balance_cents"] = int(w.get("balance_cents") or 0) - price_cents
    w["total_spent_cents"] = int(w.get("total_spent_cents") or 0) + price_cents
    w["updated_at"] = now_iso

    label = (
        "Candidate Contact Unlock Batch"
        if u_type == "candidate"
        else "Chat Partner Unlock Batch"
        if u_type == "chat"
        else "Job View Unlock Batch"
    )
    _record_tx({
        "id": f"wtx_{uuid.uuid4().hex[:12]}",
        "user_id": user_id,
        "type": "unlock_spend",
        "direction": "out",
        "amount_cents": price_cents,
        "fee_cents": 0,
        "balance_after_cents": w["balance_cents"],
        "note": f"Paid for {label} via Wallet",
        "counterparty_id": None,
        "counterparty_name": "HireADesi",
        "counterparty_email": None,
        "reference_id": ref_id,
        "status": "completed",
        "created_at": now_iso,
    })

    _newly, quota = grant_paid_batch(user_id, ref_id, price_cents, unlock_type=u_type)
    store.save_state(immediate=True, scope="core")
    return {
        "paid": True,
        "unlock_type": u_type,
        "quota": quota,
        "overview": get_wallet_overview(user_id),
    }


def admin_list_wallets(
    q: str = "",
    page: int = 1,
    limit: int = 20,
    tx_page: int = 1,
    tx_limit: int = 25,
) -> Dict[str, Any]:
    needle = (q or "").strip().lower()
    rows: List[Dict[str, Any]] = []
    total_held_cents = 0
    total_p2p_cents = 0
    total_topup_cents = 0

    for uid, u in store.users.items():
        if u.get("role") in ("admin", "super_admin"):
            continue
        w = store.wallets.get(uid) or {}
        bal_cents = int(w.get("balance_cents") or 0)
        sent_cents = int(w.get("total_sent_cents") or 0)
        recv_cents = int(w.get("total_received_cents") or 0)
        cred_cents = int(w.get("total_credited_cents") or 0)
        total_held_cents += bal_cents
        total_p2p_cents += sent_cents
        total_topup_cents += cred_cents

        name = str(u.get("name") or "")
        email = str(u.get("email") or "")
        if needle and needle not in name.lower() and needle not in email.lower() and needle not in uid.lower():
            continue
        rows.append({
            "user_id": uid,
            "name": name,
            "email": email,
            "role": u.get("role") or "job_seeker",
            "balance_usd": _cents_to_usd(bal_cents),
            "total_sent_usd": _cents_to_usd(sent_cents),
            "total_received_usd": _cents_to_usd(recv_cents),
            "total_credited_usd": _cents_to_usd(cred_cents),
            "total_spent_usd": _cents_to_usd(int(w.get("total_spent_cents") or 0)),
            "is_frozen": bool(w.get("is_frozen", False)),
            "updated_at": w.get("updated_at"),
            "updated_at_display": format_portal_datetime(w.get("updated_at")),
        })

    rows.sort(key=lambda r: (r["balance_usd"], r["total_sent_usd"], r["total_received_usd"]), reverse=True)
    paged_wallets, wallets_meta = paginate_items(rows, page, limit)

    all_txs = list(reversed(store.wallet_transactions))
    if needle:
        all_txs = [
            t for t in all_txs
            if needle in str(t.get("counterparty_name") or "").lower()
            or needle in str(t.get("note") or "").lower()
            or needle in str(t.get("user_id") or "").lower()
            or needle in str(store.users.get(t.get("user_id") or "", {}).get("name") or "").lower()
            or needle in str(store.users.get(t.get("user_id") or "", {}).get("email") or "").lower()
        ]
    paged_txs, txs_meta = paginate_items(all_txs, tx_page, tx_limit)
    enriched_txs = []
    for t in paged_txs:
        stx = _serialize_tx(t)
        owner = store.users.get(str(t.get("user_id") or "")) or {}
        stx["owner_name"] = owner.get("name") or "Unknown"
        stx["owner_email"] = owner.get("email") or ""
        enriched_txs.append(stx)

    return {
        "summary": {
            "total_wallets": len([u for u in store.users.values() if u.get("role") not in ("admin", "super_admin")]),
            "active_funded_wallets": sum(1 for w in store.wallets.values() if int(w.get("balance_cents") or 0) > 0),
            "total_balance_held_usd": _cents_to_usd(total_held_cents),
            "total_p2p_volume_usd": _cents_to_usd(total_p2p_cents),
            "total_topup_volume_usd": _cents_to_usd(total_topup_cents),
            "total_transactions": len(store.wallet_transactions),
        },
        "config": get_wallet_policy(),
        "wallets": paged_wallets,
        "wallets_pagination": wallets_meta,
        "transactions": enriched_txs,
        "transactions_pagination": txs_meta,
    }


def admin_adjust_wallet(
    user_id: str,
    amount_usd: float,
    action_type: str = "credit",
    reason: str = "Admin wallet adjustment",
    admin_email: str = "admin",
) -> Dict[str, Any]:
    if user_id not in store.users:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        amt = round(abs(float(amount_usd)), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid adjustment dollar amount")
    if amt <= 0 or amt > 10000:
        raise HTTPException(status_code=400, detail="Adjustment must be between $0.01 and $10,000")

    w = get_or_create_wallet(user_id)
    cents = int(round(amt * 100))
    act = (action_type or "credit").strip().lower()
    if act == "debit":
        if int(w.get("balance_cents") or 0) < cents:
            raise HTTPException(status_code=400, detail="Cannot debit more than current user wallet balance.")
        w["balance_cents"] = int(w.get("balance_cents") or 0) - cents
        tx_type = "admin_debit"
        direction = "out"
    else:
        w["balance_cents"] = int(w.get("balance_cents") or 0) + cents
        w["total_credited_cents"] = int(w.get("total_credited_cents") or 0) + cents
        tx_type = "admin_credit"
        direction = "in"

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    w["updated_at"] = now_iso
    clean_reason = re.sub(r"\s+", " ", str(reason or "Admin wallet adjustment")).strip()[:160]
    _record_tx({
        "id": f"wtx_{uuid.uuid4().hex[:12]}",
        "user_id": user_id,
        "type": tx_type,
        "direction": direction,
        "amount_cents": cents,
        "fee_cents": 0,
        "balance_after_cents": w["balance_cents"],
        "note": clean_reason,
        "counterparty_id": None,
        "counterparty_name": f"Admin ({admin_email})",
        "counterparty_email": admin_email,
        "reference_id": f"adm_{uuid.uuid4().hex[:8]}",
        "status": "completed",
        "created_at": now_iso,
    })

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "WALLET_ADMIN_DEBIT" if act == "debit" else "WALLET_ADMIN_CREDIT",
        "resource_type": "WALLET",
        "resource_id": user_id,
        "details": f"{act.upper()} ${amt:.2f} for {store.users[user_id].get('email')} ({clean_reason})",
        "timestamp": now,
    })
    store.save_state(immediate=True, scope="core")
    return get_wallet_overview(user_id)


def admin_set_wallet_freeze(user_id: str, frozen: bool, admin_email: str = "admin") -> Dict[str, Any]:
    if user_id not in store.users:
        raise HTTPException(status_code=404, detail="User not found")
    w = get_or_create_wallet(user_id)
    now = datetime.now(timezone.utc)
    w["is_frozen"] = bool(frozen)
    w["updated_at"] = now.isoformat()
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "WALLET_FROZEN" if frozen else "WALLET_UNFROZEN",
        "resource_type": "WALLET",
        "resource_id": user_id,
        "details": f"{'Froze' if frozen else 'Unfroze'} wallet for {store.users[user_id].get('email')}",
        "timestamp": now,
    })
    store.save_state(immediate=True, scope="core")
    return get_wallet_overview(user_id)
