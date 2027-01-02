from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.timezone_utils import get_portal_time_meta, normalize_portal_timezone
from app.services.seed_service import _default_monetization_config, store


_COOLDOWN_MULTIPLIERS = {"hours": 1, "days": 24, "weeks": 168}


def _normalize_cooldown(
    value: Any,
    unit: Any,
    hours: Any,
    default_hours: int = 24,
) -> Dict[str, Any]:
    """Normalize hours/days/weeks cooldown configuration and produce human labels."""
    clean_unit = str(unit or "").strip().lower()
    if clean_unit in ("hour", "hr", "hrs"):
        clean_unit = "hours"
    elif clean_unit in ("day", "d"):
        clean_unit = "days"
    elif clean_unit in ("week", "wk", "wks", "w"):
        clean_unit = "weeks"

    if clean_unit in _COOLDOWN_MULTIPLIERS and value is not None:
        val = max(0, int(value))
        total_hours = val * _COOLDOWN_MULTIPLIERS[clean_unit]
    else:
        raw_h = max(0, int(hours if hours is not None else default_hours))
        total_hours = raw_h
        if raw_h == 0:
            clean_unit = clean_unit if clean_unit in _COOLDOWN_MULTIPLIERS else "days"
            val = 0
        elif raw_h % 168 == 0:
            clean_unit = "weeks"
            val = raw_h // 168
        elif raw_h % 24 == 0:
            clean_unit = "days"
            val = raw_h // 24
        else:
            clean_unit = "hours"
            val = raw_h

    if total_hours <= 0 or val <= 0:
        label = "Paid Only"
        short_label = "Paid Only"
    elif clean_unit == "weeks":
        label = f"{val} {'Week' if val == 1 else 'Weeks'}"
        short_label = f"{val}w"
    elif clean_unit == "days":
        label = f"{val} {'Day' if val == 1 else 'Days'}"
        short_label = f"{val}d"
    else:
        label = f"{val} {'Hour' if val == 1 else 'Hours'}"
        short_label = f"{val}h"

    return {
        "hours": total_hours,
        "value": val,
        "unit": clean_unit if clean_unit in _COOLDOWN_MULTIPLIERS else "days",
        "label": label,
        "short_label": short_label,
    }


def _mask_secret(value: str) -> str:
    clean = (value or "").strip()
    if len(clean) <= 10:
        return "••••" if clean else ""
    return f"{clean[:7]}••••{clean[-4:]}"


def get_effective_stripe_secret() -> str:
    raw_cfg = getattr(store, "monetization_config", None) or {}
    if raw_cfg.get("stripe_enabled") is False:
        return ""
    admin_key = str(raw_cfg.get("stripe_secret_key") or "").strip()
    if admin_key.startswith("sk_"):
        return admin_key
    env_key = (settings.STRIPE_SECRET_KEY or "").strip()
    return env_key if env_key.startswith("sk_") else ""


def get_effective_stripe_webhook_secret() -> str:
    raw_cfg = getattr(store, "monetization_config", None) or {}
    if raw_cfg.get("stripe_enabled") is False:
        return ""
    admin_wh = str(raw_cfg.get("stripe_webhook_secret") or "").strip()
    if admin_wh:
        return admin_wh
    return (settings.STRIPE_WEBHOOK_SECRET or "").strip()


def get_effective_resend_api_key() -> str:
    raw_cfg = getattr(store, "monetization_config", None) or {}
    if raw_cfg.get("email_notifications_enabled") is False:
        return ""
    admin_rk = str(raw_cfg.get("resend_api_key") or "").strip()
    if admin_rk:
        return admin_rk
    return (settings.RESEND_API_KEY or "").strip()


def get_effective_resend_from_email() -> str:
    raw_cfg = getattr(store, "monetization_config", None) or {}
    custom_from = str(raw_cfg.get("resend_from_email") or "").strip()
    return custom_from or settings.RESEND_FROM_EMAIL


