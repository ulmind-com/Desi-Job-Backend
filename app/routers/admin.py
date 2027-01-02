from app.services.job_casing import normalize_job_copy
import csv
import io
import uuid
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Body, HTTPException, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr
from app.core.cache_gateway import gateway_cache, rate_limiter
from app.core.database import db_manager
from app.routers.categories import bind_job_category, sync_store_categories_to_cms
from app.core.media import slim_media_ref
from app.core.pagination import paginate_items
from app.core.security import require_admin
from app.core.timezone_utils import get_portal_time_meta, parse_dt_utc, portal_now, to_portal_dt
from app.services.seed_service import store
from app.services.digest_service import (
    count_digest_subscribers,
    get_digest_config,
    run_weekly_digest_dispatch,
    update_digest_config,
)
from app.services.quota_service import get_monetization_config, list_admin_payments, update_monetization_config
from app.services.telemetry_service import (
    add_allowed_email,
    add_allowed_ip,
    build_admin_traffic_intelligence,
    extract_client_ip,
    force_logoff_session,
    force_logoff_user,
    get_cookie_config,
    get_security_policy,
    get_visitor_telemetry_detail,
    remove_allowed_email,
    remove_allowed_ip,
    sweep_and_block_vpn_datacenter,
    sweep_idle_sessions,
    update_cookie_config,
    update_security_policy,
)
from app.services.email_service import (
    send_email,
    send_forward_to_hiring_manager_email,
    send_status_update_email,
)
from app.schemas.job import JobCreate, JobUpdate

router = APIRouter(prefix="/admin", tags=["Super Admin Panel"])


def _parse_dt(val) -> Optional[datetime]:
    return parse_dt_utc(val)


