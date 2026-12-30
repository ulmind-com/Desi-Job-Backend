import asyncio
import hashlib
import hmac
import html
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from app.core.config import settings
from app.core.timezone_utils import portal_day_key, portal_now, to_portal_dt
from app.services.email_service import send_email
from app.services.seed_service import store

logger = logging.getLogger(__name__)

_VALID_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_MAP = {0: "mon", 1: "tue", 2: "wed", 3: "thu", 4: "fri", 5: "sat", 6: "sun"}


def _default_digest_config() -> Dict[str, Any]:
    return {
        "auto_subscribe_new_users": True,
        "auto_subscribe_existing_users": True,
        "digest_enabled": True,
        "digest_days": ["mon", "wed", "fri"],  # 3 times per week by default
        "digest_send_hour_utc": 14,  # ~9-10 AM US Eastern
        "digest_max_jobs_per_email": 10,
        "digest_subject_template": "New Verified Desi Jobs This Week ({count} Openings) — HireADesi",
        "digest_intro_template": "Here are the latest verified US job openings across Desi Jobs matching your alert subscription:",
        "digest_last_run_at": None,
        "digest_last_sent_count": 0,
        "digest_last_slot_key": None,
        "updated_at": None,
        "updated_by": None,
    }


def get_digest_config() -> Dict[str, Any]:
    mon = getattr(store, "monetization_config", None) or {}
    saved = mon.get("digest_policy") if isinstance(mon.get("digest_policy"), dict) else {}
    merged = {**_default_digest_config(), **saved}
    raw_days = merged.get("digest_days") or ["mon", "wed", "fri"]
    clean_days = [str(d).strip().lower()[:3] for d in raw_days if str(d).strip().lower()[:3] in _VALID_DAYS]
    if not clean_days:
        clean_days = ["mon", "wed", "fri"]
    clean_days = list(dict.fromkeys(clean_days))
    return {
        "auto_subscribe_new_users": bool(merged.get("auto_subscribe_new_users", True)),
        "auto_subscribe_existing_users": bool(merged.get("auto_subscribe_existing_users", True)),
        "digest_enabled": bool(merged.get("digest_enabled", True)),
        "digest_days": clean_days,
        "digest_frequency_per_week": len(clean_days),
        "digest_send_hour_utc": max(0, min(23, int(merged.get("digest_send_hour_utc", 14) or 0))),
        "digest_max_jobs_per_email": max(1, min(30, int(merged.get("digest_max_jobs_per_email", 10) or 10))),
        "digest_subject_template": str(merged.get("digest_subject_template") or _default_digest_config()["digest_subject_template"]),
        "digest_intro_template": str(merged.get("digest_intro_template") or _default_digest_config()["digest_intro_template"]),
        "digest_last_run_at": merged.get("digest_last_run_at"),
        "digest_last_sent_count": int(merged.get("digest_last_sent_count", 0) or 0),
        "digest_last_slot_key": merged.get("digest_last_slot_key"),
        "updated_at": merged.get("updated_at"),
        "updated_by": merged.get("updated_by"),
    }