def get_monetization_config() -> Dict[str, Any]:
    """Return normalized backend monetization & platform policy settings (zero raw secrets exposed)."""
    base = _default_monetization_config()
    raw = getattr(store, "monetization_config", None) or {}
    merged = {**base, **raw}
    job_cd = _normalize_cooldown(
        merged.get("job_cooldown_value"),
        merged.get("job_cooldown_unit"),
        merged.get("job_cooldown_hours"),
        default_hours=base["job_cooldown_hours"],
    )
    cand_cd = _normalize_cooldown(
        merged.get("candidate_cooldown_value"),
        merged.get("candidate_cooldown_unit"),
        merged.get("candidate_cooldown_hours"),
        default_hours=base.get("candidate_cooldown_hours", 168),
    )
    chat_cd = _normalize_cooldown(
        merged.get("chat_cooldown_value"),
        merged.get("chat_cooldown_unit"),
        merged.get("chat_cooldown_hours"),
        default_hours=base.get("chat_cooldown_hours", 168),
    )
    admin_sk = str(raw.get("stripe_secret_key") or "").strip()
    env_sk = (settings.STRIPE_SECRET_KEY or "").strip()
    effective_sk = admin_sk if admin_sk.startswith("sk_") else (env_sk if env_sk.startswith("sk_") else "")
    admin_wh = str(raw.get("stripe_webhook_secret") or "").strip()
    env_wh = (settings.STRIPE_WEBHOOK_SECRET or "").strip()
    effective_wh = admin_wh or env_wh
    admin_rk = str(raw.get("resend_api_key") or "").strip()
    env_rk = (settings.RESEND_API_KEY or "").strip()
    effective_rk = admin_rk or env_rk
    email_enabled = bool(merged.get("email_notifications_enabled", True))
    stripe_enabled = bool(merged.get("stripe_enabled", True))
    stripe_source = "admin" if admin_sk.startswith("sk_") else ("env" if env_sk.startswith("sk_") else "none")
    auth_cms = (getattr(store, "site_content", None) or {}).get("auth_signup") or {}
    post_cms = (getattr(store, "site_content", None) or {}).get("post_job") or {}
    tz_meta = get_portal_time_meta(merged.get("portal_timezone"))

    return {
        "job_contact_free_visible": bool(merged.get("job_contact_free_visible", True)),
        "job_view_quota_enabled": bool(merged.get("job_view_quota_enabled", True)),
        "skill_based_free_jobs_enabled": bool(merged.get("skill_based_free_jobs_enabled", True)),
        "job_free_limit": max(1, int(merged.get("job_free_limit") or base["job_free_limit"])),
        "category_free_preview_limit": max(1, int(merged.get("category_free_preview_limit") or base.get("category_free_preview_limit", 9))),
        "job_unlock_price_usd": max(0.5, float(merged.get("job_unlock_price_usd") or base["job_unlock_price_usd"])),
        "job_cooldown_hours": job_cd["hours"],
        "job_cooldown_value": job_cd["value"],
        "job_cooldown_unit": job_cd["unit"],
        "job_cooldown_label": job_cd["label"],
        "job_cooldown_short_label": job_cd["short_label"],
        "job_free_refill_limit": max(-1, int(merged.get("job_free_refill_limit") if merged.get("job_free_refill_limit") is not None else base.get("job_free_refill_limit", 1))),
        "job_max_free_lifetime": max(0, int(merged.get("job_max_free_lifetime") if merged.get("job_max_free_lifetime") is not None else base.get("job_max_free_lifetime", 0))),
        "candidate_contact_free_visible": bool(merged.get("candidate_contact_free_visible", False)),
        "candidate_free_contact_limit": max(1, int(merged.get("candidate_free_contact_limit") or base["candidate_free_contact_limit"])),
        "candidate_unlock_price_usd": max(0.5, float(merged.get("candidate_unlock_price_usd") or base["candidate_unlock_price_usd"])),
        "candidate_cooldown_hours": cand_cd["hours"],
        "candidate_cooldown_value": cand_cd["value"],
        "candidate_cooldown_unit": cand_cd["unit"],
        "candidate_cooldown_label": cand_cd["label"],
        "candidate_cooldown_short_label": cand_cd["short_label"],
        "chat_partner_quota_enabled": bool(merged.get("chat_partner_quota_enabled", base.get("chat_partner_quota_enabled", True))),
        "chat_free_partner_limit": max(1, int(merged.get("chat_free_partner_limit") or base.get("chat_free_partner_limit", 10))),
        "chat_free_message_limit": max(1, int(merged.get("chat_free_message_limit") or 4)),
        "chat_unlock_price_usd": max(0.5, float(merged.get("chat_unlock_price_usd") or base.get("chat_unlock_price_usd", 10.0))),
        "chat_paid_unlock_enabled": bool(merged.get("chat_paid_unlock_enabled", base.get("chat_paid_unlock_enabled", True))),
        "chat_cooldown_hours": chat_cd["hours"],
        "chat_cooldown_value": chat_cd["value"],
        "chat_cooldown_unit": chat_cd["unit"],
        "chat_cooldown_label": chat_cd["label"],
        "chat_cooldown_short_label": chat_cd["short_label"],
        # Payment gateway status (safe masked representation)
        "stripe_enabled": stripe_enabled,
        "stripe_configured": bool(stripe_enabled and effective_sk.startswith("sk_")),
        "stripe_mode": str(merged.get("stripe_mode") or ("live" if effective_sk.startswith("sk_live_") else "test")),
        "stripe_publishable_key": str(merged.get("stripe_publishable_key") or ""),
        "stripe_secret_masked": _mask_secret(effective_sk),
        "stripe_webhook_configured": bool(stripe_enabled and effective_wh),
        "stripe_webhook_masked": _mask_secret(effective_wh),
        "stripe_source": stripe_source,
        # Job Apply, Role Popup & Anti-Spam Admin Policies (synced with CMS)
        "allow_job_apply_enabled": bool(merged.get("allow_job_apply_enabled", True)),
        "allow_employer_apply_jobs": bool(
            merged.get("allow_employer_apply_jobs")
            if "allow_employer_apply_jobs" in raw
            else auth_cms.get("allow_employer_apply_jobs", True)
        ),
        "allow_job_seeker_post_job": bool(
            merged.get("allow_job_seeker_post_job")
            if "allow_job_seeker_post_job" in raw
            else auth_cms.get("allow_job_seeker_post_job", True)
        ),
        "allow_dual_role_mode": bool(
            merged.get("allow_dual_role_mode")
            if "allow_dual_role_mode" in raw
            else auth_cms.get("allow_dual_role_mode", True)
        ),
        "force_role_popup_on_login": bool(
            merged.get("force_role_popup_on_login")
            if "force_role_popup_on_login" in raw
            else auth_cms.get("force_role_popup_on_login", True)
        ),
        "force_role_popup_on_signup": bool(
            merged.get("force_role_popup_on_signup")
            if "force_role_popup_on_signup" in raw
            else auth_cms.get("force_role_popup_on_signup", True)
        ),
        "job_post_cooldown_minutes": max(
            0,
            int(
                merged.get("job_post_cooldown_minutes")
                if "job_post_cooldown_minutes" in raw and merged.get("job_post_cooldown_minutes") is not None
                else post_cms.get("job_post_cooldown_minutes", 3)
            ),
        ),
        "job_description_min_words": max(
            1,
            int(
                merged.get("job_description_min_words")
                if "job_description_min_words" in raw and merged.get("job_description_min_words") is not None
                else post_cms.get("job_description_min_words", 7)
            ),
        ),
        "job_description_min_chars": max(
            10,
            int(
                merged.get("job_description_min_chars")
                if "job_description_min_chars" in raw and merged.get("job_description_min_chars") is not None
                else post_cms.get("job_description_min_chars", 50)
            ),
        ),
        "auto_approve_jobs": bool(merged.get("auto_approve_jobs", True)),
        "email_notifications_enabled": email_enabled,
        "resend_from_email": str(merged.get("resend_from_email") or settings.RESEND_FROM_EMAIL),
        "resend_configured": bool(email_enabled and effective_rk),
        "resend_key_masked": _mask_secret(effective_rk),
        # Enterprise Command Center Controls
        "maintenance_mode_enabled": bool(merged.get("maintenance_mode_enabled", False)),
        "maintenance_message": str(merged.get("maintenance_message") or base.get("maintenance_message", "")),
        "announcement_bar_enabled": bool(merged.get("announcement_bar_enabled", False)),
        "announcement_bar_text": str(merged.get("announcement_bar_text") or base.get("announcement_bar_text", "")),
        "announcement_bar_cta_label": str(merged.get("announcement_bar_cta_label") or base.get("announcement_bar_cta_label", "Browse Jobs")),
        "announcement_bar_cta_href": str(merged.get("announcement_bar_cta_href") or "/jobs"),
        "announcement_bar_bg": str(merged.get("announcement_bar_bg") or "#17324D"),
        "ai_resume_ocr_enabled": bool(merged.get("ai_resume_ocr_enabled", True)),
        "ai_job_match_scoring_enabled": bool(merged.get("ai_job_match_scoring_enabled", True)),
        "ai_duplicate_job_detector_enabled": bool(merged.get("ai_duplicate_job_detector_enabled", True)),
        "ai_spam_moderation_enabled": bool(merged.get("ai_spam_moderation_enabled", True)),
        "employer_kyc_verification_required": bool(merged.get("employer_kyc_verification_required", False)),
        "featured_jobs_enabled": bool(merged.get("featured_jobs_enabled", True)),
        "featured_job_price_usd": max(1.0, float(merged.get("featured_job_price_usd") or 29.0)),
        "default_job_expiry_days": max(0, int(merged.get("default_job_expiry_days") if merged.get("default_job_expiry_days") is not None else 0)),
        "max_applications_per_job": max(0, int(merged.get("max_applications_per_job") if merged.get("max_applications_per_job") is not None else 0)),
        "early_applicant_threshold": max(1, int(merged.get("early_applicant_threshold") or 10)),
        "portal_timezone": tz_meta["portal_timezone"],
        "portal_timezone_abbr": tz_meta["portal_timezone_abbr"],
        "portal_timezone_label": tz_meta["portal_timezone_label"],
        "portal_current_time": tz_meta["portal_current_time"],
        "portal_utc_offset": tz_meta["portal_utc_offset"],
        "available_timezones": tz_meta["available_timezones"],
        "wallet_enabled": bool(merged.get("wallet_enabled", True)),
        "wallet_p2p_enabled": bool(merged.get("wallet_p2p_enabled", True)),
        "wallet_topup_enabled": bool(merged.get("wallet_topup_enabled", True)),
        "wallet_pay_for_unlocks_enabled": bool(merged.get("wallet_pay_for_unlocks_enabled", True)),
        "wallet_min_transfer_usd": max(0.5, float(merged.get("wallet_min_transfer_usd") or 1.0)),
        "wallet_max_transfer_usd": max(1.0, float(merged.get("wallet_max_transfer_usd") or 500.0)),
        "wallet_daily_transfer_limit_usd": max(1.0, float(merged.get("wallet_daily_transfer_limit_usd") or 1000.0)),
        "wallet_transfer_fee_pct": max(0.0, min(25.0, float(merged.get("wallet_transfer_fee_pct") or 0.0))),
        "wallet_min_topup_usd": max(1.0, float(merged.get("wallet_min_topup_usd") or 5.0)),
        "wallet_max_topup_usd": max(5.0, float(merged.get("wallet_max_topup_usd") or 500.0)),
        "wallet_preset_amounts_usd": list(merged.get("wallet_preset_amounts_usd") or [10, 25, 50, 100]),
        "wallet_welcome_bonus_usd": max(0.0, float(merged.get("wallet_welcome_bonus_usd") or 0.0)),
        "updated_at": merged.get("updated_at"),
        "updated_by": merged.get("updated_by"),
    }