@router.get("/dashboard")
async def get_admin_dashboard_metrics(
    pipeline_page: int = Query(1, ge=1),
    pipeline_limit: int = Query(10, ge=1, le=50),
    admin: dict = Depends(require_admin),
):
    """Real-time analytics aggregated strictly from live store records (zero dummy data)."""
    now = portal_now()
    today_key = now.strftime("%Y-%m-%d")

    all_users = list(store.users.values())
    registered_users = [u for u in all_users if u.get("role") not in ["admin", "super_admin"]]
    seekers = [u for u in registered_users if u.get("role") == "job_seeker"]
    employers = [u for u in registered_users if u.get("role") == "employer"]

    all_jobs = list(store.jobs.values())
    active_jobs = [j for j in all_jobs if j.get("status") == "active" and j.get("moderation_status") == "approved"]
    pending_jobs = [j for j in all_jobs if j.get("moderation_status") == "pending"]
    closed_jobs = [j for j in all_jobs if j.get("status") != "active" or j.get("moderation_status") == "rejected"]

    all_apps = list(store.applications.values())
    applications_today = 0
    for a in all_apps:
        dt = to_portal_dt(a.get("created_at"))
        if dt and dt.strftime("%Y-%m-%d") == today_key:
            applications_today += 1

    screening_cnt = sum(1 for a in all_apps if a.get("status") == "Screening")
    shortlisted_cnt = sum(1 for a in all_apps if a.get("status") == "Shortlisted")
    interview_cnt = sum(1 for a in all_apps if a.get("status") in ["Interview", "Interview Scheduled"])
    hired_cnt = sum(1 for a in all_apps if a.get("status") == "Selected")
    rejected_cnt = sum(1 for a in all_apps if a.get("status") == "Rejected")

    visits_data = store.visits or {}
    daily_visits_map = visits_data.get("daily", {})
    today_visit_entry = daily_visits_map.get(today_key, {})

    kpis = {
        "total_users": len(registered_users),
        "total_job_seekers": len(seekers),
        "total_employers": len(employers),
        "total_accounts": len(all_users),
        "total_jobs": len(all_jobs),
        "active_jobs": len(active_jobs),
        "pending_jobs": len(pending_jobs),
        "closed_jobs": len(closed_jobs),
        "total_applications": len(all_apps),
        "applications_today": applications_today,
        "screening_count": screening_cnt,
        "shortlisted_count": shortlisted_cnt + interview_cnt + hired_cnt,
        "interview_count": interview_cnt,
        "hired_count": hired_cnt,
        "rejected_count": rejected_cnt,
        "total_resumes": len(store.resumes),
        "total_visits": int(visits_data.get("total_visits", 0)),
        "unique_visitors": len(visits_data.get("unique_visitor_ids", [])),
        "visits_today": int(today_visit_entry.get("visits", 0)),
        "unique_visitors_today": len(today_visit_entry.get("unique_ids", [])),
        "total_job_views": sum(int(j.get("views_count", 0)) for j in all_jobs),
    }

    # Real recruitment funnel from actual application counts
    total_apps = len(all_apps)
    funnel = [
        {"stage": "Applied", "count": total_apps, "pct": 100 if total_apps else 0},
        {
            "stage": "Screening",
            "count": screening_cnt + shortlisted_cnt + interview_cnt + hired_cnt,
            "pct": round((screening_cnt + shortlisted_cnt + interview_cnt + hired_cnt) / total_apps * 100) if total_apps else 0,
        },
        {
            "stage": "Shortlisted",
            "count": shortlisted_cnt + interview_cnt + hired_cnt,
            "pct": round((shortlisted_cnt + interview_cnt + hired_cnt) / total_apps * 100) if total_apps else 0,
        },
        {
            "stage": "Interview",
            "count": interview_cnt + hired_cnt,
            "pct": round((interview_cnt + hired_cnt) / total_apps * 100) if total_apps else 0,
        },
        {
            "stage": "Hired",
            "count": hired_cnt,
            "pct": round(hired_cnt / total_apps * 100) if total_apps else 0,
        },
    ]

    # Real 7-day visit & application trends
    daily_visits = []
    daily_applications = []
    for offset in range(6, -1, -1):
        day_dt = now - timedelta(days=offset)
        day_str = day_dt.strftime("%Y-%m-%d")
        day_label = day_dt.strftime("%b %d")

        dv = daily_visits_map.get(day_str, {})
        daily_visits.append({
            "date": day_str,
            "label": day_label,
            "visits": int(dv.get("visits", 0)),
            "unique_visitors": len(dv.get("unique_ids", [])),
        })

        day_applied = 0
        day_shortlisted = 0
        for a in all_apps:
            dt = to_portal_dt(a.get("created_at"))
            if dt and dt.strftime("%Y-%m-%d") == day_str:
                day_applied += 1
                if a.get("status") in ["Shortlisted", "Interview", "Interview Scheduled", "Selected"]:
                    day_shortlisted += 1
        daily_applications.append({
            "date": day_str,
            "label": day_label,
            "applied": day_applied,
            "shortlisted": day_shortlisted,
        })

    # Real category distribution based on actual jobs + actual applications
    cat_stats = {}
    for j in all_jobs:
        cat_name = j.get("category") or "Other"
        entry = cat_stats.setdefault(cat_name, {"name": cat_name, "jobs": 0, "applications": 0})
        if j.get("status") == "active":
            entry["jobs"] += 1
    for a in all_apps:
        job = store.jobs.get(a.get("job_id", ""), {})
        cat_name = job.get("category") or "Other"
        entry = cat_stats.setdefault(cat_name, {"name": cat_name, "jobs": 0, "applications": 0})
        entry["applications"] += 1
    categories_breakdown = sorted(
        cat_stats.values(),
        key=lambda c: (c["applications"], c["jobs"]),
        reverse=True,
    )

    # Real pipeline matrix across actual jobs (O(J + A) grouping + pagination)
    apps_by_job: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for a in all_apps:
        jid = a.get("job_id")
        if jid:
            apps_by_job[jid].append(a)

    pipeline_matrix = []
    for j in all_jobs:
        j_apps = apps_by_job.get(j.get("id") or "", [])
        pipeline_matrix.append({
            "id": j.get("id"),
            "role": j.get("title"),
            "company": j.get("company"),
            "location": j.get("location"),
            "category": j.get("category"),
            "employment_type": j.get("employment_type"),
            "salary": j.get("salary_display"),
            "status": j.get("status"),
            "moderation_status": j.get("moderation_status"),
            "applied": len(j_apps),
            "screening": sum(1 for a in j_apps if a.get("status") == "Screening"),
            "shortlisted": sum(1 for a in j_apps if a.get("status") == "Shortlisted"),
            "interview": sum(1 for a in j_apps if a.get("status") in ["Interview", "Interview Scheduled"]),
            "hired": sum(1 for a in j_apps if a.get("status") == "Selected"),
            "rejected": sum(1 for a in j_apps if a.get("status") == "Rejected"),
            "views": int(j.get("views_count", 0)),
        })
    pipeline_matrix.sort(key=lambda p: (p["applied"], p["views"]), reverse=True)
    paged_pipeline, pipeline_meta = paginate_items(pipeline_matrix, pipeline_page, pipeline_limit)

    # Real recent applications & recent users (omit heavy resume_snapshot blob; fetch on-demand by ID)
    recent_apps = []
    for a in sorted(all_apps, key=lambda x: _parse_dt(x.get("created_at")) or now, reverse=True)[:10]:
        job = store.jobs.get(a.get("job_id", ""), {})
        recent_apps.append({
            "id": a.get("id"),
            "job_id": a.get("job_id"),
            "applicant_name": a.get("full_name"),
            "applicant_email": a.get("email"),
            "applicant_phone": a.get("phone"),
            "job_title": a.get("job_title") or job.get("title"),
            "company": a.get("company_name") or job.get("company"),
            "job_location": a.get("job_location") or job.get("location"),
            "employment_type": job.get("employment_type") or "Full-time",
            "status": a.get("status"),
            "cover_letter": (a.get("cover_letter") or "")[:240] or None,
            "resume_id": a.get("resume_id"),
            "has_resume": bool(a.get("resume_snapshot") or a.get("resume_id")),
            "created_at": a.get("created_at"),
        })

    recent_users = []
    for u in sorted(registered_users, key=lambda x: _parse_dt(x.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)[:10]:
        recent_users.append({
            "id": u.get("id"),
            "name": u.get("name"),
            "email": u.get("email"),
            "phone": u.get("phone"),
            "role": u.get("role"),
            "location": u.get("location"),
            "auth_provider": u.get("auth_provider", "email"),
            "is_active": u.get("is_active", True),
            "created_at": u.get("created_at"),
        })

    # Real activity stream constructed exclusively from real events
    activity_items = []
    for a in recent_apps[:8]:
        dt = _parse_dt(a.get("created_at")) or now
        activity_items.append({
            "type": "application",
            "text": f"{a.get('applicant_name') or 'Candidate'} applied for {a.get('job_title') or 'a job'}",
            "timestamp": dt,
        })
    for u in recent_users[:8]:
        dt = _parse_dt(u.get("created_at")) or now
        role_label = "Employer" if u.get("role") == "employer" else "Job Seeker"
        activity_items.append({
            "type": "user",
            "text": f"New {role_label} account created: {u.get('name')} ({u.get('email')})",
            "timestamp": dt,
        })
    for r in store.resumes.values():
        dt = _parse_dt(r.get("created_at")) or now
        owner = store.users.get(r.get("user_id", ""), {})
        full_name = (r.get("data") or {}).get("full_name") or owner.get("name") or "Candidate"
        activity_items.append({
            "type": "resume",
            "text": f"{full_name} saved resume: {r.get('title') or 'Resume'}",
            "timestamp": dt,
        })
    for log in store.audit_logs[-10:]:
        dt = _parse_dt(log.get("timestamp")) or now
        activity_items.append({
            "type": "admin",
            "text": log.get("details") or log.get("action"),
            "timestamp": dt,
        })

    activity_items.sort(key=lambda item: item["timestamp"], reverse=True)
    recent_activity = [
        {
            "type": item["type"],
            "text": item["text"],
            "timestamp": item["timestamp"].isoformat(),
        }
        for item in activity_items[:12]
    ]

    return {
        "kpis": kpis,
        "funnel": funnel,
        "daily_visits": daily_visits,
        "daily_applications": daily_applications,
        "categories_breakdown": categories_breakdown,
        "pipeline_matrix": paged_pipeline,
        "pipeline_pagination": pipeline_meta,
        "recent_applications": recent_apps,
        "recent_users": recent_users,
        "recent_activity": recent_activity,
        "timezone_meta": get_portal_time_meta(),
    }


@router.get("/visitors")
async def get_admin_visitors(
    days: int = Query(14, ge=1, le=365),
    include_recorded_daily: bool = Query(False),
    recorded_page: int = Query(1, ge=1),
    recorded_limit: int = Query(30, ge=1, le=100),
    include_recent: bool = Query(True),
    recent_page: int = Query(1, ge=1),
    recent_limit: int = Query(15, ge=1, le=50),
    admin: dict = Depends(require_admin),
):
    """Real website visitor analytics tracked from the public frontend (paginated, zero hardcoding)."""
    now = portal_now()
    today_key = now.strftime("%Y-%m-%d")
    visits_data = store.visits or {}
    daily_map = visits_data.get("daily", {})
    today_entry = daily_map.get(today_key, {})

    window_days = max(1, min(int(days or 14), 365))
    daily = []
    period_visits = 0
    period_unique_ids = set()

    for offset in range(window_days - 1, -1, -1):
        day_dt = now - timedelta(days=offset)
        day_str = day_dt.strftime("%Y-%m-%d")
        entry = daily_map.get(day_str, {})
        day_visits = int(entry.get("visits", 0))
        day_uids = list(entry.get("unique_ids", []))
        period_visits += day_visits
        period_unique_ids.update(day_uids)
        daily.append({
            "date": day_str,
            "label": day_dt.strftime("%b %d"),
            "visits": day_visits,
            "unique_visitors": len(day_uids),
            "is_today": day_str == today_key,
        })

    # Paginated historical daily breakdown (only built when requested, e.g. "All Recorded" tab)
    recorded_daily = []
    recorded_meta = {"total": len(daily_map), "page": recorded_page, "limit": recorded_limit, "total_pages": max(1, (len(daily_map) + recorded_limit - 1) // recorded_limit)}
    if include_recorded_daily:
        all_days_sorted = sorted(daily_map.keys(), reverse=True)
        paged_keys, recorded_meta = paginate_items(all_days_sorted, recorded_page, recorded_limit)
        for day_str in paged_keys:
            entry = daily_map.get(day_str, {})
            try:
                label = datetime.strptime(day_str, "%Y-%m-%d").strftime("%b %d, %Y")
            except Exception:
                label = day_str
            recorded_daily.append({
                "date": day_str,
                "label": label,
                "visits": int(entry.get("visits", 0)),
                "unique_visitors": len(entry.get("unique_ids", [])),
                "is_today": day_str == today_key,
            })

    recent_all = list(reversed(visits_data.get("recent", []))) if include_recent else []
    paged_recent, recent_meta = paginate_items(recent_all, recent_page, recent_limit) if include_recent else ([], {"total": 0, "page": 1, "limit": recent_limit, "total_pages": 1})
    return {
        "total_visits": int(visits_data.get("total_visits", 0)),
        "unique_visitors": len(visits_data.get("unique_visitor_ids", [])),
        "visits_today": int(today_entry.get("visits", 0)),
        "unique_visitors_today": len(today_entry.get("unique_ids", [])),
        "days": window_days,
        "period_totals": {
            "days": window_days,
            "visits": period_visits,
            "unique_visitors": len(period_unique_ids),
        },
        "daily": daily,
        "recorded_daily": recorded_daily,
        "recorded_daily_pagination": recorded_meta,
        "recent": paged_recent,
        "recent_pagination": recent_meta,
        "timezone_meta": get_portal_time_meta(),
    }


class BlockIpRequest(BaseModel):
    ip: str
    reason: str = "Blocked by administrator"


class AllowIpRequest(BaseModel):
    ip: str
    note: str = "Whitelisted by administrator"


class AllowEmailRequest(BaseModel):
    email: str
    note: str = "Whitelisted developer/team email"


class SecurityPolicyUpdateRequest(BaseModel):
    geo_restriction_enabled: Optional[bool] = None
    allowed_countries: Optional[List[str]] = None
    allowed_ips: Optional[List[str]] = None
    allowed_emails: Optional[List[str]] = None
    block_message: Optional[str] = None
    proxy_block_message: Optional[str] = None
    block_proxy_vpn: Optional[bool] = None
    block_datacenter_vpn: Optional[bool] = None
    auto_ban_vpn_ips: Optional[bool] = None
    auto_ban_non_us_ips: Optional[bool] = None
    auto_ban_scanners: Optional[bool] = None
    persistent_sessions_enabled: Optional[bool] = None
    session_idle_timeout_minutes: Optional[int] = None
    block_scraper_bots: Optional[bool] = None
    block_automation_tools: Optional[bool] = None
    ignore_bot_visits_in_analytics: Optional[bool] = None
    blocked_bot_agents: Optional[List[str]] = None
    blocked_bot_isps: Optional[List[str]] = None


@router.get("/traffic")
async def get_live_traffic_intelligence(
    request: Request,
    visitor_page: int = Query(1, ge=1),
    visitor_limit: int = Query(25, ge=1, le=100),
    visitor_filter: str = Query("all"),
    q: str = Query(""),
    session_page: int = Query(1, ge=1),
    session_limit: int = Query(25, ge=1, le=100),
    consent_page: int = Query(1, ge=1),
    consent_limit: int = Query(25, ge=1, le=100),
    include_visited_pages: bool = Query(False),
    admin: dict = Depends(require_admin),
):
    """
    Complete real-time visitor & security intelligence (paginated):
    Visitor IP, Country, City, ISP, Bot/Suspicious scoring, Page Visited trail,
    Logged-in User, Time Online, and active 30-min idle sessions.
    """
    viewer_ip = extract_client_ip(request)
    viewer_country = (request.headers.get("cf-ipcountry") or "").strip().upper()
    return build_admin_traffic_intelligence(
        visitor_page=visitor_page,
        visitor_limit=visitor_limit,
        visitor_filter=visitor_filter,
        q=q,
        session_page=session_page,
        session_limit=session_limit,
        consent_page=consent_page,
        consent_limit=consent_limit,
        include_visited_pages=include_visited_pages,
        viewer_ip=viewer_ip,
        viewer_country=viewer_country,
    )


@router.get("/traffic/visitors/{visitor_id}")
async def get_traffic_visitor_detail(visitor_id: str, admin: dict = Depends(require_admin)):
    detail = get_visitor_telemetry_detail(visitor_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Visitor not found")
    return detail


@router.post("/sessions/{session_id}/force-logoff")
async def admin_force_logoff_session(session_id: str, admin: dict = Depends(require_admin)):
    ok = force_logoff_session(session_id, admin_email=admin.get("email", "admin"))
    if not ok:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"ok": True, "session_id": session_id, "message": "User session force-logged off."}


@router.post("/users/{user_id}/force-logoff")
async def admin_force_logoff_user(user_id: str, admin: dict = Depends(require_admin)):
    if user_id not in store.users:
        raise HTTPException(status_code=404, detail="User not found")
    count = force_logoff_user(user_id, admin_email=admin.get("email", "admin"))
    return {"ok": True, "user_id": user_id, "terminated_sessions": count}


@router.post("/sessions/sweep-idle")
async def admin_sweep_idle_sessions(admin: dict = Depends(require_admin)):
    expired = sweep_idle_sessions()
    return {"ok": True, "expired_sessions": expired}


@router.get("/security/policy")
async def admin_get_security_policy(request: Request, admin: dict = Depends(require_admin)):
    return {
        **get_security_policy(),
        "viewer_ip": extract_client_ip(request),
        "viewer_country": (request.headers.get("cf-ipcountry") or "").strip().upper(),
    }


@router.put("/security/policy")
async def admin_update_security_policy(req: SecurityPolicyUpdateRequest, admin: dict = Depends(require_admin)):
    policy = update_security_policy(
        req.model_dump(exclude_none=True),
        admin_email=admin.get("email", "admin"),
    )
    gateway_cache.invalidate_prefix("/api/v1/security/policy")
    return {"ok": True, "security_policy": policy}


@router.post("/security/allow-ip")
async def admin_allow_ip(req: AllowIpRequest, admin: dict = Depends(require_admin)):
    ip = (req.ip or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="Valid IP required")
    policy = add_allowed_ip(ip, note=req.note, admin_email=admin.get("email", "admin"))
    return {"ok": True, "ip": ip, "security_policy": policy}


@router.post("/security/remove-allowed-ip")
async def admin_remove_allowed_ip(req: AllowIpRequest, admin: dict = Depends(require_admin)):
    ip = (req.ip or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="Valid IP required")
    policy = remove_allowed_ip(ip, admin_email=admin.get("email", "admin"))
    return {"ok": True, "ip": ip, "security_policy": policy}


@router.post("/security/allow-email")
async def admin_allow_email(req: AllowEmailRequest, admin: dict = Depends(require_admin)):
    email = (req.email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Valid email required")
    policy = add_allowed_email(email, note=req.note, admin_email=admin.get("email", "admin"))
    return {"ok": True, "email": email, "security_policy": policy}


@router.post("/security/remove-allowed-email")
async def admin_remove_allowed_email(req: AllowEmailRequest, admin: dict = Depends(require_admin)):
    email = (req.email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Valid email required")
    policy = remove_allowed_email(email, admin_email=admin.get("email", "admin"))
    return {"ok": True, "email": email, "security_policy": policy}


@router.post("/security/enforce-non-us-proxy-block")
async def admin_enforce_non_us_and_proxy_block(admin: dict = Depends(require_admin)):
    """Immediately block all cached non-allowlisted non-US and Proxy/VPN/Datacenter IPs across the platform."""
    pol = update_security_policy(
        {
            "geo_restriction_enabled": True,
            "block_proxy_vpn": True,
            "block_datacenter_vpn": True,
        },
        admin_email=admin.get("email", "admin"),
    )
    allowed_set = set(pol.get("allowed_ips") or [])
    allowed_cc = set(pol.get("allowed_countries") or ["US"])
    now_iso = datetime.now(timezone.utc).isoformat()
    added_count = 0

    for prof in store.visitor_profiles.values():
        ip = str(prof.get("ip") or "").strip()
        if not ip or ip in allowed_set or prof.get("user_role") in ("admin", "super_admin"):
            continue
        if ip.startswith(("127.", "10.", "192.168.", "::1")):
            continue
        cc = str(prof.get("country_code") or "").strip().upper()
        is_proxy = bool(prof.get("proxy"))
        is_dc = bool(prof.get("hosting"))
        is_foreign = bool(len(cc) == 2 and cc not in ("LOCAL", "XX") and cc not in allowed_cc)
        if (is_foreign or is_proxy or is_dc) and ip not in store.blocked_ips:
            reason = (
                "Blocked Proxy/VPN/Datacenter IP by administrator policy"
                if (is_proxy or is_dc)
                else f"Blocked non-USA country ({cc}) by administrator policy"
            )
            store.blocked_ips[ip] = {
                "ip": ip,
                "reason": reason,
                "blocked_by": admin.get("email", "admin"),
                "blocked_at": now_iso,
            }
            added_count += 1

    store.save_state(immediate=True, scope="telemetry")
    return {"ok": True, "newly_blocked_ips": added_count, "security_policy": pol}


@router.post("/security/block-all-vpn-datacenter")
async def admin_block_all_vpn_datacenter(admin: dict = Depends(require_admin)):
    """Block all cached/known VPN, Proxy, Tor & Datacenter spy IPs while leaving home ISPs open."""
    res = sweep_and_block_vpn_datacenter(admin_email=admin.get("email", "admin"))
    return {"ok": True, **res}


@router.post("/security/block-ip")
async def admin_block_ip(req: BlockIpRequest, admin: dict = Depends(require_admin)):
    ip = (req.ip or "").strip()
    if ip:
        remove_allowed_ip(ip, admin_email=admin.get("email", "admin"))
    if not ip or ip == "unknown":
        raise HTTPException(status_code=400, detail="Invalid IP address")
    now_iso = datetime.now(timezone.utc).isoformat()
    store.blocked_ips[ip] = {
        "ip": ip,
        "reason": req.reason or "Blocked by administrator",
        "blocked_by": admin.get("email", "admin"),
        "blocked_at": now_iso,
    }
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email", "admin"),
        "action": "BLOCK_IP",
        "resource_type": "SECURITY",
        "resource_id": ip,
        "details": f"Blocked IP {ip}: {req.reason}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    return {"ok": True, "blocked": store.blocked_ips[ip]}


class CookieConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    title: Optional[str] = None
    message: Optional[str] = None
    reject_label: Optional[str] = None
    accept_label: Optional[str] = None
    accept_all_label: Optional[str] = None
    privacy_url: Optional[str] = None
    hide_pill_until_hover: Optional[bool] = None
    pill_label: Optional[str] = None
    corner_hover_zone_px: Optional[int] = None


@router.get("/cookie-config")
async def admin_get_cookie_config(admin: dict = Depends(require_admin)):
    return get_cookie_config()


@router.put("/cookie-config")
async def admin_update_cookie_config(
    req: CookieConfigUpdate,
    admin: dict = Depends(require_admin),
):
    updated = update_cookie_config(
        req.model_dump(exclude_unset=True),
        admin_email=admin.get("email", "admin"),
    )
    gateway_cache.invalidate_prefix("/api/v1/analytics/cookie-config")
    return updated


@router.post("/security/unblock-ip")
async def admin_unblock_ip(req: BlockIpRequest, admin: dict = Depends(require_admin)):
    ip = (req.ip or "").strip()
    removed = store.blocked_ips.pop(ip, None)
    if removed:
        store.audit_logs.append({
            "id": f"log_{uuid.uuid4().hex[:8]}",
            "admin_email": admin.get("email", "admin"),
            "action": "UNBLOCK_IP",
            "resource_type": "SECURITY",
            "resource_id": ip,
            "details": f"Unblocked IP {ip}",
            "timestamp": datetime.now(timezone.utc),
        })
        store.save_state()
    return {"ok": True, "ip": ip}


@router.get("/users")
async def get_all_users(
    role: Optional[str] = None,
    q: Optional[str] = None,
    include_admins: bool = False,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    now = datetime.now(timezone.utc)
    app_counts: Dict[str, int] = defaultdict(int)
    for a in store.applications.values():
        uid = a.get("user_id")
        if uid:
            app_counts[uid] += 1
    res_counts: Dict[str, int] = defaultdict(int)
    for r in store.resumes.values():
        uid = r.get("user_id")
        if uid:
            res_counts[uid] += 1
    job_counts: Dict[str, int] = defaultdict(int)
    for j in store.jobs.values():
        uid = j.get("employer_id")
        if uid:
            job_counts[uid] += 1

    # Fallback IP index from active/historical sessions and visitor profiles for legacy accounts
    user_latest_ip: Dict[str, str] = {}
    for sess in store.sessions.values():
        suid = sess.get("user_id")
        sip = (sess.get("ip") or "").strip()
        if suid and sip and sip != "unknown":
            user_latest_ip[suid] = sip
    for prof in store.visitor_profiles.values():
        puid = prof.get("user_id")
        pip = (prof.get("ip") or "").strip()
        if puid and pip and pip != "unknown" and puid not in user_latest_ip:
            user_latest_ip[puid] = pip

    counts = {"all": 0, "job_seeker": 0, "employer": 0}
    q_clean = (q or "").strip().lower()
    users_list = []
    for u in store.users.values():
        u_role = u.get("role")
        if not include_admins and u_role in ["admin", "super_admin"]:
            continue
        counts["all"] += 1
        if u_role == "job_seeker":
            counts["job_seeker"] += 1
        elif u_role == "employer":
            counts["employer"] += 1

        if role and role != "all" and u_role != role:
            continue

        uid = u.get("id") or ""
        reg_ip = (u.get("registration_ip") or "").strip() or user_latest_ip.get(uid, "")
        last_ip = (u.get("last_ip") or "").strip() or user_latest_ip.get(uid, "") or reg_ip
        primary_ip = last_ip or reg_ip
        geo = store.ip_geo_cache.get(primary_ip) or {}
        is_ip_restricted = bool(
            (last_ip and last_ip in store.blocked_ips)
            or (reg_ip and reg_ip in store.blocked_ips)
        )

        if q_clean:
            hay = (
                f"{u.get('name') or ''} {u.get('email') or ''} {u.get('location') or ''} "
                f"{u.get('phone') or ''} {reg_ip} {last_ip}"
            ).lower()
            if q_clean not in hay:
                continue

        safe = u.copy()
        safe.pop("hashed_password", None)
        safe["avatar_url"] = slim_media_ref(safe.get("avatar_url"))
        safe["registration_ip"] = reg_ip or None
        safe["registration_country"] = u.get("registration_country") or geo.get("country_code") or None
        safe["last_ip"] = last_ip or None
        safe["last_ip_country"] = u.get("last_ip_country") or geo.get("country_code") or None
        safe["ip_city"] = geo.get("city") or None
        safe["ip_country"] = geo.get("country") or None
        safe["ip_restricted"] = is_ip_restricted
        safe["applications_count"] = app_counts.get(uid, 0)
        safe["resumes_count"] = res_counts.get(uid, 0)
        safe["posted_jobs_count"] = job_counts.get(uid, 0)
        safe["created_at"] = u.get("created_at")
        safe["updated_at"] = u.get("updated_at")
        users_list.append(safe)

    users_list.sort(key=lambda x: _parse_dt(x.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    paged_users, meta = paginate_items(users_list, page, limit)
    return {"users": paged_users, "counts": counts, **meta}


@router.patch("/users/{user_id}/status")
async def update_user_status(user_id: str, is_active: bool, admin: dict = Depends(require_admin)):
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")


class UserRestrictIpRequest(BaseModel):
    restrict: bool = True
    ip: Optional[str] = None
    reason: str = "IP restricted for user account by administrator"


@router.post("/users/{user_id}/restrict-ip")
async def admin_restrict_user_ip(
    user_id: str,
    req: UserRestrictIpRequest,
    admin: dict = Depends(require_admin),
):
    """Block/restrict or unblock the registered/latest IP address(es) associated with a user account."""
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    target_ips: List[str] = []
    explicit_ip = (req.ip or "").strip()
    if explicit_ip and explicit_ip != "unknown":
        target_ips.append(explicit_ip)
    else:
        for candidate in (user.get("last_ip"), user.get("registration_ip")):
            c_ip = str(candidate or "").strip()
            if c_ip and c_ip != "unknown" and c_ip not in target_ips:
                target_ips.append(c_ip)
        for sess in store.sessions.values():
            if sess.get("user_id") == user_id:
                s_ip = str(sess.get("ip") or "").strip()
                if s_ip and s_ip != "unknown" and s_ip not in target_ips:
                    target_ips.append(s_ip)

    if not target_ips:
        raise HTTPException(status_code=400, detail="No recorded IP address found for this user account yet.")

    now_iso = datetime.now(timezone.utc).isoformat()
    admin_email = admin.get("email", "admin")
    if req.restrict:
        for tip in target_ips:
            if tip in (store.security_policy or {}).get("allowed_ips", []):
                remove_allowed_ip(tip, admin_email=admin_email)
            store.blocked_ips[tip] = {
                "ip": tip,
                "reason": req.reason or f"IP restricted for user {user.get('email')}",
                "blocked_by": admin_email,
                "blocked_at": now_iso,
            }
        force_logoff_user(user_id, admin_email=admin_email)
    else:
        for tip in target_ips:
            store.blocked_ips.pop(tip, None)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "RESTRICT_USER_IP" if req.restrict else "UNRESTRICT_USER_IP",
        "resource_type": "USER",
        "resource_id": user_id,
        "details": f"{'Restricted' if req.restrict else 'Unblocked'} IP(s) {', '.join(target_ips)} for {user.get('email')}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    return {"ok": True, "restricted": req.restrict, "ips": target_ips}

    user["is_active"] = is_active
    user["updated_at"] = datetime.now(timezone.utc)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "USER_STATUS_UPDATED",
        "resource_type": "USER",
        "resource_id": user_id,
        "details": f"Set user {user['email']} active status to {is_active}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()

    return {"message": "User status updated", "is_active": is_active}


@router.patch("/users/{user_id}")
async def admin_update_user(
    user_id: str,
    payload: Dict[str, Any] = Body(...),
    admin: dict = Depends(require_admin),
):
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    allowed = {"name", "email", "phone", "role", "location", "headline", "is_active", "is_verified"}
    for k, v in payload.items():
        if k in allowed and v is not None:
            if k == "role" and user.get("role") in ["admin", "super_admin"]:
                continue
            user[k] = v
    user["updated_at"] = datetime.now(timezone.utc)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "USER_UPDATED_ADMIN",
        "resource_type": "USER",
        "resource_id": user_id,
        "details": f"Updated account details for {user.get('email')}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    safe = user.copy()
    safe.pop("hashed_password", None)
    return {"message": "User updated", "user": safe}


@router.delete("/users/{user_id}")
async def admin_delete_user(user_id: str, admin: dict = Depends(require_admin)):
    pending = store.pending_user_deletions.get(user_id)
    user = store.users.get(user_id)
    if not user and not pending:
        raise HTTPException(status_code=404, detail="User not found")
    if user and user.get("role") in ["admin", "super_admin"]:
        raise HTTPException(status_code=400, detail="Cannot delete Super Admin account")
    if not db_manager.is_connected or db_manager.db is None:
        raise HTTPException(status_code=503, detail="Database unavailable. Retry deletion when it is connected.")

    if not pending:
        affected = {
            cid: list(conv.get("participants") or [])
            for cid, conv in store.conversations.items()
            if user_id in (conv.get("participants") or [])
            or any(str(m.get("sender_id") or "") == user_id for m in store.chat_messages.get(cid, []))
        }
        email = user.get("email", user_id)
        cascade = store.purge_user_cascade(user_id)
        pending = {"cascade": cascade, "conversations": affected}
        store.pending_user_deletions[user_id] = pending
        store.audit_logs.append({
            "id": f"log_{uuid.uuid4().hex[:8]}",
            "admin_email": admin.get("email"),
            "action": "USER_DELETED_ADMIN",
            "resource_type": "USER",
            "resource_id": user_id,
            "details": (
                f"Deleted user account: {email} "
                f"(removed {cascade['deleted_conversations']} chats, "
                f"{cascade['deleted_messages']} messages, "
                f"{cascade['deleted_applications']} applications, "
                f"{cascade['deleted_resumes']} resumes)"
            ),
            "timestamp": datetime.now(timezone.utc),
        })
    try:
        await store.persist_user_deletion()
    except Exception:
        store.save_state(immediate=True, scope="all")
        raise HTTPException(
            status_code=503,
            detail="Deletion could not be fully confirmed. Retry this user deletion.",
        )
    store.pending_user_deletions.pop(user_id, None)
    store.save_state(immediate=True, scope="all")

    from app.routers.chat import manager
    await manager.close_user(user_id)
    for cid, participants in pending["conversations"].items():
        for participant in participants:
            if participant != user_id:
                await manager.send_to_user(participant, {"type": "conversation_deleted", "conversation_id": cid})
        await manager.broadcast_to_admins({"type": "admin_chat_deleted", "conversation_id": cid})
    cascade = pending["cascade"]
    return {"message": "User and all chat history deleted successfully", **cascade}


def _resolve_job_poster(job: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve full poster account metadata from backend store/audit logs (never hard-coded)."""
    emp_id = str(job.get("employer_id") or "").strip()
    poster = store.users.get(emp_id) if emp_id else None
    if poster:
        return {
            "id": poster.get("id"),
            "name": poster.get("name"),
            "email": poster.get("email"),
            "phone": poster.get("phone"),
            "role": poster.get("role"),
            "location": poster.get("location"),
            "preferred_location": poster.get("preferred_location"),
            "headline": poster.get("headline"),
            "is_active": poster.get("is_active", True),
            "created_at": poster.get("created_at"),
            "source": "registered_account",
        }

    # Recover admin email from job record or JOB_CREATED_ADMIN audit log when posted by Super Admin
    admin_email = job.get("posted_by_email")
    if not admin_email:
        jid = job.get("id")
        for log in reversed(store.audit_logs):
            if log.get("resource_type") == "JOB" and log.get("resource_id") == jid and log.get("admin_email"):
                admin_email = log.get("admin_email")
                break
    if not admin_email and ("admin" in emp_id.lower()):
        admin_email = settings.SUPER_ADMIN_EMAIL

    return {
        "id": emp_id or None,
        "name": job.get("employer_name") or ("Super Admin" if "admin" in emp_id.lower() else None),
        "email": admin_email,
        "phone": job.get("contact_phone"),
        "role": "super_admin" if "admin" in emp_id.lower() else "employer",
        "location": None,
        "preferred_location": None,
        "headline": None,
        "is_active": True,
        "created_at": None,
        "source": "admin_account" if "admin" in emp_id.lower() else "job_record",
    }


@router.get("/jobs")
async def get_all_jobs_admin(
    moderation_status: Optional[str] = None,
    q: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    now = datetime.now(timezone.utc)
    app_counts: Dict[str, int] = defaultdict(int)
    for a in store.applications.values():
        jid = a.get("job_id")
        if jid:
            app_counts[jid] += 1

    q_clean = (q or "").strip().lower()
    enriched = []
    for j in store.jobs.values():
        if moderation_status and moderation_status != "all" and j.get("moderation_status") != moderation_status:
            continue
        poster_info = _resolve_job_poster(j)
        if q_clean:
            hay = " ".join([
                str(j.get("title") or ""),
                str(j.get("company") or ""),
                str(j.get("location") or ""),
                str(j.get("category") or ""),
                str(poster_info.get("name") or ""),
                str(poster_info.get("email") or ""),
                str(poster_info.get("id") or ""),
            ]).lower()
            if q_clean not in hay:
                continue
        j_copy = j.copy()
        j_copy["applications_count"] = app_counts.get(j.get("id") or "", 0)
        j_copy["posted_by"] = poster_info
        enriched.append(j_copy)

    enriched.sort(key=lambda x: _parse_dt(x.get("created_at")) or now, reverse=True)
    paged_jobs, meta = paginate_items(enriched, page, limit)
    return {"jobs": paged_jobs, **meta}


@router.patch("/jobs/{job_id}/moderation")
async def moderate_job(
    job_id: str,
    status: str = Query(..., pattern="^(approved|rejected|pending)$"),
    admin: dict = Depends(require_admin),
):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    job["moderation_status"] = status
    if status == "rejected":
        job["status"] = "closed"
    elif status == "approved":
        job["status"] = "active"
    job["updated_at"] = datetime.now(timezone.utc)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": f"JOB_{status.upper()}",
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": f"Admin {status} job posting: {job['title']} at {job['company']}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state(bump_catalog=True)
    await sync_store_categories_to_cms()

    return {"message": f"Job moderation status updated to {status}", "job": job}


@router.post("/jobs")
async def admin_create_job(req: JobCreate, admin: dict = Depends(require_admin)):
    """Allows Super Admin to directly create and auto-approve job postings (with AI duplicate check)."""
    from app.services.grok_service import analyze_duplicate_job

    dup = await analyze_duplicate_job(req.model_dump(), list(store.jobs.values()))
    if dup.get("is_duplicate"):
        raise HTTPException(
            status_code=409,
            detail={
                "message": "This job has already been posted.",
                "reason": dup.get("reason"),
                "confidence": dup.get("confidence"),
                "matched_job": dup.get("matched_job"),
            },
        )

    job_id = f"job_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)

    import re as _re
    new_job = req.model_dump()
    bind_job_category(new_job)
    clean_biz_addr = _re.sub(r"\s+", " ", str(new_job.get("business_address") or "")).strip() or None
    biz_lat = new_job.get("business_lat")
    biz_lon = new_job.get("business_lon")
    biz_map_url = new_job.get("business_map_url")
    loc_str = str(new_job.get("location") or "").strip()
    city_val = str(new_job.get("city") or "").strip()
    state_val = str(new_job.get("state") or "").strip()
    if loc_str:
        parts = [p.strip() for p in loc_str.split(",") if p.strip()]
        if parts and ("city" not in req.model_fields_set or not city_val):
            city_val = parts[0]
        if len(parts) >= 2 and not state_val:
            cand_st = parts[1].replace("USA", "").strip()
            if len(cand_st) == 2:
                state_val = cand_st.upper()
    from app.services.nearby_business_service import build_business_map_url, resolve_business_pin
    biz_lat, biz_lon, biz_precision = await resolve_business_pin(
        clean_biz_addr, city_val, state_val, biz_lat, biz_lon
    )
    biz_map_url = build_business_map_url(clean_biz_addr, biz_lat, biz_lon)

    new_job.update({
        "id": job_id,
        "employer_id": admin.get("sub"),
        "employer_name": req.company or "Desi Jobs Official",
        "posted_by_email": admin.get("email"),
        "city": city_val or new_job.get("city") or "",
        "state": state_val or new_job.get("state") or "",
        "business_address": clean_biz_addr,
        "business_lat": biz_lat,
        "business_lon": biz_lon,
        "business_geo_precision": biz_precision,
        "business_map_url": biz_map_url,
        "status": "active",
        "moderation_status": "approved",
        "applications_count": 0,
        "views_count": 0,
        "created_at": now,
        "updated_at": now,
    })

    new_job = normalize_job_copy(new_job)
    store.jobs[job_id] = new_job
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "JOB_CREATED_ADMIN",
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": f"Super Admin posted new job: {new_job['title']}",
        "timestamp": now,
    })
    store.save_state(bump_catalog=True)
    await sync_store_categories_to_cms()
    return new_job


@router.patch("/jobs/{job_id}")
async def admin_update_job(
    job_id: str,
    req: JobUpdate,
    admin: dict = Depends(require_admin),
):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    import re as _re
    update_fields = normalize_job_copy(req.model_dump(exclude_unset=True, exclude_none=True))
    if "business_address" in req.model_fields_set and req.business_address is None:
        update_fields["business_address"] = None
    from app.services.nearby_business_service import business_location_update
    location_fields = await business_location_update(dict(job), update_fields)
    bind_job_category(update_fields)
    for k, v in update_fields.items():
        if v is not None:
            job[k] = v

    if "location" in update_fields and update_fields.get("location"):
        loc_parts = [p.strip() for p in str(update_fields["location"]).split(",") if p.strip()]
        if loc_parts and "city" not in update_fields:
            job["city"] = loc_parts[0]
        if len(loc_parts) >= 2:
            cand_st = loc_parts[1].replace("USA", "").strip()
            if len(cand_st) == 2:
                job["state"] = cand_st.upper()

    job.update(location_fields)

    if update_fields.get("status") == "active":
        job["closure_reason"] = None
        job["closed_at"] = None
    elif update_fields.get("status") in ("expired", "closed") and not job.get("closed_at"):
        job["closed_at"] = datetime.now(timezone.utc)
        job.setdefault("closure_reason", update_fields.get("closure_reason") or "closed_without_hire")
    job["updated_at"] = datetime.now(timezone.utc)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "JOB_UPDATED_ADMIN",
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": f"Updated job: {job.get('title')} at {job.get('company')}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state(bump_catalog=True)
    await sync_store_categories_to_cms()
    j_copy = job.copy()
    j_copy["posted_by"] = _resolve_job_poster(job)
    return {"message": "Job updated", "job": j_copy}


@router.delete("/jobs/{job_id}")
async def admin_delete_job(job_id: str, admin: dict = Depends(require_admin)):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    title = job.get("title", job_id)
    del store.jobs[job_id]
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "JOB_DELETED_ADMIN",
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": f"Deleted job listing: {title}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state(bump_catalog=True)
    await sync_store_categories_to_cms()
    return {"message": "Job deleted successfully"}


def _serialize_admin_application(a: Dict[str, Any], include_resume: bool = False) -> Dict[str, Any]:
    job = store.jobs.get(a.get("job_id", ""), {})
    snap = a.get("resume_snapshot")
    row = {
        "id": a.get("id"),
        "job_id": a.get("job_id"),
        "user_id": a.get("user_id"),
        "applicant_name": a.get("full_name"),
        "applicant_email": a.get("email"),
        "applicant_phone": a.get("phone"),
        "job_title": a.get("job_title") or job.get("title"),
        "company": a.get("company_name") or job.get("company"),
        "job_location": a.get("job_location") or job.get("location"),
        "employment_type": job.get("employment_type") or "Full-time",
        "status": a.get("status"),
        "cover_letter": a.get("cover_letter") if include_resume else ((a.get("cover_letter") or "")[:240] or None),
        "resume_id": a.get("resume_id"),
        "has_resume": bool(snap or a.get("resume_id")),
        "employer_notes": a.get("employer_notes"),
        "created_at": a.get("created_at"),
        "updated_at": a.get("updated_at"),
    }
    if include_resume:
        row["resume_snapshot"] = snap
    return row


@router.get("/applications")
async def get_all_applications_admin(
    status: Optional[str] = None,
    q: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    include_resume: bool = Query(False),
    admin: dict = Depends(require_admin),
):
    now = datetime.now(timezone.utc)
    q_clean = (q or "").strip().lower()
    apps = list(store.applications.values())
    apps.sort(key=lambda x: _parse_dt(x.get("created_at")) or now, reverse=True)

    filtered = []
    for a in apps:
        if status and status != "all" and a.get("status") != status:
            continue
        row = _serialize_admin_application(a, include_resume=include_resume)
        if q_clean:
            hay = f"{row.get('applicant_name') or ''} {row.get('applicant_email') or ''} {row.get('job_title') or ''} {row.get('company') or ''}".lower()
            if q_clean not in hay:
                continue
        filtered.append(row)

    paged, meta = paginate_items(filtered, page, limit)
    return {"applications": paged, **meta}


@router.get("/applications/{application_id}")
async def get_admin_application_detail(application_id: str, admin: dict = Depends(require_admin)):
    a = store.applications.get(application_id)
    if not a:
        raise HTTPException(status_code=404, detail="Application not found")
    return _serialize_admin_application(a, include_resume=True)


@router.patch("/applications/{application_id}/status")
async def admin_update_application_status(
    application_id: str,
    status: str = Query(...),
    notes: Optional[str] = None,
    admin: dict = Depends(require_admin),
):
    app = store.applications.get(application_id)
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")

    old_status = app.get("status")
    app["status"] = status
    if notes is not None:
        app["employer_notes"] = notes
    app["updated_at"] = datetime.now(timezone.utc)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "APPLICATION_STATUS_UPDATED",
        "resource_type": "APPLICATION",
        "resource_id": application_id,
        "details": f"Changed {app.get('full_name')}'s status from {old_status} to {status}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    if app.get("status") != old_status:
        await send_status_update_email(
            applicant_email=app.get("email", ""),
            applicant_name=app.get("full_name", "Candidate"),
            job_title=app.get("job_title", "Position"),
            new_status=status,
        )
    return {"message": "Application status updated", "application": app}


@router.patch("/applications/{application_id}")
async def admin_update_application(
    application_id: str,
    payload: Dict[str, Any] = Body(...),
    admin: dict = Depends(require_admin),
):
    app = store.applications.get(application_id)
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")

    for k in ["full_name", "email", "phone", "status", "cover_letter", "employer_notes"]:
        if k in payload and payload[k] is not None:
            app[k] = payload[k]
    app["updated_at"] = datetime.now(timezone.utc)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "APPLICATION_UPDATED_ADMIN",
        "resource_type": "APPLICATION",
        "resource_id": application_id,
        "details": f"Edited application for {app.get('full_name')}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    return {"message": "Application updated", "application": app}


@router.delete("/applications/{application_id}")
async def admin_delete_application(application_id: str, admin: dict = Depends(require_admin)):
    app = store.applications.get(application_id)
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")

    applicant_name = app.get("full_name", application_id)
    job = store.jobs.get(app.get("job_id", ""))
    if job and int(job.get("applications_count", 0)) > 0:
        job["applications_count"] = int(job.get("applications_count", 0)) - 1
    del store.applications[application_id]

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "APPLICATION_DELETED_ADMIN",
        "resource_type": "APPLICATION",
        "resource_id": application_id,
        "details": f"Deleted application from {applicant_name}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    return {"message": "Application deleted successfully"}


def _slim_resume_data(r_data: Any) -> Dict[str, Any]:
    if not isinstance(r_data, dict):
        return {}
    return {
        "full_name": r_data.get("full_name"),
        "email": r_data.get("email"),
        "phone": r_data.get("phone"),
        "location": r_data.get("location"),
        "headline": r_data.get("headline"),
        "professional_summary": (r_data.get("professional_summary") or "")[:180] or None,
        "skills": list(r_data.get("skills") or [])[:6],
    }


def _collect_admin_resumes() -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc)
    items: List[Dict[str, Any]] = []
    seen_ids = set()

    for r in store.resumes.values():
        seen_ids.add(r.get("id"))
        owner = store.users.get(r.get("user_id", ""), {})
        r_data = r.get("data") or {}
        r_copy = r.copy()
        r_copy["owner_name"] = owner.get("name") or r_data.get("full_name") or "Candidate"
        r_copy["owner_email"] = owner.get("email") or r_data.get("email") or ""
        r_copy["owner_avatar"] = owner.get("avatar_url") or r_data.get("photo_url")
        r_copy["location"] = r_data.get("location") or owner.get("location") or "USA"
        items.append(r_copy)

    # Also surface any application resume snapshots not yet stored in store.resumes
    for a in store.applications.values():
        snap = a.get("resume_snapshot")
        rid = a.get("resume_id")
        if snap and (not rid or rid not in seen_ids):
            owner = store.users.get(a.get("user_id", ""), {})
            synth_id = rid or f"app_snap_{a.get('id')}"
            if synth_id in seen_ids:
                continue
            seen_ids.add(synth_id)
            items.append({
                "id": synth_id,
                "user_id": a.get("user_id"),
                "title": f"{a.get('full_name') or 'Candidate'} — {a.get('job_title') or 'Application'}",
                "data": snap,
                "is_default": False,
                "source_type": "application",
                "owner_name": owner.get("name") or a.get("full_name") or "Candidate",
                "owner_email": owner.get("email") or a.get("email") or "",
                "owner_avatar": owner.get("avatar_url") or (snap.get("photo_url") if isinstance(snap, dict) else None),
                "location": (snap.get("location") if isinstance(snap, dict) else None) or a.get("job_location") or owner.get("location") or "USA",
                "created_at": a.get("created_at"),
                "updated_at": a.get("updated_at"),
            })

    items.sort(key=lambda x: _parse_dt(x.get("created_at")) or now, reverse=True)
    return items


@router.get("/resumes")
async def get_all_resumes_admin(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    source_type: Optional[str] = None,
    q: Optional[str] = None,
    include_data: bool = Query(False),
    admin: dict = Depends(require_admin),
):
    """Returns paginated saved resumes (with slim metadata by default; full data via /admin/resumes/{id})."""
    all_items = _collect_admin_resumes()
    summary = {
        "total_all": len(all_items),
        "ai_scan_count": sum(1 for r in all_items if r.get("source_type") in ("photo_ai", "ai_image")),
        "builder_count": sum(1 for r in all_items if r.get("source_type") == "manual"),
        "application_count": sum(1 for r in all_items if r.get("source_type") == "application"),
    }

    q_clean = (q or "").strip().lower()
    filtered = []
    for item in all_items:
        if source_type and source_type != "all":
            if source_type == "ai":
                if item.get("source_type") not in ("photo_ai", "ai_image"):
                    continue
            elif item.get("source_type") != source_type:
                continue
        if q_clean:
            d = item.get("data") or {}
            hay = f"{item.get('title') or ''} {item.get('owner_name') or ''} {item.get('owner_email') or ''} {item.get('location') or ''} {d.get('full_name') or ''}".lower()
            if q_clean not in hay:
                continue
        if include_data:
            filtered.append(item)
        else:
            slim = item.copy()
            slim["owner_avatar"] = slim_media_ref(slim.get("owner_avatar"))
            slim["data"] = _slim_resume_data(slim.get("data"))
            filtered.append(slim)

    paged, meta = paginate_items(filtered, page, limit)
    return {"resumes": paged, "summary": summary, **meta}


@router.get("/resumes/{resume_id}")
async def get_admin_resume_detail(resume_id: str, admin: dict = Depends(require_admin)):
    all_items = _collect_admin_resumes()
    found = next((item for item in all_items if item.get("id") == resume_id), None)
    if not found:
        raise HTTPException(status_code=404, detail="Resume not found")
    return found


@router.patch("/resumes/{resume_id}")
async def admin_update_resume(
    resume_id: str,
    payload: Dict[str, Any] = Body(...),
    admin: dict = Depends(require_admin),
):
    r = store.resumes.get(resume_id)
    if not r and resume_id.startswith("app_snap_"):
        app_id = resume_id.replace("app_snap_", "", 1)
        app = store.applications.get(app_id)
        if app and isinstance(app.get("resume_snapshot"), dict):
            snap = app["resume_snapshot"]
            for field in ["full_name", "email", "phone", "location", "headline", "professional_summary", "skills"]:
                if field in payload and payload[field] is not None:
                    snap[field] = payload[field]
            app["updated_at"] = datetime.now(timezone.utc)
            store.save_state()
            return {"message": "Resume snapshot updated", "resume": {"id": resume_id, "title": payload.get("title") or app.get("job_title"), "data": snap}}
    if not r:
        raise HTTPException(status_code=404, detail="Resume not found")

    if "title" in payload and payload["title"] is not None:
        r["title"] = payload["title"]
    if "source_type" in payload and payload["source_type"] is not None:
        r["source_type"] = payload["source_type"]
    data = r.setdefault("data", {})
    for field in ["full_name", "email", "phone", "location", "headline", "professional_summary", "skills"]:
        if field in payload and payload[field] is not None:
            data[field] = payload[field]
    r["updated_at"] = datetime.now(timezone.utc)

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "RESUME_UPDATED_ADMIN",
        "resource_type": "RESUME",
        "resource_id": resume_id,
        "details": f"Updated resume: {r.get('title')}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    return {"message": "Resume updated", "resume": r}


@router.delete("/resumes/{resume_id}")
async def admin_delete_resume(resume_id: str, admin: dict = Depends(require_admin)):
    r = store.resumes.get(resume_id)
    if not r and resume_id.startswith("app_snap_"):
        app_id = resume_id.replace("app_snap_", "", 1)
        app = store.applications.get(app_id)
        if app and app.get("resume_snapshot") is not None:
            app["resume_snapshot"] = None
            app["updated_at"] = datetime.now(timezone.utc)
            store.save_state()
            return {"message": "Application resume snapshot deleted successfully"}
    if not r:
        raise HTTPException(status_code=404, detail="Resume not found")

    title = r.get("title", resume_id)
    del store.resumes[resume_id]
    for u in store.users.values():
        if u.get("default_resume_id") == resume_id:
            u["default_resume_id"] = None

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "RESUME_DELETED_ADMIN",
        "resource_type": "RESUME",
        "resource_id": resume_id,
        "details": f"Deleted resume: {title}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    return {"message": "Resume deleted successfully"}


@router.post("/test-email")
async def admin_send_test_email(
    payload: Dict[str, Any] = Body(...),
    admin: dict = Depends(require_admin),
):
    to_email = str(payload.get("to") or "").strip()
    if not to_email:
        raise HTTPException(status_code=400, detail="Recipient email 'to' is required")
    subject = str(payload.get("subject") or "Desi Jobs Email Delivery Test")
    html = str(payload.get("html") or "<p>Hello from Desi Jobs (noreply@hireadesi.com) via Resend!</p>")
    result = await send_email(to=to_email, subject=subject, html=html)
    if not result.get("sent"):
        raise HTTPException(status_code=502, detail=result)
    return result


@router.get("/audit-logs")
async def get_audit_logs(
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    now = datetime.now(timezone.utc)
    logs = store.audit_logs.copy()
    logs.sort(key=lambda x: _parse_dt(x.get("timestamp")) or now, reverse=True)
    paged, meta = paginate_items(logs, page, limit)
    return {"logs": paged, **meta}


@router.get("/job-requests")
async def get_admin_job_requests(
    status: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    """List employer update requests, job reports, and contact inquiries (paginated)."""
    now = datetime.now(timezone.utc)
    items = []
    pending_count = 0
    for r in store.job_requests:
        if r.get("status") == "pending":
            pending_count += 1
        if status and status != "all" and r.get("status") != status:
            continue
        r_copy = r.copy()
        job = store.jobs.get(r.get("job_id") or "")
        if job:
            r_copy["job_status"] = job.get("status")
            r_copy["job_title"] = job.get("title") or r_copy.get("job_title")
            r_copy["company"] = job.get("company") or r_copy.get("company")
            r_copy["hiring_manager_name"] = job.get("hiring_manager_name") or job.get("employer_name")
            r_copy["hiring_manager_email"] = job.get("hiring_manager_email") or job.get("contact_email")
            r_copy["hiring_manager_phone"] = job.get("hiring_manager_phone") or job.get("contact_phone")
        items.append(r_copy)
    items.sort(key=lambda x: _parse_dt(x.get("created_at")) or now, reverse=True)
    paged, meta = paginate_items(items, page, limit)
    return {"requests": paged, "pending_count": pending_count, **meta}


@router.patch("/job-requests/{req_id}")
async def update_admin_job_request(
    req_id: str,
    payload: Dict[str, Any] = Body(...),
    admin: dict = Depends(require_admin),
):
    target = next((r for r in store.job_requests if r.get("id") == req_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Request not found")

    new_status = str(payload.get("status") or "resolved").lower()
    if new_status not in ("pending", "resolved"):
        raise HTTPException(status_code=400, detail="Status must be 'pending' or 'resolved'")

    now = datetime.now(timezone.utc)
    target["status"] = new_status
    if "admin_note" in payload:
        target["admin_note"] = str(payload.get("admin_note") or "").strip() or None
    target["updated_at"] = now
    target["handled_by"] = admin.get("email")

    if new_status == "resolved" and target.get("requester_id"):
        notif_id = f"notif_{uuid.uuid4().hex[:10]}"
        store.notifications[notif_id] = {
            "id": notif_id,
            "user_id": target["requester_id"],
            "title": f"Request Updated: {target.get('job_title') or 'Your Inquiry'}",
            "message": target.get("admin_note") or "The Admin team has reviewed and resolved your job update request.",
            "type": "job_update_resolved",
            "is_read": False,
            "created_at": now,
        }

    store.save_state()
    return {"message": f"Request marked as {new_status}", "request": target}


@router.get("/seo-health")
async def get_seo_health(admin: dict = Depends(require_admin)):
    """Compute real indexability, JobPosting structured-data quality, and SEO coverage metrics."""
    from app.routers.locations import resolve_us_state

    all_jobs = list(store.jobs.values())
    active_jobs = [
        j for j in all_jobs
        if j.get("status") == "active" and j.get("moderation_status") == "approved"
    ]
    expired_or_inactive = [j for j in all_jobs if j not in active_jobs]

    active_states: Dict[str, int] = {}
    active_cities: Dict[str, int] = {}
    active_categories: Dict[str, int] = {}
    issues: List[Dict[str, str]] = []

    for j in active_jobs:
        cat = str(j.get("category") or "Uncategorized").strip()
        active_categories[cat] = active_categories.get(cat, 0) + 1

        loc = str(j.get("location") or "").strip()
        city = str(j.get("city") or (loc.split(",")[0].strip() if "," in loc else "")).strip()
        if city:
            active_cities[city] = active_cities.get(city, 0) + 1

        state_hint = str(j.get("state") or (loc.split(",")[1].replace("USA", "").strip() if "," in loc else loc)).strip()
        resolved = resolve_us_state(state_hint) if state_hint else None
        if resolved:
            key = f"{resolved['name']} ({resolved['code']})"
            active_states[key] = active_states.get(key, 0) + 1

        # Structured data / JobPosting audit per active job
        desc = str(j.get("description") or "").strip()
        title = str(j.get("title") or "").strip()
        if not title or len(title) < 4:
            issues.append({"job_id": j.get("id", ""), "title": title or "(empty)", "issue": "Title too short (<4 chars) for Google Jobs"})
        if len(desc) < 40:
            issues.append({"job_id": j.get("id", ""), "title": title or j.get("id", ""), "issue": "Description <40 chars (thin JobPosting)"})
        if not loc:
            issues.append({"job_id": j.get("id", ""), "title": title or j.get("id", ""), "issue": "Missing jobLocation address"})
        if not j.get("min_salary") and not j.get("max_salary"):
            issues.append({"job_id": j.get("id", ""), "title": title or j.get("id", ""), "issue": "No salary range provided (baseSalary omitted)"})

    from app.routers.content import get_cms_section

    seo_cfg = await get_cms_section("seo_config")
    return {
        "site_url": "https://hireadesi.com",
        "sitemap_url": "https://hireadesi.com/sitemap.xml",
        "robots_url": "https://hireadesi.com/robots.txt",
        "llms_txt_url": "https://hireadesi.com/llms.txt",
        "llms_full_url": "https://hireadesi.com/llms-full.txt",
        "aeo_geo_status": {
            "llms_txt_enabled": bool(seo_cfg.get("enable_llms_txt", True)),
            "aeo_faq_blocks_enabled": bool(seo_cfg.get("enable_aeo_faq_blocks", True)),
            "geo_local_schema_enabled": bool(seo_cfg.get("enable_geo_local_schema", True)),
            "trusted_crawlers_count": len(seo_cfg.get("trusted_crawler_agents") or []),
            "priority_keywords_count": len(seo_cfg.get("priority_keywords") or []),
            "indexnow_key": str(seo_cfg.get("indexnow_key") or "hireadesi-indexnow-v1"),
        },
        "counts": {
            "total_jobs_in_db": len(all_jobs),
            "active_indexable_jobs": len(active_jobs),
            "expired_or_inactive_jobs": len(expired_or_inactive),
            "active_categories": len(active_categories),
            "active_states": len(active_states),
            "active_cities": len(active_cities),
            "structured_data_warnings": len(issues),
        },
        "top_states": sorted(
            [{"label": k, "jobs": v} for k, v in active_states.items()],
            key=lambda x: x["jobs"],
            reverse=True,
        )[:15],
        "top_cities": sorted(
            [{"label": k, "jobs": v} for k, v in active_cities.items()],
            key=lambda x: x["jobs"],
            reverse=True,
        )[:15],
        "top_categories": sorted(
            [{"label": k, "jobs": v} for k, v in active_categories.items()],
            key=lambda x: x["jobs"],
            reverse=True,
        ),
        "job_issues": issues[:30],
        "integrations": {
            "google_search_console_connected": False,
            "ga4_connected": False,
            "note": "Organic clicks, impressions, and CTR require connecting Google Search Console / GA4 OAuth credentials; zero simulated metrics are shown.",
        },
    }


@router.post("/seo-ping")
async def ping_search_engines_and_verify_seo(admin: dict = Depends(require_admin)):
    """Verify live SEO/AEO/GEO endpoints and submit priority + active job URLs via IndexNow."""
    import httpx
    from app.routers.content import get_cms_section

    seo_cfg = await get_cms_section("seo_config")
    indexnow_key = str(seo_cfg.get("indexnow_key") or "hireadesi-indexnow-v1").strip()
    active_jobs = [
        j for j in store.jobs.values()
        if j.get("status") == "active" and j.get("moderation_status") == "approved"
    ]
    active_jobs.sort(
        key=lambda j: str(j.get("updated_at") or j.get("created_at") or ""),
        reverse=True,
    )

    priority_urls = [
        "https://hireadesi.com/",
        "https://hireadesi.com/jobs",
        "https://hireadesi.com/cashier-jobs",
        "https://hireadesi.com/cash-jobs",
        "https://hireadesi.com/odd-jobs",
        "https://hireadesi.com/front-desk-jobs",
        "https://hireadesi.com/back-office-jobs",
        "https://hireadesi.com/gas-station-jobs",
        "https://hireadesi.com/hotel-jobs",
        "https://hireadesi.com/restaurant-jobs",
        "https://hireadesi.com/cleaning-jobs",
        "https://hireadesi.com/warehouse-jobs",
        "https://hireadesi.com/locations/allentown-pa",
        "https://hireadesi.com/locations/pennsylvania",
        "https://hireadesi.com/llms.txt",
        "https://hireadesi.com/llms-full.txt",
        "https://hireadesi.com/sitemap.xml",
    ]
    job_urls = [f"https://hireadesi.com/jobs/{j['id']}" for j in active_jobs[:60] if j.get("id")]
    submit_urls = [*priority_urls, *job_urls]

    checks: Dict[str, Any] = {}
    indexnow_result: Dict[str, Any] = {"submitted": False, "status_code": None}
    probe_headers = {"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"}

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        for label, u in [
            ("robots_txt", "https://hireadesi.com/robots.txt"),
            ("sitemap_xml", "https://hireadesi.com/sitemap.xml"),
            ("llms_txt", "https://hireadesi.com/llms.txt"),
            ("cashier_jobs", "https://hireadesi.com/cashier-jobs"),
            ("front_desk_jobs", "https://hireadesi.com/front-desk-jobs"),
            ("allentown_pa", "https://hireadesi.com/locations/allentown-pa"),
        ]:
            try:
                r = await client.get(u, headers=probe_headers)
                checks[label] = {"url": u, "status": r.status_code, "ok": r.status_code == 200}
            except Exception as exc:
                checks[label] = {"url": u, "status": 0, "ok": False, "error": str(exc)}

        if indexnow_key:
            try:
                r_in = await client.post(
                    "https://api.indexnow.org/indexnow",
                    json={
                        "host": "hireadesi.com",
                        "key": indexnow_key,
                        "keyLocation": f"https://hireadesi.com/{indexnow_key}.txt",
                        "urlList": submit_urls[:100],
                    },
                )
                indexnow_result = {
                    "submitted": r_in.status_code in (200, 202),
                    "status_code": r_in.status_code,
                    "urls_count": min(len(submit_urls), 100),
                }
            except Exception as exc:
                indexnow_result = {"submitted": False, "error": str(exc)}

    return {
        "ok": True,
        "urls_prepared": len(submit_urls),
        "indexnow": indexnow_result,
        "endpoint_checks": checks,
    }


class MonetizationConfigUpdateRequest(BaseModel):
    job_contact_free_visible: Optional[bool] = None
    job_view_quota_enabled: Optional[bool] = None
    skill_based_free_jobs_enabled: Optional[bool] = None
    job_free_limit: Optional[int] = None
    category_free_preview_limit: Optional[int] = None
    job_unlock_price_usd: Optional[float] = None
    job_cooldown_hours: Optional[int] = None
    job_cooldown_value: Optional[int] = None
    job_cooldown_unit: Optional[str] = None
    job_free_refill_limit: Optional[int] = None
    job_max_free_lifetime: Optional[int] = None
    candidate_contact_free_visible: Optional[bool] = None
    candidate_free_contact_limit: Optional[int] = None
    candidate_unlock_price_usd: Optional[float] = None
    candidate_cooldown_hours: Optional[int] = None
    candidate_cooldown_value: Optional[int] = None
    candidate_cooldown_unit: Optional[str] = None
    chat_partner_quota_enabled: Optional[bool] = None
    chat_free_partner_limit: Optional[int] = None
    chat_unlock_price_usd: Optional[float] = None
    chat_paid_unlock_enabled: Optional[bool] = None
    chat_cooldown_hours: Optional[int] = None
    chat_cooldown_value: Optional[int] = None
    chat_cooldown_unit: Optional[str] = None
    # Payment Gateway Config
    stripe_enabled: Optional[bool] = None
    stripe_mode: Optional[str] = None
    stripe_publishable_key: Optional[str] = None
    stripe_secret_key: Optional[str] = None
    stripe_webhook_secret: Optional[str] = None
    clear_stripe_secret: Optional[bool] = None
    clear_stripe_webhook_secret: Optional[bool] = None
    # Job Apply, Role Popup & Anti-Spam Policies
    allow_job_apply_enabled: Optional[bool] = None
    allow_employer_apply_jobs: Optional[bool] = None
    allow_job_seeker_post_job: Optional[bool] = None
    allow_dual_role_mode: Optional[bool] = None
    force_role_popup_on_login: Optional[bool] = None
    force_role_popup_on_signup: Optional[bool] = None
    job_post_cooldown_minutes: Optional[int] = None
    job_description_min_words: Optional[int] = None
    job_description_min_chars: Optional[int] = None
    auto_approve_jobs: Optional[bool] = None
    email_notifications_enabled: Optional[bool] = None
    resend_from_email: Optional[str] = None
    resend_api_key: Optional[str] = None
    # Enterprise Command Center Controls
    maintenance_mode_enabled: Optional[bool] = None
    maintenance_message: Optional[str] = None
    announcement_bar_enabled: Optional[bool] = None
    announcement_bar_text: Optional[str] = None
    announcement_bar_cta_label: Optional[str] = None
    announcement_bar_cta_href: Optional[str] = None
    announcement_bar_bg: Optional[str] = None
    ai_resume_ocr_enabled: Optional[bool] = None
    ai_job_match_scoring_enabled: Optional[bool] = None
    ai_duplicate_job_detector_enabled: Optional[bool] = None
    ai_spam_moderation_enabled: Optional[bool] = None
    employer_kyc_verification_required: Optional[bool] = None
    featured_jobs_enabled: Optional[bool] = None
    featured_job_price_usd: Optional[float] = None
    default_job_expiry_days: Optional[int] = None
    max_applications_per_job: Optional[int] = None
    early_applicant_threshold: Optional[int] = None
    portal_timezone: Optional[str] = None
    wallet_enabled: Optional[bool] = None
    wallet_p2p_enabled: Optional[bool] = None
    wallet_topup_enabled: Optional[bool] = None
    wallet_pay_for_unlocks_enabled: Optional[bool] = None
    wallet_min_transfer_usd: Optional[float] = None
    wallet_max_transfer_usd: Optional[float] = None
    wallet_daily_transfer_limit_usd: Optional[float] = None
    wallet_transfer_fee_pct: Optional[float] = None
    wallet_min_topup_usd: Optional[float] = None
    wallet_max_topup_usd: Optional[float] = None
    wallet_preset_amounts_usd: Optional[List[float]] = None
    wallet_welcome_bonus_usd: Optional[float] = None


class DigestConfigUpdateRequest(BaseModel):
    auto_subscribe_new_users: Optional[bool] = None
    auto_subscribe_existing_users: Optional[bool] = None
    digest_enabled: Optional[bool] = None
    digest_days: Optional[List[str]] = None
    digest_send_hour_utc: Optional[int] = None
    digest_max_jobs_per_email: Optional[int] = None
    digest_subject_template: Optional[str] = None
    digest_intro_template: Optional[str] = None


@router.get("/monetization-config")
async def admin_get_monetization_config(admin: dict = Depends(require_admin)):
    return get_monetization_config()


@router.put("/monetization-config")
async def admin_update_monetization_config(
    req: MonetizationConfigUpdateRequest,
    admin: dict = Depends(require_admin),
):
    updated = update_monetization_config(
        req.model_dump(exclude_none=True),
        admin_email=admin.get("email", "admin"),
    )
    return {"ok": True, "monetization_config": updated}


@router.get("/digest-config")
async def admin_get_digest_config(admin: dict = Depends(require_admin)):
    cfg = get_digest_config()
    cfg["subscriber_count"] = count_digest_subscribers()
    return cfg


@router.put("/digest-config")
async def admin_update_digest_config(
    req: DigestConfigUpdateRequest,
    admin: dict = Depends(require_admin),
):
    updated = update_digest_config(
        req.model_dump(exclude_none=True),
        admin_email=admin.get("email", "admin"),
    )
    updated["subscriber_count"] = count_digest_subscribers()
    return {"ok": True, "digest_config": updated}


@router.post("/digest/run-now")
async def admin_run_digest_now(admin: dict = Depends(require_admin)):
    result = await run_weekly_digest_dispatch(
        force=True,
        triggered_by=admin.get("email", "admin"),
    )
    cfg = get_digest_config()
    cfg["subscriber_count"] = count_digest_subscribers()
    return {"ok": True, "result": result, "digest_config": cfg}


class AdminTestEmailRequest(BaseModel):
    to_email: EmailStr


@router.post("/email/test")
async def admin_send_test_email(
    req: AdminTestEmailRequest,
    admin: dict = Depends(require_admin),
):
    """Send a diagnostic test email using the active Resend API & sender settings."""
    res = await send_email(
        to=str(req.to_email),
        subject="Desi Jobs Admin — Live Email Delivery Verification",
        html=(
            "<div style='font-family:sans-serif;padding:20px;'>"
            "<h3 style='color:#17324D;'>Desi Jobs Email Delivery Verified</h3>"
            "<p>Your transactional email &amp; 3x weekly digest pipeline is active and configured correctly.</p>"
            "</div>"
        ),
    )
    if not res.get("sent"):
        raise HTTPException(
            status_code=502,
            detail=f"Email delivery failed: {res.get('reason') or res.get('error') or 'Check Resend API key'}",
        )
    return {"ok": True, "to": str(req.to_email), "id": res.get("id")}


@router.get("/payments")
async def admin_list_payments(
    status: Optional[str] = Query(None, description="Filter by credited or pending"),
    unlock_type: Optional[str] = Query(None, description="Filter by job or candidate"),
    q: Optional[str] = Query(None, description="Search by payer name, email, job title, or Stripe session ID"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    """List all real Stripe unlock payments and revenue metrics for Admin dashboard."""
    items, summary = list_admin_payments(
        status_filter=status,
        unlock_type_filter=unlock_type,
        q=q,
    )
    paged, meta = paginate_items(items, page, limit)
    return {
        "summary": summary,
        "payments": paged,
        **meta,
    }


class AdminWalletAdjustRequest(BaseModel):
    user_id: str
    amount_usd: float
    action_type: str = "credit"  # "credit" or "debit"
    reason: str = "Admin wallet adjustment"


class AdminWalletFreezeRequest(BaseModel):
    frozen: bool


@router.get("/wallets")
async def get_admin_wallets(
    q: str = Query(""),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=50),
    tx_page: int = Query(1, ge=1),
    tx_limit: int = Query(25, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    from app.services.wallet_service import admin_list_wallets

    return admin_list_wallets(q=q, page=page, limit=limit, tx_page=tx_page, tx_limit=tx_limit)


@router.post("/wallets/adjust")
async def admin_adjust_user_wallet(
    req: AdminWalletAdjustRequest,
    admin: dict = Depends(require_admin),
):
    from app.services.wallet_service import admin_adjust_wallet

    return admin_adjust_wallet(
        user_id=req.user_id,
        amount_usd=req.amount_usd,
        action_type=req.action_type,
        reason=req.reason,
        admin_email=admin.get("email", "admin"),
    )


@router.post("/wallets/{user_id}/freeze")
async def admin_freeze_user_wallet(
    user_id: str,
    req: AdminWalletFreezeRequest,
    admin: dict = Depends(require_admin),
):
    from app.services.wallet_service import admin_set_wallet_freeze

    return admin_set_wallet_freeze(
        user_id=user_id,
        frozen=req.frozen,
        admin_email=admin.get("email", "admin"),
    )


class AssignHiringManagerRequest(BaseModel):
    employer_id: Optional[str] = None
    hiring_manager_name: Optional[str] = None
    hiring_manager_email: Optional[EmailStr] = None
    hiring_manager_phone: Optional[str] = None
    external_apply_url: Optional[str] = None


@router.post("/jobs/{job_id}/assign-hiring-manager")
async def admin_assign_hiring_manager(
    job_id: str,
    req: AssignHiringManagerRequest,
    admin: dict = Depends(require_admin),
):
    """Assign a job to an Employer account and/or update its actual Hiring Manager routing details."""
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if req.employer_id:
        emp = store.users.get(req.employer_id)
        if not emp:
            raise HTTPException(status_code=404, detail="Target Employer account not found")
        job["employer_id"] = emp["id"]
        job["employer_name"] = emp.get("name") or job.get("employer_name")
        if not req.hiring_manager_email and emp.get("email"):
            job["hiring_manager_email"] = emp["email"]
        if not req.hiring_manager_name and emp.get("name"):
            job["hiring_manager_name"] = emp["name"]
        if not req.hiring_manager_phone and emp.get("phone"):
            job["hiring_manager_phone"] = emp["phone"]

    if req.hiring_manager_name is not None:
        job["hiring_manager_name"] = req.hiring_manager_name.strip() or None
    if req.hiring_manager_email is not None:
        job["hiring_manager_email"] = str(req.hiring_manager_email).strip().lower()
        if not job.get("contact_email"):
            job["contact_email"] = job["hiring_manager_email"]
    if req.hiring_manager_phone is not None:
        job["hiring_manager_phone"] = req.hiring_manager_phone.strip() or None
        if not job.get("contact_phone") and job["hiring_manager_phone"]:
            job["contact_phone"] = job["hiring_manager_phone"]
    if req.external_apply_url is not None:
        job["external_apply_url"] = req.external_apply_url.strip() or None

    job["updated_at"] = datetime.now(timezone.utc)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "ASSIGN_HIRING_MANAGER",
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": (
            f"Updated hiring manager routing for '{job.get('title')}': "
            f"{job.get('hiring_manager_name') or job.get('employer_name')} "
            f"({job.get('hiring_manager_email') or 'no email'})"
        ),
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state(bump_catalog=True)
    gateway_cache.invalidate_prefixes("/api/v1/jobs")
    j_copy = job.copy()
    j_copy["posted_by"] = _resolve_job_poster(job)
    return {"ok": True, "job": j_copy}


class ForwardJobRequestPayload(BaseModel):
    hiring_manager_email: EmailStr
    hiring_manager_name: str = "Hiring Manager"
    job_id: Optional[str] = None
    note: Optional[str] = None
    mark_resolved: bool = True


@router.post("/job-requests/{req_id}/forward")
async def admin_forward_job_request(
    req_id: str,
    req: ForwardJobRequestPayload,
    admin: dict = Depends(require_admin),
):
    """Forward a Contact Inquiry or Job Request directly to the actual Hiring Manager by email."""
    target = next((r for r in store.job_requests if r.get("id") == req_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Request not found")

    matched_job = store.jobs.get(req.job_id or target.get("job_id") or "")
    subject_title = (
        f"{matched_job.get('title')} ({matched_job.get('location')})"
        if matched_job
        else (target.get("job_title") or target.get("subject") or "Job Inquiry")
    )

    email_res = await send_forward_to_hiring_manager_email(
        to_email=str(req.hiring_manager_email),
        hiring_manager_name=req.hiring_manager_name,
        subject_title=subject_title,
        candidate_name=target.get("requester_name") or "Visitor",
        candidate_email=target.get("requester_email"),
        candidate_phone=target.get("requester_phone"),
        message_body=target.get("message") or "",
        admin_note=req.note,
    )

    now = datetime.now(timezone.utc)
    if req.job_id and matched_job and not target.get("job_id"):
        target["job_id"] = matched_job["id"]
    forwarded = target.setdefault("forwarded_to", [])
    forwarded.append({
        "email": str(req.hiring_manager_email),
        "name": req.hiring_manager_name,
        "by": admin.get("email"),
        "at": now.isoformat(),
    })
    note_prefix = f"Forwarded to {req.hiring_manager_name} ({req.hiring_manager_email})"
    target["admin_note"] = f"{note_prefix} — {req.note.strip()}" if req.note and req.note.strip() else note_prefix
    if req.mark_resolved:
        target["status"] = "resolved"
    target["handled_by"] = admin.get("email")
    target["updated_at"] = now

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "FORWARD_INQUIRY_TO_HM",
        "resource_type": "JOB_REQUEST",
        "resource_id": req_id,
        "details": f"Forwarded request {req_id} from {target.get('requester_email')} to {req.hiring_manager_email}",
        "timestamp": now,
    })
    store.save_state()
    return {
        "ok": True,
        "email_sent": bool(email_res.get("sent")),
        "request": target,
    }


@router.patch("/users/{user_id}/verify")
async def admin_verify_user(user_id: str, is_verified: bool, admin: dict = Depends(require_admin)):
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user["is_verified"] = is_verified
    user["updated_at"] = datetime.now(timezone.utc)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "USER_VERIFICATION_UPDATED",
        "resource_type": "USER",
        "resource_id": user_id,
        "details": f"Set verified={is_verified} for {user.get('email')}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state()
    return {"ok": True, "user_id": user_id, "is_verified": is_verified}


@router.patch("/jobs/{job_id}/feature")
async def admin_feature_job(
    job_id: str,
    is_featured: Optional[bool] = None,
    is_urgent: Optional[bool] = None,
    admin: dict = Depends(require_admin),
):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if is_featured is not None:
        job["is_featured"] = bool(is_featured)
    if is_urgent is not None:
        job["is_urgent"] = bool(is_urgent)
    job["updated_at"] = datetime.now(timezone.utc)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "JOB_BOOST_UPDATED",
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": f"Updated job {job.get('title')}: featured={job.get('is_featured')}, urgent={job.get('is_urgent')}",
        "timestamp": datetime.now(timezone.utc),
    })
    store.save_state(bump_catalog=True)
    gateway_cache.invalidate_prefixes("/api/v1/jobs")
    return {"ok": True, "job_id": job_id, "is_featured": bool(job.get("is_featured")), "is_urgent": bool(job.get("is_urgent"))}


@router.post("/jobs/sweep-expired")
async def admin_sweep_expired_jobs(admin: dict = Depends(require_admin)):
    cfg = get_monetization_config()
    days = max(1, int(cfg.get("default_job_expiry_days") or 30))
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    archived = 0
    for j in store.jobs.values():
        if j.get("status") != "active" or j.get("is_featured"):
            continue
        dt = _parse_dt(j.get("created_at"))
        if dt and dt < cutoff:
            j["status"] = "expired"
            j["updated_at"] = now
            archived += 1
    if archived > 0:
        store.audit_logs.append({
            "id": f"log_{uuid.uuid4().hex[:8]}",
            "admin_email": admin.get("email"),
            "action": "SWEEP_EXPIRED_JOBS",
            "resource_type": "JOB",
            "resource_id": "bulk",
            "details": f"Archived {archived} jobs older than {days} days",
            "timestamp": now,
        })
        store.save_state(bump_catalog=True)
        await sync_store_categories_to_cms()
    return {"ok": True, "archived_count": archived, "expiry_days": days}


class AdminBroadcastRequest(BaseModel):
    audience: str = "all"  # all | job_seekers | employers | subscribed
    state_filter: Optional[str] = None
    title: str
    message: str
    send_email: bool = True


@router.post("/broadcast")
async def admin_send_broadcast(req: AdminBroadcastRequest, admin: dict = Depends(require_admin)):
    title_clean = (req.title or "").strip()
    msg_clean = (req.message or "").strip()
    if len(title_clean) < 3 or len(msg_clean) < 5:
        raise HTTPException(status_code=400, detail="Broadcast title and message are required.")

    aud = (req.audience or "all").lower()
    st_filter = (req.state_filter or "").strip().lower()
    now = datetime.now(timezone.utc)
    targets = []
    for u in store.users.values():
        if not u.get("is_active", True) or u.get("role") in ("admin", "super_admin"):
            continue
        u_role = u.get("role") or "job_seeker"
        if aud == "job_seekers" and u_role != "job_seeker":
            continue
        if aud == "employers" and u_role != "employer":
            continue
        if aud == "subscribed":
            subs = u.get("email_subscriptions") or {}
            if subs.get("unsubscribed_at") or subs.get("marketing_announcements") is False:
                continue
        if st_filter and st_filter not in str(u.get("location") or "").lower() and st_filter not in str(u.get("preferred_location") or "").lower():
            continue
        targets.append(u)

    notif_count = 0
    email_count = 0
    for u in targets:
        nid = f"notif_{uuid.uuid4().hex[:10]}"
        store.notifications[nid] = {
            "id": nid,
            "user_id": u["id"],
            "title": title_clean,
            "message": msg_clean,
            "type": "admin_broadcast",
            "is_read": False,
            "created_at": now,
        }
        notif_count += 1
        if req.send_email and u.get("email"):
            res = await send_email(
                to=str(u["email"]),
                subject=title_clean,
                html=f"<div style='font-family:Arial,sans-serif;padding:20px;'><h2 style='color:#17324D;'>{title_clean}</h2><p style='color:#334155;line-height:1.6;'>{msg_clean}</p><p style='margin-top:16px;font-size:12px;color:#64748b;'>— Desi Jobs Team (hireadesi.com)</p></div>",
            )
            if res.get("sent"):
                email_count += 1

    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email"),
        "action": "ADMIN_BROADCAST_SENT",
        "resource_type": "BROADCAST",
        "resource_id": aud,
        "details": f"Broadcast '{title_clean}' to {notif_count} accounts (emails sent: {email_count})",
        "timestamp": now,
    })
    store.save_state(immediate=True, scope="core")
    return {"ok": True, "notifications_sent": notif_count, "emails_sent": email_count, "audience": aud}


@router.get("/export/{resource}")
async def admin_export_csv(resource: str, admin: dict = Depends(require_admin)):
    res_name = resource.strip().lower()
    buf = io.StringIO()
    writer = csv.writer(buf)

    if res_name == "users":
        writer.writerow(["ID", "Name", "Email", "Phone", "Role", "Location", "Preferred Location", "Verified", "Active", "Created At"])
        for u in store.users.values():
            if u.get("role") in ("admin", "super_admin"):
                continue
            writer.writerow([
                u.get("id"), u.get("name"), u.get("email"), u.get("phone"),
                u.get("role"), u.get("location"), u.get("preferred_location"),
                u.get("is_verified", False), u.get("is_active", True), u.get("created_at"),
            ])
    elif res_name == "jobs":
        writer.writerow(["ID", "Title", "Company", "Category", "Location", "Status", "Featured", "Urgent", "Applications", "Views", "Created At"])
        for j in store.jobs.values():
            writer.writerow([
                j.get("id"), j.get("title"), j.get("company"), j.get("category"),
                j.get("location"), j.get("status"), j.get("is_featured", False),
                j.get("is_urgent", False), j.get("applications_count", 0),
                j.get("views_count", 0), j.get("created_at"),
            ])
    elif res_name == "applications":
        writer.writerow(["ID", "Job ID", "Candidate Name", "Email", "Phone", "Status", "Created At"])
        for a in store.applications.values():
            writer.writerow([
                a.get("id"), a.get("job_id"), a.get("full_name"), a.get("email"),
                a.get("phone"), a.get("status"), a.get("created_at"),
            ])
    elif res_name == "payments":
        items, _ = list_admin_payments()
        writer.writerow(["Session ID", "User Name", "User Email", "Type", "Amount USD", "Batch Added", "Status", "Credited At"])
        for p in items:
            writer.writerow([
                p.get("session_id"), p.get("user_name"), p.get("user_email"),
                p.get("unlock_type"), p.get("amount_usd"), p.get("batch_size"),
                p.get("status"), p.get("credited_at"),
            ])
    else:
        raise HTTPException(status_code=400, detail="Unsupported export resource. Use: users, jobs, applications, or payments.")

    buf.seek(0)
    filename = f"desijobs_{res_name}_{portal_now().strftime('%Y%m%d')}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/system-health")
async def admin_system_health(admin: dict = Depends(require_admin)):
    mon = get_monetization_config()
    sec = get_security_policy()
    dig = get_digest_config()
    active_jobs = sum(1 for j in store.jobs.values() if j.get("status") == "active")
    featured_jobs = sum(1 for j in store.jobs.values() if j.get("is_featured"))
    verified_employers = sum(1 for u in store.users.values() if u.get("role") == "employer" and u.get("is_verified"))
    total_employers = sum(1 for u in store.users.values() if u.get("role") == "employer")
    return {
        "status": "healthy",
        "timestamp": portal_now().isoformat(),
        "timezone_meta": get_portal_time_meta(),
        "counts": {
            "users": sum(1 for u in store.users.values() if u.get("role") not in ("admin", "super_admin")),
            "employers": total_employers,
            "verified_employers": verified_employers,
            "active_jobs": active_jobs,
            "featured_jobs": featured_jobs,
            "applications": len(store.applications),
            "resumes": len(store.resumes),
            "conversations": len(store.conversations),
            "blocked_ips": len(store.blocked_ips),
            "digest_subscribers": count_digest_subscribers(),
        },
        "services": {
            "stripe_configured": bool(mon.get("stripe_configured")),
            "resend_configured": bool(mon.get("resend_configured")),
            "geo_restriction_enabled": bool(sec.get("geo_restriction_enabled", True)),
            "maintenance_mode_enabled": bool(mon.get("maintenance_mode_enabled", False)),
            "digest_enabled": bool(dig.get("digest_enabled", True)),
            "digest_days": dig.get("digest_days", []),
        },
        "gateway": {
            "cache": gateway_cache.stats(),
            "rate_limiter": rate_limiter.stats(),
        },
    }


@router.get("/profile-access-history")
async def admin_profile_access_history(
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    viewer_id: Optional[str] = None,
    target_id: Optional[str] = None,
    source: Optional[str] = None,
    event: Optional[str] = None,
    q: Optional[str] = Query(None, max_length=120),
    admin: dict = Depends(require_admin),
):
    import re
    from app.core.database import db_manager

    filters = {}
    for key, value in (("viewer_id", viewer_id), ("target_id", target_id), ("source", source), ("event", event)):
        if value:
            filters[key] = value
    if q and q.strip():
        pattern = re.escape(q.strip())
        filters["$or"] = [{key: {"$regex": pattern, "$options": "i"}}
                          for key in ("viewer_name", "target_name", "viewer_id", "target_id")]

    # Older unlocks have IDs but no reliable timestamp or payment attribution.
    legacy = []
    for uid, user in store.users.items():
        quota = user.get("candidate_quota") or {}
        grants = quota.get("access_grants") or {}
        for tid in quota.get("unlocked_candidate_ids") or []:
            if tid in grants:
                continue
            target = store.users.get(tid) or {}
            row = {"_id": f"legacy:{uid}:{tid}", "timestamp": None, "viewer_id": uid,
                   "target_id": tid, "viewer_name": user.get("name") or "Member",
                   "viewer_role": user.get("role") or "", "target_name": target.get("name") or "Member",
                   "target_role": target.get("role") or "", "source": "legacy",
                   "event": "contact_unlock", "payment_id": None}
            if any(row.get(k) != v for k, v in filters.items() if k != "$or"):
                continue
            if q and q.strip() and not any(q.strip().casefold() in str(row[k]).casefold()
                                          for k in ("viewer_name", "target_name", "viewer_id", "target_id")):
                continue
            legacy.append(row)

    if db_manager.is_connected and db_manager.db is not None:
        for row in store.profile_access_events:
            if any(row.get(k) != v for k, v in filters.items() if k != "$or"):
                continue
            if q and q.strip() and not any(q.strip().casefold() in str(row.get(k, "")).casefold()
                                          for k in ("viewer_name", "target_name", "viewer_id", "target_id")):
                continue
            legacy.append(dict(row))

    offset = (page - 1) * limit
    if db_manager.is_connected and db_manager.db is not None:
        collection = db_manager.db.profile_access_events
        try:
            count = await collection.count_documents(filters)
            rows = await collection.find(filters).sort([("timestamp", -1), ("_id", -1)]).skip(offset).limit(limit).to_list(length=limit)
        except Exception as exc:
            raise HTTPException(503, "Profile history is temporarily unavailable.") from exc
    else:
        rows = [r for r in store.profile_access_events
                if all(r.get(k) == v for k, v in filters.items() if k != "$or")
                and (not q or not q.strip() or any(q.strip().casefold() in str(r.get(k, "")).casefold()
                     for k in ("viewer_name", "target_name", "viewer_id", "target_id")))]
        rows.sort(key=lambda r: (r.get("timestamp") or "", r["_id"]), reverse=True)
        count = len(rows)
        rows = rows[offset:offset + limit]
    legacy.sort(key=lambda r: (r.get("timestamp") or "", r["_id"]), reverse=True)
    if len(rows) < limit:
        start = max(0, offset - count)
        rows.extend(legacy[start:start + limit - len(rows)])
    rows = [{**row, "id": str(row["_id"])} for row in rows]
    for row in rows:
        row.pop("_id", None)
    return {"items": rows, "sources": ["free", "paid", "profile", "admin", "legacy"],
            "events": ["profile_view", "contact_unlock"], "total": count + len(legacy), "page": page,
            "total_pages": max(1, (count + len(legacy) + limit - 1) // limit)}