def update_digest_config(updates: Dict[str, Any], admin_email: str = "admin") -> Dict[str, Any]:
    cur = get_digest_config()
    for key in (
        "auto_subscribe_new_users",
        "auto_subscribe_existing_users",
        "digest_enabled",
        "digest_days",
        "digest_send_hour_utc",
        "digest_max_jobs_per_email",
        "digest_subject_template",
        "digest_intro_template",
    ):
        if key in updates and updates[key] is not None:
            cur[key] = updates[key]

    cur["updated_at"] = datetime.now(timezone.utc).isoformat()
    cur["updated_by"] = admin_email
    if not isinstance(getattr(store, "monetization_config", None), dict):
        store.monetization_config = {}
    store.monetization_config["digest_policy"] = cur

    # Retroactively apply auto-subscription for active accounts that never opted out
    if cur.get("auto_subscribe_existing_users"):
        for u in store.users.values():
            if not u.get("email") or u.get("role") in ("admin", "super_admin"):
                continue
            subs = u.get("email_subscriptions")
            if not isinstance(subs, dict):
                ensure_user_subscriptions(u)

    store.audit_logs.append({
        "id": f"dig_{int(datetime.now(timezone.utc).timestamp())}",
        "admin_email": admin_email,
        "action": "UPDATE_DIGEST_POLICY",
        "resource_type": "SETTINGS",
        "resource_id": "digest_policy",
        "details": f"DigestEnabled={cur['digest_enabled']}, Days={','.join(cur['digest_days'])}, AutoSubNew={cur['auto_subscribe_new_users']}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state(immediate=True, scope="core")
    return get_digest_config()


def ensure_user_subscriptions(user: Dict[str, Any]) -> Dict[str, Any]:
    """Automatically subscribe new/active users to job alerts, weekly digest, updates & announcements unless opted out."""
    cfg = get_digest_config()
    subs = user.get("email_subscriptions")
    if isinstance(subs, dict) and subs.get("unsubscribed_at"):
        return subs
    default_on = bool(cfg.get("auto_subscribe_new_users", True))
    if not isinstance(subs, dict):
        subs = {
            "job_alerts": default_on,
            "weekly_digest": default_on,
            "product_updates": default_on,
            "marketing_announcements": default_on,
            "unsubscribed_at": None,
            "subscribed_at": datetime.now(timezone.utc).isoformat() if default_on else None,
        }
        user["email_subscriptions"] = subs
    else:
        subs.setdefault("job_alerts", default_on)
        subs.setdefault("weekly_digest", default_on)
        subs.setdefault("product_updates", default_on)
        subs.setdefault("marketing_announcements", default_on)
        subs.setdefault("unsubscribed_at", None)
    return subs


def _digest_hmac_secret() -> bytes:
    return str(settings.SECRET_KEY or "desijobs-digest-key").encode("utf-8")


def make_unsubscribe_token(user_id: str, email: str) -> str:
    msg = f"{user_id}:{email.lower()}".encode("utf-8")
    return hmac.new(_digest_hmac_secret(), msg, hashlib.sha256).hexdigest()[:32]


def verify_unsubscribe_token(user_id: str, email: str, token: str) -> bool:
    expected = make_unsubscribe_token(user_id, email)
    return hmac.compare_digest(expected, str(token or ""))


def count_digest_subscribers() -> int:
    cfg = get_digest_config()
    count = 0
    for u in store.users.values():
        if not u.get("is_active", True) or not (u.get("email") or "").strip():
            continue
        if u.get("role") in ("admin", "super_admin"):
            continue
        subs = u.get("email_subscriptions")
        if isinstance(subs, dict):
            if subs.get("unsubscribed_at") or not subs.get("weekly_digest", False):
                continue
            count += 1
        elif cfg.get("auto_subscribe_existing_users", True):
            count += 1
    return count


def _collect_digest_jobs(limit: int) -> List[Dict[str, Any]]:
    active = [
        j for j in store.jobs.values()
        if j.get("status", "active") == "active" and not j.get("is_placed", False)
    ]
    active.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
    return active[:limit]


def _render_digest_html(user: Dict[str, Any], jobs: List[Dict[str, Any]], cfg: Dict[str, Any], api_origin: str, site_origin: str) -> str:
    user_name = html.escape(str(user.get("name") or "there"))
    intro = html.escape(cfg["digest_intro_template"])
    uid = str(user.get("id") or "")
    email = str(user.get("email") or "")
    tok = make_unsubscribe_token(uid, email)
    unsub_url = f"{api_origin}/api/v1/notifications/unsubscribe?uid={uid}&sig={tok}"

    rows_html = []
    for j in jobs:
        jid = html.escape(str(j.get("id") or ""))
        title = html.escape(str(j.get("title") or "Job Opening"))
        company = html.escape(str(j.get("company") or "Verified Desi Employer"))
        loc = html.escape(str(j.get("location") or "United States"))
        sal = html.escape(str(j.get("salary_display") or ""))
        job_link = f"{site_origin}/jobs?currentJobId={jid}"
        sal_badge = f' &bull; <span style="color:#047857;font-weight:600;">{sal}</span>' if sal else ""
        rows_html.append(
            f"""
            <tr>
              <td style="padding:14px 16px;border-bottom:1px solid #e5e7eb;">
                <a href="{job_link}" style="font-size:15px;font-weight:700;color:#0A66C2;text-decoration:none;">{title}</a>
                <div style="font-size:13px;color:#334155;margin-top:4px;">{company} &mdash; {loc}{sal_badge}</div>
                <div style="margin-top:8px;">
                  <a href="{job_link}" style="display:inline-block;padding:6px 14px;background:#17324D;color:#ffffff;font-size:12px;font-weight:700;border-radius:6px;text-decoration:none;">View &amp; Apply</a>
                </div>
              </td>
            </tr>
            """
        )

    return f"""
    <div style="background:#f4f2ee;padding:24px 12px;font-family:Arial,sans-serif;">
      <table width="100%" style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;" cellpadding="0" cellspacing="0">
        <tr>
          <td style="background:#17324D;padding:20px 24px;color:#ffffff;">
            <div style="font-size:18px;font-weight:900;letter-spacing:0.3px;">DESI JOBS <span style="color:#F59E0B;">USA</span></div>
            <div style="font-size:12px;color:#cbd5e1;margin-top:4px;">Verified Job Alerts Digest</div>
          </td>
        </tr>
        <tr>
          <td style="padding:20px 24px 10px;">
            <p style="margin:0 0 8px;font-size:14px;color:#0f172a;">Hi {user_name},</p>
            <p style="margin:0;font-size:13px;color:#475569;line-height:1.5;">{intro}</p>
          </td>
        </tr>
        {''.join(rows_html)}
        <tr>
          <td style="padding:18px 24px;background:#f8fafc;text-align:center;">
            <a href="{site_origin}/jobs" style="display:inline-block;padding:10px 20px;background:#0A66C2;color:#ffffff;font-size:13px;font-weight:700;border-radius:999px;text-decoration:none;">Browse All Jobs on HireADesi</a>
            <p style="margin:14px 0 0;font-size:11px;color:#64748b;">
              You received this because you are subscribed to Desi Jobs alerts.<br/>
              <a href="{unsub_url}" style="color:#64748b;text-decoration:underline;">Unsubscribe from alert digests</a>
            </p>
          </td>
        </tr>
      </table>
    </div>
    """


async def run_weekly_digest_dispatch(force: bool = False, triggered_by: str = "scheduler") -> Dict[str, Any]:
    cfg = get_digest_config()
    now_utc = datetime.now(timezone.utc)
    now_pt = to_portal_dt(now_utc) or portal_now()
    slot_key = portal_day_key(now_utc)
    day_abbr = _WEEKDAY_MAP[now_pt.weekday()]

    if not force:
        if not cfg.get("digest_enabled", True):
            return {"ran": False, "reason": "disabled", "sent_count": 0}
        if day_abbr not in (cfg.get("digest_days") or []):
            return {"ran": False, "reason": "not_scheduled_day", "sent_count": 0}
        if now_utc.hour < int(cfg.get("digest_send_hour_utc", 14)):
            return {"ran": False, "reason": "before_send_hour", "sent_count": 0}
        if cfg.get("digest_last_slot_key") == slot_key:
            return {"ran": False, "reason": "already_sent_today", "sent_count": 0}

    jobs = _collect_digest_jobs(int(cfg.get("digest_max_jobs_per_email", 10)))
    if not jobs:
        return {"ran": False, "reason": "no_active_jobs", "sent_count": 0}

    # Auto-subscribe active non-admin users who have not opted out when enabled
    recipients: List[Dict[str, Any]] = []
    for u in list(store.users.values()):
        if not u.get("is_active", True) or not (u.get("email") or "").strip():
            continue
        if u.get("role") in ("admin", "super_admin"):
            continue
        subs = u.get("email_subscriptions")
        if not isinstance(subs, dict):
            if not cfg.get("auto_subscribe_existing_users", True):
                continue
            subs = ensure_user_subscriptions(u)
        if subs.get("unsubscribed_at") or not subs.get("weekly_digest", False):
            continue
        recipients.append(u)

    if not recipients:
        return {"ran": False, "reason": "no_subscribers", "sent_count": 0}

    subject = str(cfg.get("digest_subject_template") or "New Verified Desi Jobs ({count} Openings)").replace(
        "{count}", str(len(jobs))
    )
    site_origin = (getattr(settings, "FRONTEND_URL", "") or "https://hireadesi.com").rstrip("/")
    if "localhost" in site_origin or not site_origin.startswith("http"):
        site_origin = "https://hireadesi.com"
    api_origin = (getattr(settings, "API_PUBLIC_URL", "") or "https://34-234-19-9.sslip.io").rstrip("/")
    if not api_origin.startswith("http"):
        api_origin = "https://34-234-19-9.sslip.io"

    sent_count = 0
    for u in recipients:
        html_body = _render_digest_html(u, jobs, cfg, api_origin=api_origin, site_origin=site_origin)
        res = await send_email(to=str(u["email"]), subject=subject, html=html_body)
        if res.get("sent"):
            sent_count += 1
        # Keep Resend rate limit happy without blocking event loop
        await asyncio.sleep(0.08)

    if not isinstance(getattr(store, "monetization_config", None), dict):
        store.monetization_config = {}
    stored_dig = store.monetization_config.get("digest_policy") or _default_digest_config()
    now_run = datetime.now(timezone.utc)
    stored_dig["digest_last_run_at"] = now_run.isoformat()
    stored_dig["digest_last_sent_count"] = sent_count
    stored_dig["digest_last_slot_key"] = slot_key
    store.monetization_config["digest_policy"] = stored_dig

    store.audit_logs.append({
        "id": f"digrun_{int(now_run.timestamp())}",
        "admin_email": triggered_by,
        "action": "WEEKLY_DIGEST_SENT",
        "resource_type": "EMAIL_DIGEST",
        "resource_id": slot_key,
        "details": f"Sent weekly job digest ({len(jobs)} jobs) to {sent_count}/{len(recipients)} subscribers",
        "timestamp": now_run,
    })
    store.save_state(immediate=True, scope="core")
    return {
        "ran": True,
        "sent_count": sent_count,
        "eligible_subscribers": len(recipients),
        "jobs_included": len(jobs),
        "slot_key": slot_key,
    }


async def digest_scheduler_loop() -> None:
    """Background loop running every 15 minutes to dispatch Admin-scheduled weekly digests."""
    await asyncio.sleep(30)
    while True:
        try:
            await run_weekly_digest_dispatch(force=False, triggered_by="auto_scheduler")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Digest scheduler tick error: %s", exc)
        await asyncio.sleep(900)