def update_monetization_config(updates: Dict[str, Any], admin_email: str = "admin") -> Dict[str, Any]:
    """Persist monetization, payment gateway & portal policy settings from Admin panel."""
    raw_stored = dict(getattr(store, "monetization_config", None) or _default_monetization_config())
    cur = get_monetization_config()
    for k in (
        "job_contact_free_visible",
        "job_view_quota_enabled",
        "skill_based_free_jobs_enabled",
        "job_free_limit",
        "category_free_preview_limit",
        "job_unlock_price_usd",
        "job_cooldown_hours",
        "job_cooldown_value",
        "job_cooldown_unit",
        "job_free_refill_limit",
        "job_max_free_lifetime",
        "candidate_contact_free_visible",
        "candidate_free_contact_limit",
        "candidate_unlock_price_usd",
        "candidate_cooldown_hours",
        "candidate_cooldown_value",
        "candidate_cooldown_unit",
        "chat_partner_quota_enabled",
        "chat_free_partner_limit",
        "chat_free_message_limit",
        "chat_unlock_price_usd",
        "chat_paid_unlock_enabled",
        "chat_cooldown_hours",
        "chat_cooldown_value",
        "chat_cooldown_unit",
        "stripe_enabled",
        "stripe_mode",
        "stripe_publishable_key",
        "allow_job_apply_enabled",
        "allow_employer_apply_jobs",
        "allow_job_seeker_post_job",
        "allow_dual_role_mode",
        "force_role_popup_on_login",
        "force_role_popup_on_signup",
        "job_post_cooldown_minutes",
        "job_description_min_words",
        "job_description_min_chars",
        "auto_approve_jobs",
        "email_notifications_enabled",
        "resend_from_email",
        "maintenance_mode_enabled",
        "maintenance_message",
        "announcement_bar_enabled",
        "announcement_bar_text",
        "announcement_bar_cta_label",
        "announcement_bar_cta_href",
        "announcement_bar_bg",
        "ai_resume_ocr_enabled",
        "ai_job_match_scoring_enabled",
        "ai_duplicate_job_detector_enabled",
        "ai_spam_moderation_enabled",
        "employer_kyc_verification_required",
        "featured_jobs_enabled",
        "featured_job_price_usd",
        "default_job_expiry_days",
        "max_applications_per_job",
        "early_applicant_threshold",
        "portal_timezone",
        "wallet_enabled",
        "wallet_p2p_enabled",
        "wallet_topup_enabled",
        "wallet_pay_for_unlocks_enabled",
        "wallet_min_transfer_usd",
        "wallet_max_transfer_usd",
        "wallet_daily_transfer_limit_usd",
        "wallet_transfer_fee_pct",
        "wallet_min_topup_usd",
        "wallet_max_topup_usd",
        "wallet_preset_amounts_usd",
        "wallet_welcome_bonus_usd",
    ):
        if k in updates and updates[k] is not None:
            val = normalize_portal_timezone(str(updates[k])) if k == "portal_timezone" else updates[k]
            raw_stored[k] = val
            cur[k] = val

    # Store secrets ONLY when a real new value (non-masked) is explicitly supplied
    new_sk = str(updates.get("stripe_secret_key") or "").strip()
    if new_sk and "••••" not in new_sk:
        raw_stored["stripe_secret_key"] = new_sk
        raw_stored["stripe_mode"] = "live" if new_sk.startswith("sk_live_") else "test"
    elif updates.get("clear_stripe_secret") is True:
        raw_stored["stripe_secret_key"] = ""

    new_wh = str(updates.get("stripe_webhook_secret") or "").strip()
    if new_wh and "••••" not in new_wh:
        raw_stored["stripe_webhook_secret"] = new_wh
    elif updates.get("clear_stripe_webhook_secret") is True:
        raw_stored["stripe_webhook_secret"] = ""

    new_rk = str(updates.get("resend_api_key") or "").strip()
    if new_rk and "••••" not in new_rk:
        raw_stored["resend_api_key"] = new_rk

    # Preserve existing digest_policy if present
    if isinstance(raw_stored.get("digest_policy"), dict):
        pass

    # Recompute normalized job & candidate cooldowns cleanly whether caller passed unit+value or hours
    has_job_uv = updates.get("job_cooldown_unit") is not None or updates.get("job_cooldown_value") is not None
    job_cd = _normalize_cooldown(
        cur.get("job_cooldown_value") if has_job_uv else None,
        cur.get("job_cooldown_unit") if has_job_uv else None,
        cur.get("job_cooldown_hours"),
        default_hours=24,
    )
    raw_stored["job_cooldown_hours"] = job_cd["hours"]
    raw_stored["job_cooldown_value"] = job_cd["value"]
    raw_stored["job_cooldown_unit"] = job_cd["unit"]

    has_cand_uv = updates.get("candidate_cooldown_unit") is not None or updates.get("candidate_cooldown_value") is not None
    cand_cd = _normalize_cooldown(
        cur.get("candidate_cooldown_value") if has_cand_uv else None,
        cur.get("candidate_cooldown_unit") if has_cand_uv else None,
        cur.get("candidate_cooldown_hours"),
        default_hours=168,
    )
    raw_stored["candidate_cooldown_hours"] = cand_cd["hours"]
    raw_stored["candidate_cooldown_value"] = cand_cd["value"]
    raw_stored["candidate_cooldown_unit"] = cand_cd["unit"]

    has_chat_uv = updates.get("chat_cooldown_unit") is not None or updates.get("chat_cooldown_value") is not None
    chat_cd = _normalize_cooldown(
        cur.get("chat_cooldown_value") if has_chat_uv else None,
        cur.get("chat_cooldown_unit") if has_chat_uv else None,
        cur.get("chat_cooldown_hours"),
        default_hours=168,
    )
    raw_stored["chat_cooldown_hours"] = chat_cd["hours"]
    raw_stored["chat_cooldown_value"] = chat_cd["value"]
    raw_stored["chat_cooldown_unit"] = chat_cd["unit"]
    raw_stored["weekly_10_policy_applied"] = True

    # Sync overlapping role/apply/anti-spam rules into site_content so frontend /content reflects them live
    if not isinstance(getattr(store, "site_content", None), dict):
        store.site_content = {}
    auth_cms = dict(store.site_content.get("auth_signup") or {})
    for ak in (
        "allow_employer_apply_jobs",
        "allow_job_seeker_post_job",
        "allow_dual_role_mode",
        "force_role_popup_on_login",
        "force_role_popup_on_signup",
    ):
        if ak in updates and updates[ak] is not None:
            auth_cms[ak] = bool(updates[ak])
    if auth_cms:
        store.site_content["auth_signup"] = auth_cms

    post_cms = dict(store.site_content.get("post_job") or {})
    post_changed = False
    if "job_post_cooldown_minutes" in updates and updates["job_post_cooldown_minutes"] is not None:
        mins_val = max(0, int(updates["job_post_cooldown_minutes"]))
        post_cms["job_post_cooldown_minutes"] = mins_val
        post_cms["post_cooldown_seconds"] = mins_val * 60
        post_changed = True
    if "job_description_min_words" in updates and updates["job_description_min_words"] is not None:
        w_val = max(1, int(updates["job_description_min_words"]))
        post_cms["job_description_min_words"] = w_val
        post_cms["min_description_words"] = w_val
        post_changed = True
    if "job_description_min_chars" in updates and updates["job_description_min_chars"] is not None:
        c_val = max(1, int(updates["job_description_min_chars"]))
        post_cms["job_description_min_chars"] = c_val
        post_cms["min_description_length"] = c_val
        post_changed = True
    if post_cms:
        store.site_content["post_job"] = post_cms
    if post_changed:
        try:
            from app.routers.content import cache as content_cache
            from app.core.cache_gateway import gateway_cache
            cur_post_sec = dict(content_cache.sections.get("post_job") or {})
            cur_post_sec.update(post_cms)
            content_cache.sections["post_job"] = cur_post_sec
            content_cache.write_file()
            gateway_cache.invalidate_prefix("/api/v1/content")
        except Exception:
            pass

    now_iso = datetime.now(timezone.utc).isoformat()
    raw_stored["updated_at"] = now_iso
    raw_stored["updated_by"] = admin_email
    store.monetization_config = raw_stored
    store.audit_logs.append({
        "id": f"mon_{int(datetime.now(timezone.utc).timestamp())}",
        "admin_email": admin_email,
        "action": "UPDATE_MONETIZATION_CONFIG",
        "resource_type": "SETTINGS",
        "resource_id": "monetization_config",
        "details": (
            f"CandidateContactFree={raw_stored.get('candidate_contact_free_visible')} (limit={raw_stored.get('candidate_free_contact_limit')}), "
            f"JobLimit={raw_stored.get('job_free_limit')}, ApplyEnabled={raw_stored.get('allow_job_apply_enabled')}, "
            f"StripeEnabled={raw_stored.get('stripe_enabled')}"
        ),
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state(immediate=True, scope="core")
    try:
        from app.core.cache_gateway import gateway_cache

        gateway_cache.invalidate_prefixes(
            "/api/v1/billing/monetization-config",
            "/api/v1/content",
            "/api/v1/jobs",
        )
    except Exception:
        pass
    return get_monetization_config()


def mask_phone(phone: Optional[str]) -> str:
    raw = (phone or "").strip()
    if not raw:
        return ""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) >= 4:
        return f"***-***-{digits[-4:]}"
    return "Locked"


def mask_email(email: Optional[str]) -> str:
    raw = (email or "").strip()
    if "@" not in raw:
        return "Locked"
    local, dom = raw.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{dom}"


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
    cfg = get_monetization_config()
    batch_limit = cfg["job_free_limit"]
    q = user.get("job_quota")
    if not isinstance(q, dict):
        q = {
            "unlocked_job_ids": [],
            "credits_remaining": batch_limit,
            "max_unlocked_page": 1,
            "free_refills_used": 0,
            "cooldown_until": None,
            "total_paid_unlocks": 0,
            "stripe_sessions": {},
        }
        user["job_quota"] = q
    else:
        q.setdefault("unlocked_job_ids", [])
        if q.get("credits_remaining") is None:
            q["credits_remaining"] = batch_limit
        if q.get("max_unlocked_page") is None:
            q["max_unlocked_page"] = 1
        if q.get("free_refills_used") is None:
            q["free_refills_used"] = 0
        q.setdefault("cooldown_until", None)
        q.setdefault("total_paid_unlocks", 0)
        if not isinstance(q.get("stripe_sessions"), dict):
            q["stripe_sessions"] = {}
    return q


def ensure_candidate_quota_record(user: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure employer dict has a valid persistent candidate contact unlock quota."""
    cfg = get_monetization_config()
    cq = user.get("candidate_quota")
    if not isinstance(cq, dict):
        cq = {
            "unlocked_candidate_ids": [],
            "credits_remaining": cfg["candidate_free_contact_limit"],
            "cooldown_until": None,
            "total_paid_unlocks": 0,
            "stripe_sessions": {},
            "credit_lots": [{"source": "free", "remaining": cfg["candidate_free_contact_limit"]}],
            "credit_lots_initialized": True,
            "access_grants": {},
        }
        user["candidate_quota"] = cq
    else:
        cq.setdefault("unlocked_candidate_ids", [])
        if cq.get("credits_remaining") is None:
            cq["credits_remaining"] = cfg["candidate_free_contact_limit"]
        cq.setdefault("cooldown_until", None)
        cq.setdefault("total_paid_unlocks", 0)
        if not isinstance(cq.get("stripe_sessions"), dict):
            cq["stripe_sessions"] = {}
    return cq


def _refresh_candidate_cooldown_if_expired(cq: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Optionally refill candidate contact credits only if Admin sets candidate_cooldown_hours > 0."""
    cfg = get_monetization_config()
    if cfg["candidate_cooldown_hours"] <= 0:
        return False
    now = now or datetime.now(timezone.utc)
    cooldown_dt = _parse_iso(cq.get("cooldown_until"))
    if cooldown_dt is not None and now >= cooldown_dt:
        if int(cq.get("credits_remaining", 0)) <= 0:
            cq["credits_remaining"] = cfg["candidate_free_contact_limit"]
        cq["cooldown_until"] = None
        return True
    return False


def get_candidate_quota_status(user_id: str) -> Dict[str, Any]:
    cfg = get_monetization_config()
    now = datetime.now(timezone.utc)
    user = store.users.get(user_id)
    cq = ensure_candidate_quota_record(user) if user else {"unlocked_candidate_ids": [], "credits_remaining": cfg["candidate_free_contact_limit"], "cooldown_until": None, "total_paid_unlocks": 0}
    if user and _refresh_candidate_cooldown_if_expired(cq, now):
        store.save_state(immediate=False, scope="core")
    cooldown_dt = _parse_iso(cq.get("cooldown_until"))
    seconds_remaining = max(0, int((cooldown_dt - now).total_seconds())) if cooldown_dt and cooldown_dt > now else 0
    credits_remaining = max(0, int(cq.get("credits_remaining", 0)))
    batch_size = cfg["candidate_free_contact_limit"]
    return {
        "free_visible": cfg["candidate_contact_free_visible"],
        "credits_remaining": credits_remaining,
        "credits_used": max(0, batch_size - credits_remaining),
        "batch_size": batch_size,
        "unlocked_count": len(cq.get("unlocked_candidate_ids") or []),
        "unlocked_candidate_ids": list(cq.get("unlocked_candidate_ids") or []),
        "unlock_price_usd": cfg["candidate_unlock_price_usd"],
        "cooldown_hours": cfg["candidate_cooldown_hours"],
        "cooldown_value": cfg["candidate_cooldown_value"],
        "cooldown_unit": cfg["candidate_cooldown_unit"],
        "cooldown_label": cfg["candidate_cooldown_label"],
        "cooldown_short_label": cfg["candidate_cooldown_short_label"],
        "cooldown_until": cq.get("cooldown_until"),
        "seconds_remaining": seconds_remaining,
        "is_locked": (not cfg["candidate_contact_free_visible"]) and credits_remaining <= 0,
        "total_paid_unlocks": int(cq.get("total_paid_unlocks", 0)),
        "stripe_configured": bool(get_effective_stripe_secret()),
    }


def unlock_candidate_for_employer(employer_id: str, candidate_id: str, employer_role: str) -> Tuple[bool, bool, Dict[str, Any]]:
    cfg = get_monetization_config()
    now = datetime.now(timezone.utc)
    user = store.users.get(employer_id)
    if not user:
        return False, False, get_candidate_quota_status(employer_id)
    if cfg["candidate_contact_free_visible"] or employer_role in ("admin", "super_admin"):
        return True, True, get_candidate_quota_status(employer_id)
    cq = ensure_candidate_quota_record(user)
    if candidate_id in cq["unlocked_candidate_ids"]:
        return True, True, get_candidate_quota_status(employer_id)
    changed = _refresh_candidate_cooldown_if_expired(cq, now)
    credits = max(0, int(cq.get("credits_remaining", 0)))
    if credits > 0:
        from app.services.profile_access_audit import consume_credit
        grant = consume_credit(cq)
        cq.setdefault("access_grants", {})[candidate_id] = grant
        cq["unlocked_candidate_ids"].append(candidate_id)
        credits -= 1
        cq["credits_remaining"] = credits
        if credits == 0 and cfg["candidate_cooldown_hours"] > 0 and not cq.get("cooldown_until"):
            cq["cooldown_until"] = (now + timedelta(hours=cfg["candidate_cooldown_hours"])).isoformat()
        store.save_state(immediate=False, scope="core")
        return True, False, get_candidate_quota_status(employer_id)
    if changed:
        store.save_state(immediate=False, scope="core")
    return False, False, get_candidate_quota_status(employer_id)


def ensure_chat_quota_record(user: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure user dict has persistent chat_quota tracking unique chat partners (backfilling existing conversations)."""
    cfg = get_monetization_config()
    chat_limit = cfg["chat_free_partner_limit"]
    user_id = str(user.get("id") or "")
    chq = user.get("chat_quota")
    if not isinstance(chq, dict):
        seen: List[str] = []
        if user_id:
            for conv in store.conversations.values():
                participants = conv.get("participants") or []
                if user_id not in participants:
                    continue
                other_id = next((pid for pid in participants if pid and pid != user_id), None)
                if not other_id or other_id in seen:
                    continue
                other_role = (store.users.get(other_id) or {}).get("role") or "job_seeker"
                if other_role in ("admin", "super_admin"):
                    continue
                seen.append(other_id)
        rem = max(0, chat_limit - len(seen))
        chq = {
            "unlocked_partner_ids": seen,
            "credits_remaining": rem,
            "cooldown_until": (datetime.now(timezone.utc) + timedelta(hours=cfg["chat_cooldown_hours"])).isoformat()
            if rem == 0 and cfg["chat_cooldown_hours"] > 0
            else None,
            "total_paid_unlocks": 0,
            "stripe_sessions": {},
        }
        user["chat_quota"] = chq
    else:
        chq.setdefault("unlocked_partner_ids", [])
        if chq.get("credits_remaining") is None:
            chq["credits_remaining"] = max(0, chat_limit - len(chq["unlocked_partner_ids"]))
        chq.setdefault("cooldown_until", None)
        chq.setdefault("total_paid_unlocks", 0)
        if not isinstance(chq.get("stripe_sessions"), dict):
            chq["stripe_sessions"] = {}
    return chq


def _refresh_chat_cooldown_if_expired(chq: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Reset weekly chat quota when chat cooldown window expires."""
    cfg = get_monetization_config()
    if cfg["chat_cooldown_hours"] <= 0:
        return False
    now = now or datetime.now(timezone.utc)
    cooldown_dt = _parse_iso(chq.get("cooldown_until"))
    if cooldown_dt is not None and now >= cooldown_dt:
        if int(chq.get("credits_remaining", 0)) <= 0:
            chq["credits_remaining"] = cfg["chat_free_partner_limit"]
        chq["cooldown_until"] = None
        return True
    return False


def get_chat_quota_status(user_id: str) -> Dict[str, Any]:
    cfg = get_monetization_config()
    now = datetime.now(timezone.utc)
    user = store.users.get(user_id)
    batch_size = cfg["chat_free_partner_limit"]
    if not user:
        return {
            "quota_enabled": cfg["chat_partner_quota_enabled"],
            "credits_remaining": batch_size,
            "credits_used": 0,
            "batch_size": batch_size,
            "unlocked_count": 0,
            "unlocked_partner_ids": [],
            "unlock_price_usd": cfg["chat_unlock_price_usd"],
            "paid_unlock_enabled": cfg["chat_paid_unlock_enabled"],
            "cooldown_hours": cfg["chat_cooldown_hours"],
            "cooldown_value": cfg["chat_cooldown_value"],
            "cooldown_unit": cfg["chat_cooldown_unit"],
            "cooldown_label": cfg["chat_cooldown_label"],
            "cooldown_short_label": cfg["chat_cooldown_short_label"],
            "cooldown_until": None,
            "seconds_remaining": 0,
            "is_locked": False,
            "total_paid_unlocks": 0,
            "stripe_configured": bool(get_effective_stripe_secret()),
        }
    chq = ensure_chat_quota_record(user)
    if _refresh_chat_cooldown_if_expired(chq, now):
        store.save_state(immediate=False, scope="core")
    cooldown_dt = _parse_iso(chq.get("cooldown_until"))
    seconds_remaining = max(0, int((cooldown_dt - now).total_seconds())) if cooldown_dt and cooldown_dt > now else 0
    total_paid = int(chq.get("total_paid_unlocks", 0))
    credits_remaining = max(0, int(chq.get("credits_remaining", 0)))
    unlocked_count = len(chq.get("unlocked_partner_ids") or [])
    credits_used = min(batch_size, max(0, batch_size - credits_remaining))
    return {
        "quota_enabled": cfg["chat_partner_quota_enabled"],
        "credits_remaining": credits_remaining,
        "credits_used": credits_used,
        "batch_size": batch_size,
        "unlocked_count": unlocked_count,
        "unlocked_partner_ids": list(chq.get("unlocked_partner_ids") or []),
        "unlock_price_usd": cfg["chat_unlock_price_usd"],
        "paid_unlock_enabled": cfg["chat_paid_unlock_enabled"],
        "cooldown_hours": cfg["chat_cooldown_hours"],
        "cooldown_value": cfg["chat_cooldown_value"],
        "cooldown_unit": cfg["chat_cooldown_unit"],
        "cooldown_label": cfg["chat_cooldown_label"],
        "cooldown_short_label": cfg["chat_cooldown_short_label"],
        "cooldown_until": chq.get("cooldown_until"),
        "seconds_remaining": seconds_remaining,
        "is_locked": cfg["chat_partner_quota_enabled"] and credits_remaining <= 0,
        "total_paid_unlocks": total_paid,
        "stripe_configured": bool(get_effective_stripe_secret()),
    }


def can_access_chat_partner(user_id: str, partner_id: str, user_role: str) -> Tuple[bool, bool, Dict[str, Any]]:
    """Read-only check whether user can chat with partner_id without consuming a slot yet."""
    cfg = get_monetization_config()
    user = store.users.get(user_id)
    if not user or not partner_id:
        return False, False, get_chat_quota_status(user_id)
    partner_role = (store.users.get(partner_id) or {}).get("role") or "job_seeker"
    if (
        not cfg["chat_partner_quota_enabled"]
        or user_role in ("admin", "super_admin")
        or partner_role in ("admin", "super_admin")
        or user_id == partner_id
    ):
        return True, True, get_chat_quota_status(user_id)
    chq = ensure_chat_quota_record(user)
    if partner_id in chq["unlocked_partner_ids"]:
        return True, True, get_chat_quota_status(user_id)
    _refresh_chat_cooldown_if_expired(chq)
    credits = max(0, int(chq.get("credits_remaining", 0)))
    return credits > 0, False, get_chat_quota_status(user_id)


def access_chat_partner_for_user(user_id: str, partner_id: str, user_role: str) -> Tuple[bool, bool, Dict[str, Any]]:
    """Check & consume 1 unique chat partner slot when messaging a new partner (weekly cycle)."""
    cfg = get_monetization_config()
    now = datetime.now(timezone.utc)
    allowed, already_unlocked, status = can_access_chat_partner(user_id, partner_id, user_role)
    if not allowed or already_unlocked:
        return allowed, already_unlocked, status
    user = store.users.get(user_id)
    if not user:
        return False, False, status
    chq = ensure_chat_quota_record(user)
    credits = max(0, int(chq.get("credits_remaining", 0)))
    if credits > 0:
        chq["unlocked_partner_ids"].append(partner_id)
        credits -= 1
        chq["credits_remaining"] = credits
        if credits == 0 and cfg["chat_cooldown_hours"] > 0 and not chq.get("cooldown_until"):
            chq["cooldown_until"] = (now + timedelta(hours=cfg["chat_cooldown_hours"])).isoformat()
        store.save_state(immediate=False, scope="core")
        return True, False, get_chat_quota_status(user_id)
    return False, False, get_chat_quota_status(user_id)


def _compute_free_allowance_state(q: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Compute lifetime free refills and cumulative free job view allowance cleanly."""
    batch_size = max(1, int(cfg.get("job_free_limit", 9)))
    max_refills = int(cfg.get("job_free_refill_limit", 1))
    cooldown_hours = max(0, int(cfg.get("job_cooldown_hours", 24)))
    paid_unlocks = max(0, int(q.get("total_paid_unlocks", 0)))
    unlocked_count = len(q.get("unlocked_job_ids") or [])
    free_jobs_used = max(0, unlocked_count - (paid_unlocks * batch_size))
    stored_refills = max(0, int(q.get("free_refills_used", 0)))
    implied_page_refills = max(0, int(q.get("max_unlocked_page", 1)) - 1 - paid_unlocks)
    implied_job_refills = (
        max(0, (free_jobs_used - 1) // batch_size) if free_jobs_used > batch_size else 0
    )
    refills_used = max(stored_refills, implied_page_refills, implied_job_refills)

    explicit_max_lifetime = max(0, int(cfg.get("job_max_free_lifetime", 0)))
    if max_refills < 0:
        effective_max_free_jobs = explicit_max_lifetime
    else:
        computed_cap = batch_size * (1 + max_refills)
        effective_max_free_jobs = (
            min(computed_cap, explicit_max_lifetime) if explicit_max_lifetime > 0 else computed_cap
        )

    refills_exhausted = max_refills >= 0 and refills_used >= max_refills
    lifetime_jobs_exhausted = (
        effective_max_free_jobs > 0 and free_jobs_used >= effective_max_free_jobs
    )
    no_cooldown_reset = cooldown_hours <= 0
    can_wait_for_free_refill = not (
        refills_exhausted or lifetime_jobs_exhausted or no_cooldown_reset
    )
    if not can_wait_for_free_refill:
        free_refills_remaining = 0
    elif max_refills < 0:
        free_refills_remaining = -1
    else:
        free_refills_remaining = max(0, max_refills - refills_used)

    return {
        "batch_size": batch_size,
        "max_refills": max_refills,
        "cooldown_hours": cooldown_hours,
        "free_jobs_used": free_jobs_used,
        "refills_used": refills_used,
        "effective_max_free_jobs": effective_max_free_jobs,
        "can_wait_for_free_refill": can_wait_for_free_refill,
        "free_refills_remaining": free_refills_remaining,
    }


def _refresh_cooldown_if_expired(q: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Reset credits and unlock +1 page once cooldown expires ONLY while free refills remain."""
    now = now or datetime.now(timezone.utc)
    cfg = get_monetization_config()
    state = _compute_free_allowance_state(q, cfg)
    if not state["can_wait_for_free_refill"]:
        if q.get("cooldown_until"):
            q["cooldown_until"] = None
            return True
        return False

    cooldown_dt = _parse_iso(q.get("cooldown_until"))
    if cooldown_dt is not None and now >= cooldown_dt:
        allowed_credits = state["batch_size"]
        if state["effective_max_free_jobs"] > 0:
            allowed_credits = min(
                allowed_credits,
                max(0, state["effective_max_free_jobs"] - state["free_jobs_used"]),
            )
        if int(q.get("credits_remaining", 0)) <= 0 and allowed_credits > 0:
            q["credits_remaining"] = allowed_credits
        q["max_unlocked_page"] = int(q.get("max_unlocked_page", 1)) + 1
        q["free_refills_used"] = state["refills_used"] + 1
        q["cooldown_until"] = None
        return True
    return False


def build_quota_payload(user: Dict[str, Any]) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    cfg = get_monetization_config()
    q = ensure_quota_record(user)
    if _refresh_cooldown_if_expired(q, now):
        store.save_state(immediate=False, scope="core")

    state = _compute_free_allowance_state(q, cfg)
    cooldown_dt = _parse_iso(q.get("cooldown_until"))
    seconds_remaining = 0
    if cooldown_dt is not None and cooldown_dt > now and state["can_wait_for_free_refill"]:
        seconds_remaining = max(0, int((cooldown_dt - now).total_seconds()))

    credits_remaining = max(0, int(q.get("credits_remaining", 0)))
    batch_size = cfg["job_free_limit"]
    if credits_remaining > batch_size and int(q.get("total_paid_unlocks", 0)) == 0 and len(q.get("unlocked_job_ids") or []) == 0:
        credits_remaining = batch_size
        q["credits_remaining"] = batch_size
    credits_used = max(0, batch_size - credits_remaining)
    is_locked = cfg["job_view_quota_enabled"] and credits_remaining <= 0
    free_limit_exhausted = not state["can_wait_for_free_refill"]

    return {
        "credits_remaining": credits_remaining,
        "credits_used": credits_used,
        "batch_size": batch_size,
        "category_free_preview_limit": cfg["category_free_preview_limit"],
        "max_unlocked_page": max(1, int(q.get("max_unlocked_page", 1))),
        "unlocked_count": len(q["unlocked_job_ids"]),
        "unlocked_job_ids": list(q["unlocked_job_ids"]),
        "cooldown_until": q.get("cooldown_until"),
        "seconds_remaining": seconds_remaining,
        "is_locked": is_locked,
        "page_locked": cfg["job_view_quota_enabled"] and (seconds_remaining > 0 or free_limit_exhausted),
        "free_refill_limit": cfg["job_free_refill_limit"],
        "free_refills_used": state["refills_used"],
        "free_refills_remaining": state["free_refills_remaining"],
        "max_free_jobs_lifetime": state["effective_max_free_jobs"],
        "free_jobs_used": state["free_jobs_used"],
        "cooldown_hours": cfg["job_cooldown_hours"],
        "cooldown_value": cfg["job_cooldown_value"],
        "cooldown_unit": cfg["job_cooldown_unit"],
        "cooldown_label": cfg["job_cooldown_label"],
        "cooldown_short_label": cfg["job_cooldown_short_label"],
        "can_wait_for_free_refill": state["can_wait_for_free_refill"],
        "free_limit_exhausted": free_limit_exhausted,
        "unlock_price_usd": cfg["job_unlock_price_usd"],
        "job_contact_free_visible": cfg["job_contact_free_visible"],
        "candidate_contact_free_visible": cfg["candidate_contact_free_visible"],
        "total_paid_unlocks": int(q.get("total_paid_unlocks", 0)),
        "stripe_configured": bool(get_effective_stripe_secret()),
    }


def get_quota_status(user_id: str) -> Dict[str, Any]:
    cfg = get_monetization_config()
    user = store.users.get(user_id)
    if not user:
        max_refills = int(cfg.get("job_free_refill_limit", 1))
        explicit_max = max(0, int(cfg.get("job_max_free_lifetime", 0)))
        computed_cap = cfg["job_free_limit"] * (1 + max_refills) if max_refills >= 0 else explicit_max
        effective_max = min(computed_cap, explicit_max) if (max_refills >= 0 and explicit_max > 0) else computed_cap
        can_wait = (cfg["job_cooldown_hours"] > 0) and (max_refills != 0)
        return {
            "credits_remaining": cfg["job_free_limit"],
            "credits_used": 0,
            "batch_size": cfg["job_free_limit"],
            "category_free_preview_limit": cfg["category_free_preview_limit"],
            "max_unlocked_page": 1,
            "unlocked_count": 0,
            "unlocked_job_ids": [],
            "cooldown_until": None,
            "seconds_remaining": 0,
            "is_locked": False,
            "page_locked": False,
            "free_refill_limit": cfg["job_free_refill_limit"],
            "free_refills_used": 0,
            "free_refills_remaining": max_refills if can_wait else 0,
            "max_free_jobs_lifetime": effective_max,
            "free_jobs_used": 0,
            "cooldown_hours": cfg["job_cooldown_hours"],
            "cooldown_value": cfg["job_cooldown_value"],
            "cooldown_unit": cfg["job_cooldown_unit"],
            "cooldown_label": cfg["job_cooldown_label"],
            "cooldown_short_label": cfg["job_cooldown_short_label"],
            "can_wait_for_free_refill": can_wait,
            "free_limit_exhausted": not can_wait,
            "unlock_price_usd": cfg["job_unlock_price_usd"],
            "job_contact_free_visible": cfg["job_contact_free_visible"],
            "candidate_contact_free_visible": cfg["candidate_contact_free_visible"],
            "total_paid_unlocks": 0,
            "stripe_configured": bool(get_effective_stripe_secret()),
        }
    return build_quota_payload(user)


def access_job_for_user(
    user_id: str,
    job_id: str,
    user_role: str,
    job: Dict[str, Any],
) -> Tuple[bool, bool, Dict[str, Any]]:
    """Attempt to unlock/view full details for a job."""
    cfg = get_monetization_config()
    user = store.users.get(user_id)
    if not user:
        return False, False, get_quota_status(user_id)

    if not cfg["job_view_quota_enabled"] or user_role in ("admin", "super_admin") or job.get("employer_id") == user_id:
        return True, True, build_quota_payload(user)

    now = datetime.now(timezone.utc)
    q = ensure_quota_record(user)

    if job_id in q["unlocked_job_ids"]:
        return True, True, build_quota_payload(user)

    changed = _refresh_cooldown_if_expired(q, now)
    credits = max(0, int(q.get("credits_remaining", 0)))
    if credits > cfg["job_free_limit"] and int(q.get("total_paid_unlocks", 0)) == 0 and len(q.get("unlocked_job_ids") or []) == 0:
        credits = cfg["job_free_limit"]
        q["credits_remaining"] = credits
        changed = True

    if credits > 0:
        q["unlocked_job_ids"].append(job_id)
        credits -= 1
        q["credits_remaining"] = credits
        state = _compute_free_allowance_state(q, cfg)
        if credits == 0:
            if state["can_wait_for_free_refill"]:
                if not q.get("cooldown_until"):
                    q["cooldown_until"] = (
                        now + timedelta(hours=cfg["job_cooldown_hours"])
                    ).isoformat()
            else:
                q["cooldown_until"] = None

        job["views_count"] = int(job.get("views_count", 0)) + 1
        store.save_state(immediate=False, scope="core")
        return True, False, build_quota_payload(user)

    state = _compute_free_allowance_state(q, cfg)
    if state["can_wait_for_free_refill"]:
        if not q.get("cooldown_until"):
            q["cooldown_until"] = (
                now + timedelta(hours=cfg["job_cooldown_hours"])
            ).isoformat()
            changed = True
    elif q.get("cooldown_until"):
        q["cooldown_until"] = None
        changed = True

    if changed:
        store.save_state(immediate=False, scope="core")
    return False, False, build_quota_payload(user)


def check_or_unlock_page(user_id: str, page: int, user_role: str = "job_seeker") -> Tuple[bool, Dict[str, Any]]:
    cfg = get_monetization_config()
    user = store.users.get(user_id)
    if not user:
        return False, get_quota_status(user_id)
    if not cfg["job_view_quota_enabled"] or user_role in ("admin", "super_admin") or page <= 1:
        return True, build_quota_payload(user)

    now = datetime.now(timezone.utc)
    q = ensure_quota_record(user)
    changed = _refresh_cooldown_if_expired(q, now)
    max_page = max(1, int(q.get("max_unlocked_page", 1)))

    if page <= max_page:
        if changed:
            store.save_state(immediate=False, scope="core")
        return True, build_quota_payload(user)

    state = _compute_free_allowance_state(q, cfg)
    if state["can_wait_for_free_refill"]:
        if not q.get("cooldown_until"):
            q["cooldown_until"] = (
                now + timedelta(hours=cfg["job_cooldown_hours"])
            ).isoformat()
            changed = True
    elif q.get("cooldown_until"):
        q["cooldown_until"] = None
        changed = True

    if changed:
        store.save_state(immediate=False, scope="core")
    return False, build_quota_payload(user)


def record_pending_stripe_session(
    user_id: str,
    session_id: str,
    pending_job_id: Optional[str] = None,
    unlock_type: str = "job",
    amount_cents: Optional[int] = None,
    batch_size: Optional[int] = None,
) -> None:
    user = store.users.get(user_id)
    if not user:
        return
    cfg = get_monetization_config()
    now_iso = datetime.now(timezone.utc).isoformat()
    resolved_cents = (
        int(amount_cents)
        if amount_cents is not None
        else int(
            round(
                (
                    cfg["candidate_unlock_price_usd"]
                    if unlock_type == "candidate"
                    else cfg["chat_unlock_price_usd"]
                    if unlock_type == "chat"
                    else cfg["job_unlock_price_usd"]
                )
                * 100
            )
        )
    )
    resolved_batch = (
        int(batch_size)
        if batch_size is not None
        else (
            cfg["candidate_free_contact_limit"]
            if unlock_type == "candidate"
            else cfg["chat_free_partner_limit"]
            if unlock_type == "chat"
            else cfg["job_free_limit"]
        )
    )
    if unlock_type == "candidate":
        cq = ensure_candidate_quota_record(user)
        cq["stripe_sessions"][session_id] = {
            "status": "pending",
            "unlock_type": "candidate",
            "pending_candidate_id": pending_job_id,
            "amount_cents": resolved_cents,
            "amount_usd": round(resolved_cents / 100, 2),
            "currency": "usd",
            "batch_size": resolved_batch,
            "created_at": now_iso,
        }
    elif unlock_type == "chat":
        chq = ensure_chat_quota_record(user)
        chq["stripe_sessions"][session_id] = {
            "status": "pending",
            "unlock_type": "chat",
            "pending_candidate_id": pending_job_id,
            "amount_cents": resolved_cents,
            "amount_usd": round(resolved_cents / 100, 2),
            "currency": "usd",
            "batch_size": resolved_batch,
            "created_at": now_iso,
        }
    else:
        q = ensure_quota_record(user)
        q["stripe_sessions"][session_id] = {
            "status": "pending",
            "unlock_type": "job",
            "pending_job_id": pending_job_id,
            "amount_cents": resolved_cents,
            "amount_usd": round(resolved_cents / 100, 2),
            "currency": "usd",
            "batch_size": resolved_batch,
            "created_at": now_iso,
        }
    store.save_state(immediate=True, scope="core")


def grant_paid_batch(
    user_id: str,
    session_id: str,
    amount_cents: int = 1000,
    unlock_type: str = "job",
) -> Tuple[bool, Dict[str, Any]]:
    cfg = get_monetization_config()
    user = store.users.get(user_id)
    if not user:
        return False, get_quota_status(user_id)

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    if unlock_type == "candidate":
        cq = ensure_candidate_quota_record(user)
        existing = cq["stripe_sessions"].get(session_id)
        if isinstance(existing, dict) and existing.get("status") == "credited":
            return False, get_candidate_quota_status(user_id)
        batch_added = cfg["candidate_free_contact_limit"]
        from app.services.profile_access_audit import credit_lots
        credit_lots(cq).append({"source": "paid", "remaining": batch_added, "payment_id": session_id})
        cq["credits_remaining"] = max(0, int(cq.get("credits_remaining", 0))) + batch_added
        cq["cooldown_until"] = None
        cq["total_paid_unlocks"] = int(cq.get("total_paid_unlocks", 0)) + 1
        cq["stripe_sessions"][session_id] = {
            **(existing if isinstance(existing, dict) else {}),
            "status": "credited",
            "unlock_type": "candidate",
            "amount_cents": amount_cents,
            "amount_usd": round(amount_cents / 100, 2),
            "currency": "usd",
            "batch_size": batch_added,
            "credited_at": now_iso,
        }
        store.audit_logs.append({
            "id": f"pay_{int(now_dt.timestamp())}",
            "admin_email": user.get("email", user_id),
            "action": "STRIPE_PAYMENT_CREDITED",
            "resource_type": "PAYMENT",
            "resource_id": session_id,
            "details": f"{user.get('name', user_id)} paid ${round(amount_cents / 100, 2):.2f} USD to unlock +{batch_added} candidate contacts",
            "timestamp": now_dt,
        })
        store.save_state(immediate=True, scope="core")
        return True, get_candidate_quota_status(user_id)

    if unlock_type == "chat":
        chq = ensure_chat_quota_record(user)
        existing = chq["stripe_sessions"].get(session_id)
        if isinstance(existing, dict) and existing.get("status") == "credited":
            return False, get_chat_quota_status(user_id)
        batch_added = cfg["chat_free_partner_limit"]
        chq["credits_remaining"] = max(0, int(chq.get("credits_remaining", 0))) + batch_added
        chq["total_paid_unlocks"] = int(chq.get("total_paid_unlocks", 0)) + 1
        chq["stripe_sessions"][session_id] = {
            **(existing if isinstance(existing, dict) else {}),
            "status": "credited",
            "unlock_type": "chat",
            "amount_cents": amount_cents,
            "amount_usd": round(amount_cents / 100, 2),
            "currency": "usd",
            "batch_size": batch_added,
            "credited_at": now_iso,
        }
        store.audit_logs.append({
            "id": f"pay_{int(now_dt.timestamp())}",
            "admin_email": user.get("email", user_id),
            "action": "STRIPE_PAYMENT_CREDITED",
            "resource_type": "PAYMENT",
            "resource_id": session_id,
            "details": f"{user.get('name', user_id)} paid ${round(amount_cents / 100, 2):.2f} USD to unlock +{batch_added} chat partners",
            "timestamp": now_dt,
        })
        store.save_state(immediate=True, scope="core")
        return True, get_chat_quota_status(user_id)

    q = ensure_quota_record(user)
    existing = q["stripe_sessions"].get(session_id)
    if isinstance(existing, dict) and existing.get("status") == "credited":
        return False, build_quota_payload(user)

    batch_added = cfg["job_free_limit"]
    q["credits_remaining"] = max(0, int(q.get("credits_remaining", 0))) + batch_added
    q["max_unlocked_page"] = max(1, int(q.get("max_unlocked_page", 1))) + 1
    q["cooldown_until"] = None
    q["total_paid_unlocks"] = int(q.get("total_paid_unlocks", 0)) + 1
    q["stripe_sessions"][session_id] = {
        **(existing if isinstance(existing, dict) else {}),
        "status": "credited",
        "unlock_type": "job",
        "amount_cents": amount_cents,
        "amount_usd": round(amount_cents / 100, 2),
        "currency": "usd",
        "batch_size": batch_added,
        "credited_at": now_iso,
    }
    store.audit_logs.append({
        "id": f"pay_{int(now_dt.timestamp())}",
        "admin_email": user.get("email", user_id),
        "action": "STRIPE_PAYMENT_CREDITED",
        "resource_type": "PAYMENT",
        "resource_id": session_id,
        "details": f"{user.get('name', user_id)} paid ${round(amount_cents / 100, 2):.2f} USD to unlock +{batch_added} jobs & page {q['max_unlocked_page']}",
        "timestamp": now_dt,
    })
    store.save_state(immediate=True, scope="core")
    return True, build_quota_payload(user)


def _ts_to_iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def list_admin_payments(
    status_filter: Optional[str] = None,
    unlock_type_filter: Optional[str] = None,
    q: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Aggregate real Stripe unlock transactions across all registered users."""
    cfg = get_monetization_config()
    records: List[Dict[str, Any]] = []
    paying_users: set = set()
    total_revenue_cents = 0
    job_revenue_cents = 0
    candidate_revenue_cents = 0
    chat_revenue_cents = 0
    credited_count = 0
    pending_count = 0

    for uid, user in store.users.items():
        if not isinstance(user, dict):
            continue
        for field_name, default_type in (("job_quota", "job"), ("candidate_quota", "candidate"), ("chat_quota", "chat")):
            quota_obj = user.get(field_name)
            if not isinstance(quota_obj, dict):
                continue
            sessions = quota_obj.get("stripe_sessions")
            if not isinstance(sessions, dict):
                continue
            for sess_id, meta in sessions.items():
                if not isinstance(meta, dict):
                    continue
                tx_status = str(meta.get("status") or "pending").lower()
                tx_type = str(meta.get("unlock_type") or default_type).lower()
                default_cents = int(
                    round(
                        (
                            cfg["candidate_unlock_price_usd"]
                            if tx_type == "candidate"
                            else cfg["chat_unlock_price_usd"]
                            if tx_type == "chat"
                            else cfg["job_unlock_price_usd"]
                        )
                        * 100
                    )
                )
                amount_cents = int(meta.get("amount_cents") if meta.get("amount_cents") is not None else default_cents)
                amount_usd = round(amount_cents / 100, 2)
                batch_sz = int(
                    meta.get("batch_size")
                    or (
                        cfg["candidate_free_contact_limit"]
                        if tx_type == "candidate"
                        else cfg["chat_free_partner_limit"]
                        if tx_type == "chat"
                        else cfg["job_free_limit"]
                    )
                )
                created_iso = _ts_to_iso(meta.get("created_at"))
                credited_iso = _ts_to_iso(meta.get("credited_at"))
                sort_ts = credited_iso or created_iso or ""

                target_job_id = meta.get("pending_job_id")
                target_job = store.jobs.get(target_job_id) if target_job_id else None
                target_cand_id = meta.get("pending_candidate_id")
                target_cand = store.users.get(target_cand_id) if target_cand_id else None

                if tx_status == "credited":
                    credited_count += 1
                    total_revenue_cents += amount_cents
                    paying_users.add(uid)
                    if tx_type == "candidate":
                        candidate_revenue_cents += amount_cents
                    elif tx_type == "chat":
                        chat_revenue_cents += amount_cents
                    else:
                        job_revenue_cents += amount_cents
                else:
                    pending_count += 1

                records.append({
                    "session_id": sess_id,
                    "user_id": uid,
                    "user_name": user.get("name") or "User",
                    "user_email": user.get("email") or "",
                    "user_phone": user.get("phone") or "",
                    "user_role": user.get("role") or "job_seeker",
                    "unlock_type": tx_type,
                    "status": tx_status,
                    "amount_cents": amount_cents,
                    "amount_usd": amount_usd,
                    "currency": str(meta.get("currency") or "usd").upper(),
                    "batch_size": batch_sz,
                    "pending_job_id": target_job_id,
                    "pending_job_title": target_job.get("title") if target_job else None,
                    "pending_candidate_id": target_cand_id,
                    "pending_candidate_name": target_cand.get("name") if target_cand else None,
                    "created_at": created_iso,
                    "credited_at": credited_iso,
                    "timestamp": sort_ts,
                    "user_total_paid_unlocks": int(quota_obj.get("total_paid_unlocks", 0)),
                    "user_unlocked_count": len(
                        quota_obj.get(
                            "unlocked_candidate_ids"
                            if tx_type == "candidate"
                            else "unlocked_partner_ids"
                            if tx_type == "chat"
                            else "unlocked_job_ids"
                        ) or []
                    ),
                })

    records.sort(key=lambda r: r.get("timestamp") or "", reverse=True)

    filtered = records
    if status_filter and status_filter.lower() in ("credited", "pending"):
        sf = status_filter.lower()
        filtered = [r for r in filtered if r["status"] == sf]
    if unlock_type_filter and unlock_type_filter.lower() in ("job", "candidate", "chat"):
        tf = unlock_type_filter.lower()
        filtered = [r for r in filtered if r["unlock_type"] == tf]
    if q and q.strip():
        needle = q.strip().lower()
        filtered = [
            r
            for r in filtered
            if needle in (r.get("user_name") or "").lower()
            or needle in (r.get("user_email") or "").lower()
            or needle in (r.get("session_id") or "").lower()
            or needle in (r.get("pending_job_title") or "").lower()
        ]

    summary = {
        "total_revenue_usd": round(total_revenue_cents / 100, 2),
        "total_revenue_cents": total_revenue_cents,
        "job_unlock_revenue_usd": round(job_revenue_cents / 100, 2),
        "candidate_unlock_revenue_usd": round(candidate_revenue_cents / 100, 2),
        "chat_unlock_revenue_usd": round(chat_revenue_cents / 100, 2),
        "credited_count": credited_count,
        "pending_count": pending_count,
        "total_sessions": len(records),
        "unique_paying_users": len(paying_users),
        "configured_job_unlock_price_usd": cfg["job_unlock_price_usd"],
        "configured_job_batch_limit": cfg["job_free_limit"],
        "configured_candidate_unlock_price_usd": cfg["candidate_unlock_price_usd"],
        "configured_candidate_batch_limit": cfg["candidate_free_contact_limit"],
    }
    return filtered, summary
