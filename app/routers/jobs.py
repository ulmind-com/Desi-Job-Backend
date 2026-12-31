import hashlib
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from fastapi import APIRouter, HTTPException, Query, Depends, Request, Response
from pydantic import BaseModel
from app.core.media import slim_media_ref
from app.core.pagination import paginate_items
from app.schemas.job import (
    JobCreate,
    JobUpdate,
    JobOut,
    JobListResponse,
    JobExpireRequest,
    JobUpdateRequestPayload,
)
from app.core.security import get_current_user_payload, get_optional_user_payload, require_auth
from app.core.validators import validate_job_submission
from app.services.seed_service import store
from app.services.grok_service import analyze_duplicate_job
from app.services.semantic_search import (
    expand_query,
    get_user_effective_skills,
    score_job_for_user_skills,
    score_job_semantic,
)
from app.services.quota_service import access_job_for_user, get_monetization_config, mask_email, mask_phone
from app.services.email_service import trigger_email_background, _simple_html
from app.routers.locations import resolve_us_state
from app.routers.content import get_cms_section
from app.core.timezone_utils import format_portal_datetime

router = APIRouter(prefix="/jobs", tags=["Jobs"])


class JobDuplicateCheckRequest(BaseModel):
    title: str = ""
    company: str = ""
    category: Optional[str] = None
    location: Optional[str] = None
    city: Optional[str] = None
    employment_type: Optional[str] = None
    description: Optional[str] = None


_PHONE_PREVIEW_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]*)?\(?\d{3}\)?[-.\s]*\d{3}[-.\s]*\d{4}(?!\d)")
_EMAIL_PREVIEW_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)


def _mask_preview_text(text: Optional[str], limit: int = 300) -> str:
    clean = (text or "")[:limit]
    clean = _PHONE_PREVIEW_RE.sub("[Unlock details to view phone]", clean)
    clean = _EMAIL_PREVIEW_RE.sub("[Unlock details to view email]", clean)
    return clean


def _sanitize_job_preview_fields(j: dict, desc_limit: int = 300) -> dict:
    return {
        "description": _mask_preview_text(j.get("description"), desc_limit),
        "contact_phone": mask_phone(j.get("contact_phone")) if j.get("contact_phone") else None,
        "hiring_manager_phone": mask_phone(j.get("hiring_manager_phone")) if j.get("hiring_manager_phone") else None,
        "contact_email": mask_email(j.get("contact_email")) if j.get("contact_email") else None,
        "hiring_manager_email": mask_email(j.get("hiring_manager_email")) if j.get("hiring_manager_email") else None,
    }


@router.post("/check-duplicate")
async def check_duplicate_job(req: JobDuplicateCheckRequest, user: dict = Depends(require_auth)):
    """AI-powered check to warn before a duplicate job is submitted."""
    return await analyze_duplicate_job(req.model_dump(), list(store.jobs.values()))

@router.get("", response_model=JobListResponse)
async def list_jobs(
    request: Request,
    response: Response,
    q: Optional[str] = None,
    category: Optional[str] = None,
    country: Optional[str] = None,
    state: Optional[str] = None,
    city: Optional[str] = None,
    work_mode: Optional[str] = None,
    employment_type: Optional[str] = None,
    salary_period: Optional[str] = None,
    min_salary: Optional[float] = None,
    experience_level: Optional[str] = None,
    posted_within: Optional[str] = Query(None, description="Filter by recency: 24h | week | month"),
    early_applicant: Optional[bool] = Query(None, description="Only jobs with under 10 applicants"),
    personalized: bool = Query(True, description="Prioritize free jobs matching logged-in job seeker skills"),
    skill_only: bool = Query(False, description="When true, return only jobs matching the user's profile skills"),
    page: int = Query(1, ge=1),
    limit: int = Query(9, ge=1, le=50),
    user_payload: Optional[dict] = Depends(get_optional_user_payload),
):
    mon_cfg = get_monetization_config()
    skill_feature_enabled = bool(mon_cfg.get("skill_based_free_jobs_enabled", True))
    user_id = str(user_payload.get("sub") or "") if user_payload else ""
    effective_skills = get_user_effective_skills(user_id) if (personalized and skill_feature_enabled and user_id) else []
    skill_personalization_active = bool(effective_skills)

    etag_seed = (
        f"jobs:{store.catalog_version}:{len(store.jobs)}:{q or ''}:{category or ''}:"
        f"{country or ''}:{state or ''}:{city or ''}:{work_mode or ''}:{employment_type or ''}:"
        f"{salary_period or ''}:{min_salary or ''}:{experience_level or ''}:"
        f"{posted_within or ''}:{early_applicant}:{page}:{limit}:"
        f"{user_id if skill_personalization_active else 'anon'}:{','.join(effective_skills)}:{skill_only}"
    )
    etag = f'W/"{hashlib.sha1(etag_seed.encode("utf-8")).hexdigest()[:16]}"'
    if user_id:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Authorization"
    if request.headers.get("if-none-match") == etag:
        hdrs = {"ETag": etag}
        if user_id:
            hdrs["Cache-Control"] = "private, no-store"
            hdrs["Vary"] = "Authorization"
        return Response(status_code=304, headers=hdrs)
    response.headers["ETag"] = etag

    resolved_state = resolve_us_state(state) if (state and state.lower() != "all") else None
    expanded_query = await expand_query(q) if (q and q.strip()) else None
    early_threshold = max(1, int(mon_cfg.get("early_applicant_threshold") or 10))
    expiry_days = max(0, int(mon_cfg.get("default_job_expiry_days") or 0))
    featured_enabled = bool(mon_cfg.get("featured_jobs_enabled", True))
    now_utc = datetime.now(timezone.utc)

    cutoff_dt: Optional[datetime] = None
    if posted_within and posted_within.lower() not in ("all", "any", ""):
        pw = posted_within.lower().strip()
        if pw == "24h":
            cutoff_dt = now_utc - timedelta(hours=24)
        elif pw == "week":
            cutoff_dt = now_utc - timedelta(days=7)
        elif pw == "month":
            cutoff_dt = now_utc - timedelta(days=30)

    skill_matched_count = 0
    scored_results = []
    has_text_query = bool(q and q.strip())

    # Pre-resolve requested category by exact name, category_id, slug, or normalized slug
    cat_match_names: set[str] = set()
    cat_match_ids: set[str] = set()
    cat_match_slugs: set[str] = set()
    if category and category.strip() and category.strip().lower() != "all":
        cq = category.strip().lower()
        cq_norm = re.sub(r"[^a-z0-9]+", "-", cq).strip("-")
        cat_match_names.add(cq)
        cat_match_ids.add(cq)
        if cq_norm:
            cat_match_slugs.add(cq_norm)
        for cid, cobj in store.categories.items():
            cname_l = str(cobj.get("name") or "").strip().lower()
            cslug_l = str(cobj.get("slug") or "").strip().lower()
            cid_l = str(cid).strip().lower()
            cslug_norm = re.sub(r"[^a-z0-9]+", "-", cslug_l or cname_l).strip("-")
            cname_norm = re.sub(r"[^a-z0-9]+", "-", cname_l).strip("-")
            if cq in (cid_l, cname_l, cslug_l) or (cq_norm and cq_norm in (cslug_norm, cname_norm)):
                if cname_l:
                    cat_match_names.add(cname_l)
                if cid_l:
                    cat_match_ids.add(cid_l)
                if cslug_norm:
                    cat_match_slugs.add(cslug_norm)
                if cname_norm:
                    cat_match_slugs.add(cname_norm)
    for job in store.jobs.values():
        # Only show active and approved jobs to public
        if job.get("status") != "active" or job.get("moderation_status") != "approved":
            continue

        created_dt = None
        created_raw = job.get("created_at")
        if isinstance(created_raw, datetime):
            created_dt = created_raw if created_raw.tzinfo else created_raw.replace(tzinfo=timezone.utc)
        elif isinstance(created_raw, str) and created_raw:
            try:
                parsed_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                created_dt = parsed_dt if parsed_dt.tzinfo else parsed_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                created_dt = None

        if expiry_days > 0 and not job.get("is_featured") and created_dt is not None:
            if (now_utc - created_dt) > timedelta(days=expiry_days):
                continue

        if cutoff_dt is not None:
            if created_dt is None or created_dt < cutoff_dt:
                continue

        if early_applicant:
            if int(job.get("applications_count") or 0) >= early_threshold:
                continue

        rel_score = 0.0
        if expanded_query is not None:
            rel_score = score_job_semantic(job, expanded_query)
            if rel_score <= 0:
                continue

        if cat_match_names or cat_match_ids or cat_match_slugs:
            job_cat = str(job.get("category") or "").strip().lower()
            job_cat_id = str(job.get("category_id") or "").strip().lower()
            job_cat_norm = re.sub(r"[^a-z0-9]+", "-", job_cat).strip("-")
            if (
                job_cat not in cat_match_names
                and job_cat_id not in cat_match_ids
                and (not job_cat_norm or job_cat_norm not in cat_match_slugs)
            ):
                continue

        if country and country.lower() != "all":
            job_country = str(job.get("country") or "").lower()
            job_loc = str(job.get("location") or "").lower()
            if country.lower() not in job_country and country.lower() not in job_loc:
                continue

        if state and state.lower() != "all":
            loc_str = str(job.get("location") or "")
            job_state = str(job.get("state") or "")
            if resolved_state:
                code_pat = rf"\b{re.escape(resolved_state['code'])}\b"
                name_lower = resolved_state["name"].lower()
                matched = (
                    re.search(code_pat, loc_str, re.IGNORECASE) is not None
                    or name_lower in loc_str.lower()
                    or job_state.lower() in (resolved_state["code"].lower(), name_lower)
                )
            else:
                matched = state.lower() in loc_str.lower() or state.lower() == job_state.lower()
            if not matched:
                continue

        if city and city.lower() != "all":
            job_city = str(job.get("city") or "").lower()
            job_loc = str(job.get("location") or "").lower()
            if city.lower() not in job_city and city.lower() not in job_loc:
                continue

        if work_mode and work_mode.lower() != "all":
            if str(job.get("work_mode") or "").lower() != work_mode.lower():
                continue

        if employment_type and employment_type.lower() != "all":
            if str(job.get("employment_type") or "").lower() != employment_type.lower():
                continue

        if salary_period and salary_period.lower() != "all":
            if str(job.get("salary_period") or "").lower() != salary_period.lower():
                continue

        if min_salary:
            if float(job.get("max_salary") or 0) < float(min_salary):
                continue

        if experience_level and experience_level.lower() != "all":
            if str(job.get("experience_level") or "").lower() != experience_level.lower():
                continue

        skill_score = 0.0
        matched_skills: list[str] = []
        if skill_personalization_active:
            skill_score, matched_skills = score_job_for_user_skills(job, effective_skills)
            if skill_score > 0:
                skill_matched_count += 1
            elif skill_only:
                continue

        scored_results.append((skill_score, rel_score, job, matched_skills))

    # Sort: when skill personalization is active (without explicit keyword override),
    # surface the user's skill-matched jobs first into their Free quota batch; otherwise sort by Featured + search score + newest.
    scored_results.sort(
        key=lambda item: (
            (
                1 if (skill_personalization_active and not has_text_query and item[0] > 0) else 0,
                item[0] if (skill_personalization_active and not has_text_query) else 0.0,
                1 if (featured_enabled and item[2].get("is_featured")) else 0,
                item[1],
                item[0],
                item[2].get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
            )
        ),
        reverse=True,
    )

    total = len(scored_results)
    total_pages = max(1, (total + limit - 1) // limit)
    start_idx = (page - 1) * limit
    paged_items = [
        {
            **j,
            **_sanitize_job_preview_fields(j, 220),
            "company_logo": slim_media_ref(j.get("company_logo")),
            "responsibilities": [],
            "requirements": [],
            "benefits": [],
            "skills": list(j.get("skills") or [])[:6],
            "skill_match_score": s_score if s_score > 0 else None,
            "matched_user_skills": m_skills,
        }
        for (s_score, _rel, j, m_skills) in scored_results[start_idx:start_idx + limit]
    ]

    return {
        "items": paged_items,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages,
        "semantic_terms": expanded_query["synonyms"] if expanded_query else [],
        "personalized_by_skills": skill_personalization_active,
        "user_skills": effective_skills,
        "skill_matched_count": skill_matched_count,
    }


@router.get("/filters")
async def get_jobs_filter_options(request: Request, response: Response):
    """Return live dynamic filter facets derived from active approved jobs in the store."""
    etag_seed = f"filters:{store.catalog_version}:{len(store.jobs)}"
    etag = f'W/"{hashlib.sha1(etag_seed.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag

    work_modes: set[str] = set()
    employment_types: set[str] = set()
    experience_levels: set[str] = set()
    salary_periods: set[str] = set()
    categories: dict[str, int] = {}
    skill_counts: dict[str, int] = {}
    skill_labels: dict[str, str] = {}

    for job in store.jobs.values():
        if job.get("status") != "active" or job.get("moderation_status") != "approved":
            continue
        if job.get("work_mode"):
            work_modes.add(str(job["work_mode"]))
        if job.get("employment_type"):
            employment_types.add(str(job["employment_type"]))
        if job.get("experience_level"):
            experience_levels.add(str(job["experience_level"]))
        if job.get("salary_period"):
            salary_periods.add(str(job["salary_period"]))
        cat = str(job.get("category") or "").strip()
        if cat:
            categories[cat] = categories.get(cat, 0) + 1
        for raw_sk in job.get("skills") or []:
            sk_clean = str(raw_sk or "").strip()
            if len(sk_clean) < 2 or len(sk_clean) > 45:
                continue
            sk_key = sk_clean.lower()
            skill_counts[sk_key] = skill_counts.get(sk_key, 0) + 1
            skill_labels.setdefault(sk_key, sk_clean)

    # Also include active category names as fallback skill tags if few explicit job skills exist
    for cat_name in categories:
        c_key = cat_name.lower()
        if c_key not in skill_counts:
            skill_counts[c_key] = categories[cat_name]
            skill_labels[c_key] = cat_name

    popular_skills = [
        skill_labels[k]
        for k, _cnt in sorted(skill_counts.items(), key=lambda x: (-x[1], skill_labels[x[0]]))[:30]
    ]

    return {
        "work_modes": sorted(work_modes),
        "employment_types": sorted(employment_types),
        "experience_levels": sorted(experience_levels),
        "salary_periods": sorted(salary_periods),
        "categories": [
            {"name": name, "count": count}
            for name, count in sorted(categories.items(), key=lambda x: (-x[1], x[0]))
        ],
        "popular_skills": popular_skills,
        "posted_within_options": [
            {"label": "Past 24 hours", "value": "24h"},
            {"label": "Past week", "value": "week"},
            {"label": "Past month", "value": "month"},
        ],
    }


@router.get("/seo-index")
async def list_jobs_seo_index(
    request: Request,
    response: Response,
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=500),
):
    """Lightweight paginated index of active approved jobs + active city hubs for sitemaps, llms.txt & SEO pages."""
    etag_seed = f"seo:v2:{store.catalog_version}:{page}:{limit}:{len(store.jobs)}"
    etag = f'W/"{hashlib.sha1(etag_seed.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag

    active = [
        j for j in store.jobs.values()
        if j.get("status") == "active" and j.get("moderation_status") == "approved"
    ]
    active.sort(
        key=lambda j: j.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    city_counts: Dict[str, Dict[str, Any]] = {}
    for j in active:
        loc_raw = str(j.get("location") or "").strip()
        c_raw = str(j.get("city") or (loc_raw.split(",")[0].strip() if "," in loc_raw else "")).strip()
        s_raw = str(j.get("state") or (loc_raw.split(",")[1].replace("USA", "").strip() if "," in loc_raw else "")).strip()
        if c_raw and len(s_raw) == 2:
            c_slug = re.sub(r"[^a-z0-9]+", "-", f"{c_raw}-{s_raw}".lower()).strip("-")
            if c_slug not in city_counts:
                city_counts[c_slug] = {
                    "slug": c_slug,
                    "city": c_raw,
                    "state_code": s_raw.upper(),
                    "jobs_count": 0,
                }
            city_counts[c_slug]["jobs_count"] += 1

    paged, meta = paginate_items(active, page, limit)
    slim_items = [
        {
            "id": j.get("id"),
            "title": j.get("title"),
            "company": j.get("company"),
            "company_logo": slim_media_ref(j.get("company_logo")),
            "category": j.get("category"),
            "category_id": j.get("category_id"),
            **_sanitize_job_preview_fields(j, 110),
            "skills": list(j.get("skills") or [])[:4],
            "location": j.get("location"),
            "country": j.get("country", "USA"),
            "city": j.get("city"),
            "state": j.get("state"),
            "work_mode": j.get("work_mode", "On-site"),
            "employment_type": j.get("employment_type", "Full-time"),
            "min_salary": j.get("min_salary"),
            "max_salary": j.get("max_salary"),
            "currency": j.get("currency", "$"),
            "salary_period": j.get("salary_period", "Month"),
            "openings": j.get("openings", 1),
            "status": j.get("status"),
            "moderation_status": j.get("moderation_status"),
            "created_at": j.get("created_at"),
            "updated_at": j.get("updated_at"),
        }
        for j in paged
    ]
    active_cities = sorted(city_counts.values(), key=lambda x: x["jobs_count"], reverse=True)
    return {"items": slim_items, "active_cities": active_cities[:120], **meta}


def _format_posted_at_display(raw_dt: Any) -> Optional[str]:
    return format_portal_datetime(raw_dt)


@router.get("/my/jobs")
async def get_my_posted_jobs(
    page: int = Query(1, ge=1),
    limit: int = Query(15, ge=1, le=50),
    only_with_applicants: bool = Query(False),
    sort_by: str = Query("newest"),
    user: dict = Depends(require_auth),
):
    user_id = user.get("sub")
    app_counts: dict[str, int] = {}
    for a in store.applications.values():
        if a.get("status") == "Withdrawn":
            continue
        jid = a.get("job_id")
        if jid:
            app_counts[jid] = app_counts.get(jid, 0) + 1

    my_jobs = []
    total_applicants = 0
    jobs_with_applicants = 0
    for j in store.jobs.values():
        if j.get("employer_id") != user_id:
            continue
        live_count = app_counts.get(j.get("id") or "", 0)
        if j.get("applications_count") != live_count:
            j["applications_count"] = live_count
        total_applicants += live_count
        if live_count > 0:
            jobs_with_applicants += 1
        if only_with_applicants and live_count <= 0:
            continue
        j_copy = j.copy()
        j_copy["company_logo"] = slim_media_ref(j_copy.get("company_logo"))
        j_copy["applications_count"] = live_count
        j_copy["posted_at_display"] = _format_posted_at_display(j.get("created_at"))
        my_jobs.append(j_copy)

    if sort_by == "most_applicants":
        my_jobs.sort(
            key=lambda x: (
                int(x.get("applications_count") or 0),
                x.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
            ),
            reverse=True,
        )
    else:
        my_jobs.sort(key=lambda x: x.get("created_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

    paged, meta = paginate_items(my_jobs, page, limit)
    return {
        "items": paged,
        **meta,
        "total_applicants": total_applicants,
        "jobs_with_applicants": jobs_with_applicants,
    }


@router.get("/my/requests")
async def get_my_job_update_requests(
    page: int = Query(1, ge=1),
    limit: int = Query(15, ge=1, le=50),
    user: dict = Depends(require_auth),
):
    """Return paginated update requests submitted by the logged-in employer/user."""
    user_id = user.get("sub")
    user_email = str(user.get("email") or "").lower()
    reqs = [
        r for r in store.job_requests
        if r.get("requester_id") == user_id
        or (user_email and str(r.get("requester_email") or "").lower() == user_email)
        or (r.get("job_id") and store.jobs.get(r["job_id"], {}).get("employer_id") == user_id)
    ]
    reqs.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    paged, meta = paginate_items(reqs, page, limit)
    return {"requests": paged, **meta}


def _resolve_effective_post_job_policy(cms_policy: dict, mon_cfg: dict) -> dict:
    """Merge Admin Settings monetization overrides on top of CMS post_job rules (single backend truth)."""
    merged = dict(cms_policy or {})
    if mon_cfg.get("job_post_cooldown_minutes") is not None:
        try:
            mins = max(0, int(mon_cfg["job_post_cooldown_minutes"]))
            merged["post_cooldown_seconds"] = mins * 60
            merged["job_post_cooldown_minutes"] = mins
        except (TypeError, ValueError):
            pass
    if mon_cfg.get("job_description_min_words") is not None:
        try:
            w = max(1, int(mon_cfg["job_description_min_words"]))
            merged["min_description_words"] = w
            merged["job_description_min_words"] = w
        except (TypeError, ValueError):
            pass
    if mon_cfg.get("job_description_min_chars") is not None:
        try:
            c = max(1, int(mon_cfg["job_description_min_chars"]))
            merged["min_description_length"] = c
            merged["job_description_min_chars"] = c
        except (TypeError, ValueError):
            pass
    return merged


def _compute_post_cooldown_status(
    user_id: str,
    user_role: str,
    policy: dict,
    now: Optional[datetime] = None,
) -> dict:
    """Calculate remaining anti-spam cooldown seconds before a user can publish their next job."""
    now = now or datetime.now(timezone.utc)
    cooldown_sec = max(0, int(policy.get("post_cooldown_seconds", 180) or 0))
    exempt_admins = bool(policy.get("exempt_admins_from_cooldown", True))
    if cooldown_sec <= 0 or (exempt_admins and user_role in ("admin", "super_admin")):
        return {"blocked": False, "retry_after_seconds": 0, "cooldown_seconds": cooldown_sec, "last_posted_at": None}

    latest_dt: Optional[datetime] = None
    for j in store.jobs.values():
        if j.get("employer_id") != user_id:
            continue
        raw_dt = j.get("created_at")
        parsed_dt: Optional[datetime] = None
        if isinstance(raw_dt, datetime):
            parsed_dt = raw_dt if raw_dt.tzinfo else raw_dt.replace(tzinfo=timezone.utc)
        elif isinstance(raw_dt, str) and raw_dt.strip():
            try:
                tmp = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
                parsed_dt = tmp if tmp.tzinfo else tmp.replace(tzinfo=timezone.utc)
            except ValueError:
                parsed_dt = None
        if parsed_dt is not None and (latest_dt is None or parsed_dt > latest_dt):
            latest_dt = parsed_dt

    if latest_dt is None:
        return {"blocked": False, "retry_after_seconds": 0, "cooldown_seconds": cooldown_sec, "last_posted_at": None}

    elapsed = (now - latest_dt).total_seconds()
    remaining = int(max(0, round(cooldown_sec - elapsed)))
    if elapsed >= cooldown_sec or remaining <= 0:
        return {
            "blocked": False,
            "retry_after_seconds": 0,
            "cooldown_seconds": cooldown_sec,
            "last_posted_at": latest_dt.isoformat(),
        }
    return {
        "blocked": True,
        "retry_after_seconds": remaining,
        "cooldown_seconds": cooldown_sec,
        "last_posted_at": latest_dt.isoformat(),
    }


def _format_cooldown_wait(seconds: int) -> str:
    mins, secs = divmod(max(0, int(seconds)), 60)
    if mins > 0 and secs > 0:
        return f"{mins}m {secs}s"
    if mins > 0:
        return f"{mins} min"
    return f"{secs}s"


@router.get("/post-status")
async def get_post_job_status(user: dict = Depends(require_auth)):
    """Return CMS + Admin Settings merged job posting rules and active cooldown timer."""
    user_id = user.get("sub") or ""
    user_data = store.users.get(user_id) or {}
    user_role = (user_data.get("role") or user.get("role") or "").strip()
    cms_policy = await get_cms_section("post_job")
    policy = _resolve_effective_post_job_policy(cms_policy, get_monetization_config())
    cd = _compute_post_cooldown_status(user_id, user_role, policy)
    return {**cd, "policy": policy}


@router.get("/{job_id}", response_model=JobOut)
async def get_job_details(job_id: str, request: Request, response: Response):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job position not found")
    etag_seed = f"job:{job_id}:{store.catalog_version}:{job.get('updated_at')}"
    etag = f'W/"{hashlib.sha1(etag_seed.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return {
        **job,
        **_sanitize_job_preview_fields(job, 1500),
        "responsibilities": list(job.get("responsibilities") or []),
        "requirements": list(job.get("requirements") or []),
        "benefits": list(job.get("benefits") or []),
        "skills": list(job.get("skills") or []),
    }


@router.post("/{job_id}/access")
async def access_job_details(job_id: str, user: dict = Depends(require_auth)):
    """
    Verify / unlock full job details for an authenticated user under the configured batch + 24h/$10 quota model.
    Previously unlocked jobs always stay unlocked without deducting credits.
    """
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job position not found")

    user_id = user.get("sub") or ""
    user_role = user.get("role") or "job_seeker"
    allowed, already_unlocked, quota = access_job_for_user(
        user_id=user_id,
        job_id=job_id,
        user_role=user_role,
        job=job,
    )
    if not allowed:
        return {
            "allowed": False,
            "already_unlocked": False,
            "reason": "quota_exceeded",
            "quota": quota,
        }

    enriched_job = job.copy()
    employer = store.users.get(job.get("employer_id") or "", {})
    raw_phone = (
        enriched_job.get("hiring_manager_phone")
        or enriched_job.get("contact_phone")
        or employer.get("phone")
        or ""
    )
    raw_email = (
        enriched_job.get("hiring_manager_email")
        or enriched_job.get("contact_email")
        or employer.get("email")
        or ""
    )
    mon_cfg = get_monetization_config()
    has_applied = any(
        a.get("job_id") == job_id and a.get("user_id") == user_id
        for a in store.applications.values()
    )
    contact_visible = (
        bool(mon_cfg.get("job_contact_free_visible", True))
        or user_role in ("admin", "super_admin")
        or job.get("employer_id") == user_id
        or has_applied
    )
    enriched_job["contact_visible"] = contact_visible
    if contact_visible:
        enriched_job["contact_phone"] = raw_phone or None
        enriched_job["contact_email"] = raw_email or None
    else:
        enriched_job["contact_phone"] = mask_phone(raw_phone) if raw_phone else None
        enriched_job["contact_email"] = mask_email(raw_email) if raw_email else None
        enriched_job["hiring_manager_phone"] = None
        enriched_job["hiring_manager_email"] = None

    return {
        "allowed": True,
        "already_unlocked": already_unlocked,
        "job": enriched_job,
        "quota": quota,
    }

@router.post("", response_model=JobOut)
async def create_job(req: JobCreate, user: dict = Depends(require_auth)):
    user_id = user.get("sub")
    user_data = store.users.get(user_id)
    if not user_data:
        raise HTTPException(
            status_code=401,
            detail="Please sign up and log in with a valid account to post a job.",
        )

    mon_cfg = get_monetization_config()
    if mon_cfg.get("maintenance_mode_enabled") and user.get("role") not in ("admin", "super_admin"):
        raise HTTPException(
            status_code=503,
            detail=mon_cfg.get("maintenance_message") or "Platform is currently in maintenance mode.",
        )
    if mon_cfg.get("employer_kyc_verification_required") and user.get("role") == "employer" and not user_data.get("is_verified"):
        raise HTTPException(
            status_code=403,
            detail="Employer verification is required before publishing jobs. Ask an administrator to verify your account.",
        )
    auth_cfg = await get_cms_section("auth_signup")
    allow_job_seeker = bool(auth_cfg.get("allow_job_seeker_post_job", True))
    user_role = (user_data.get("role") or user.get("role") or "").strip()
    if user_role not in ("employer", "admin", "super_admin") and not allow_job_seeker:
        raise HTTPException(
            status_code=403,
            detail=auth_cfg.get("post_job_requires_employer_subtitle")
            or "Only Employer / Hiring accounts can publish job openings. Please register or switch to an Employer account.",
        )

    # Record dual-role capability cleanly when a job seeker publishes an opening
    if user_role == "job_seeker":
        roles_list = list(user_data.get("roles") or ["job_seeker"])
        if "employer" not in roles_list:
            roles_list.append("employer")
        user_data["roles"] = roles_list

    cms_post_policy = await get_cms_section("post_job")
    post_job_policy = _resolve_effective_post_job_policy(cms_post_policy, mon_cfg)
    cooldown = _compute_post_cooldown_status(user_id, user_role, post_job_policy)
    if cooldown["blocked"]:
        rem = cooldown["retry_after_seconds"]
        mins_cfg = max(1, round(cooldown["cooldown_seconds"] / 60))
        tpl = str(
            post_job_policy.get("cooldown_error_template")
            or "Anti-spam cooldown: Please wait {wait} before posting another job opening (1 post per {minutes} minutes)."
        )
        msg = tpl.replace("{wait}", _format_cooldown_wait(rem)).replace("{minutes}", str(mins_cfg))
        raise HTTPException(
            status_code=429,
            detail={
                "code": "POST_COOLDOWN",
                "message": msg,
                "retry_after_seconds": rem,
                "cooldown_seconds": cooldown["cooldown_seconds"],
            },
            headers={"Retry-After": str(rem)},
        )

    try:
        clean_title, clean_company, clean_description = validate_job_submission(
            title=req.title,
            company=req.company,
            description=req.description,
            min_salary=req.min_salary,
            max_salary=req.max_salary,
            policy=post_job_policy,
            contact_phone=req.contact_phone,
            hiring_manager_phone=req.hiring_manager_phone,
            contact_email=req.contact_email,
            hiring_manager_email=req.hiring_manager_email,
            external_apply_url=req.external_apply_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    dup = (
        await analyze_duplicate_job(req.model_dump(), list(store.jobs.values()))
        if mon_cfg.get("ai_duplicate_job_detector_enabled", True)
        else {"is_duplicate": False, "hard_block": False}
    )
    should_block_dup = bool(
        dup.get("hard_block")
        and not (dup.get("allow_override") and req.confirm_unique)
    )
    if should_block_dup:
        raise HTTPException(
            status_code=409,
            detail={
                "message": dup.get("message") or "This job has already been posted.",
                "reason": dup.get("reason"),
                "confidence": dup.get("confidence"),
                "allow_override": bool(dup.get("allow_override", True)),
                "matched_job": dup.get("matched_job"),
            },
        )
    
    job_id = f"job_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    auto_approve = bool(mon_cfg.get("auto_approve_jobs", True))
    
    new_job = req.model_dump(exclude={"confirm_unique"})
    if not new_job.get("category_id") and new_job.get("category"):
        cat_needle = str(new_job["category"]).strip().lower()
        for cid, cobj in store.categories.items():
            if str(cobj.get("name") or "").strip().lower() == cat_needle or str(cobj.get("slug") or "").strip().lower() == cat_needle:
                new_job["category_id"] = cid
                break
    clean_biz_addr = re.sub(r"\s+", " ", str(new_job.get("business_address") or "")).strip() or None
    biz_lat = new_job.get("business_lat")
    biz_lon = new_job.get("business_lon")
    biz_map_url = new_job.get("business_map_url")
    if clean_biz_addr:
        from app.services.nearby_business_service import build_business_map_url, geocode_street_address

        if biz_lat is None or biz_lon is None:
            city_hint = str(new_job.get("city") or "")
            loc_str = str(new_job.get("location") or "")
            state_hint = ""
            m_st = re.search(r",\s*([A-Z]{2})\b", loc_str)
            if m_st:
                state_hint = m_st.group(1)
            geo = await geocode_street_address(clean_biz_addr, city_hint, state_hint)
            if geo:
                biz_lat, biz_lon = geo
        if not biz_map_url:
            biz_map_url = build_business_map_url(clean_biz_addr, biz_lat, biz_lon)

    new_job.update({
        "title": clean_title,
        "company": clean_company,
        "description": clean_description,
        "business_address": clean_biz_addr,
        "business_lat": biz_lat,
        "business_lon": biz_lon,
        "business_map_url": biz_map_url,
        "id": job_id,
        "employer_id": user_id,
        "employer_name": user_data.get("name", user.get("name", "Employer")),
        "status": "active" if auto_approve else "pending",
        "moderation_status": "approved" if auto_approve else "pending",
        "applications_count": 0,
        "views_count": 0,
        "created_at": now,
        "updated_at": now
    })
    
    store.jobs[job_id] = new_job
    store.save_state(bump_catalog=True)
    from app.core.cache_gateway import gateway_cache
    from app.routers.categories import sync_store_categories_to_cms

    gateway_cache.invalidate_prefixes("/api/v1/jobs", "/api/v1/categories", "/api/v1/content")
    await sync_store_categories_to_cms()
    return new_job

@router.patch("/{job_id}")
async def update_job(job_id: str, req: JobUpdate, user: dict = Depends(require_auth)):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    user_id = user.get("sub")
    user_role = user.get("role")
    is_admin = user_role in ["admin", "super_admin"]

    if job.get("employer_id") != user_id and not is_admin:
        raise HTTPException(status_code=403, detail="You do not have permission to modify this job")

    update_fields = req.model_dump(exclude_unset=True)
    if not is_admin:
        update_fields.pop("moderation_status", None)

    for k, v in update_fields.items():
        if v is not None:
            job[k] = v

    if "category" in update_fields and update_fields["category"]:
        cat_needle = str(update_fields["category"]).strip().lower()
        for cid, cobj in store.categories.items():
            if str(cobj.get("name") or "").strip().lower() == cat_needle or str(cobj.get("slug") or "").strip().lower() == cat_needle:
                job["category_id"] = cid
                break

    if "business_address" in update_fields:
        clean_biz_addr = re.sub(r"\s+", " ", str(update_fields.get("business_address") or "")).strip() or None
        job["business_address"] = clean_biz_addr
        if clean_biz_addr:
            from app.services.nearby_business_service import build_business_map_url, geocode_street_address

            city_hint = str(job.get("city") or "")
            loc_str = str(job.get("location") or "")
            m_st = re.search(r",\s*([A-Z]{2})\b", loc_str)
            state_hint = m_st.group(1) if m_st else ""
            geo = await geocode_street_address(clean_biz_addr, city_hint, state_hint)
            if geo:
                job["business_lat"], job["business_lon"] = geo
            job["business_map_url"] = build_business_map_url(
                clean_biz_addr, job.get("business_lat"), job.get("business_lon")
            )
        else:
            job["business_lat"] = None
            job["business_lon"] = None
            job["business_map_url"] = None

    if update_fields.get("status") == "active":
        job["closure_reason"] = None
        job["closed_at"] = None

    now = datetime.now(timezone.utc)
    job["updated_at"] = now
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": user.get("email"),
        "action": "JOB_UPDATED_ADMIN" if is_admin else "JOB_UPDATED_EMPLOYER",
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": f"Updated job details: {job.get('title')} at {job.get('company')}",
        "timestamp": now,
    })
    store.save_state(bump_catalog=True)
    from app.core.cache_gateway import gateway_cache
    from app.routers.categories import sync_store_categories_to_cms

    gateway_cache.invalidate_prefixes("/api/v1/jobs", "/api/v1/categories", "/api/v1/content")
    await sync_store_categories_to_cms()
    return job


@router.post("/{job_id}/expire")
async def expire_or_reopen_job(
    job_id: str,
    req: JobExpireRequest,
    user: dict = Depends(require_auth),
):
    """Allow the employer owner or admin to expire a job (hired / without hire) or reopen it."""
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    user_id = user.get("sub")
    user_role = user.get("role")
    is_admin = user_role in ["admin", "super_admin"]
    if job.get("employer_id") != user_id and not is_admin:
        raise HTTPException(status_code=403, detail="You do not have permission to change this job status")

    reason = (req.reason or "closed_without_hire").strip().lower()
    now = datetime.now(timezone.utc)

    if reason == "reopen":
        job["status"] = "active"
        job["closure_reason"] = None
        job["closed_at"] = None
        action_label = "JOB_REOPENED"
        detail_msg = f"Reopened job posting: {job.get('title')}"
    else:
        normalized_reason = "hired" if reason == "hired" else "closed_without_hire"
        job["status"] = "expired"
        job["closure_reason"] = normalized_reason
        job["closed_at"] = now
        action_label = "JOB_EXPIRED_HIRED" if normalized_reason == "hired" else "JOB_EXPIRED_CLOSED"
        detail_msg = f"Marked job as expired ({normalized_reason}): {job.get('title')}"

    job["updated_at"] = now
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": user.get("email"),
        "action": action_label,
        "resource_type": "JOB",
        "resource_id": job_id,
        "details": detail_msg,
        "timestamp": now,
    })
    store.save_state(bump_catalog=True)
    from app.core.cache_gateway import gateway_cache
    from app.routers.categories import sync_store_categories_to_cms

    gateway_cache.invalidate_prefixes("/api/v1/jobs", "/api/v1/categories", "/api/v1/content")
    await sync_store_categories_to_cms()
    return {"message": detail_msg, "job": job}


@router.post("/{job_id}/request-update")
async def request_job_update_from_admin(
    job_id: str,
    req: JobUpdateRequestPayload,
    user: dict = Depends(require_auth),
):
    """Allow an employer or user to inform Admin to update or review job details."""
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    user_id = user.get("sub")
    user_obj = store.users.get(user_id, {})
    is_owner = job.get("employer_id") == user_id
    now = datetime.now(timezone.utc)
    req_id = f"req_{uuid.uuid4().hex[:10]}"

    record = {
        "id": req_id,
        "job_id": job_id,
        "job_title": job.get("title", ""),
        "company": job.get("company", ""),
        "requester_id": user_id,
        "requester_name": user_obj.get("name") or user.get("name") or "Employer",
        "requester_email": user_obj.get("email") or user.get("email") or "",
        "is_employer_owner": is_owner,
        "request_type": req.request_type if req.request_type in ("update_request", "report") else "update_request",
        "message": req.message.strip(),
        "status": "pending",
        "admin_note": None,
        "created_at": now,
        "updated_at": now,
    }
    store.job_requests.append(record)

    # Notify admin accounts (in-app + background email)
    admin_emails = []
    for u in store.users.values():
        if u.get("role") in ("admin", "super_admin") and u.get("email"):
            admin_emails.append(u["email"])
            notif_id = f"notif_{uuid.uuid4().hex[:10]}"
            store.notifications[notif_id] = {
                "id": notif_id,
                "user_id": u["id"],
                "title": f"Job Update Request: {job.get('title', job_id)}",
                "message": f"{record['requester_name']} requested an update for {job.get('title')}: {record['message'][:160]}",
                "type": "job_update_request",
                "is_read": False,
                "created_at": now,
            }

    if admin_emails:
        trigger_email_background(
            to=list(dict.fromkeys(admin_emails)),
            subject=f"Desi Jobs Admin Alert: Update Request for {job.get('title', job_id)}",
            html=_simple_html(
                f"<p><strong>Job:</strong> {job.get('title', '')} ({job_id})</p>"
                f"<p><strong>Requested By:</strong> {record['requester_name']} ({record['requester_email']})</p>"
                f"<p><strong>Message:</strong><br/>{record['message']}</p>"
                "<p>Open the Admin Panel &rarr; Jobs &rarr; Update Requests tab to edit the listing or mark resolved.</p>"
            ),
            reply_to=record["requester_email"] or None,
        )

    store.save_state()
    return {"message": "Your update request has been sent to the Admin team.", "request": record}

@router.delete("/{job_id}")
async def delete_job(job_id: str, user: dict = Depends(require_auth)):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
        
    user_id = user.get("sub")
    user_role = user.get("role")
    
    if job.get("employer_id") != user_id and user_role not in ["admin", "super_admin"]:
        raise HTTPException(status_code=403, detail="You do not have permission to delete this job")

    del store.jobs[job_id]
    store.save_state(bump_catalog=True)
    from app.core.cache_gateway import gateway_cache
    from app.routers.categories import sync_store_categories_to_cms

    gateway_cache.invalidate_prefixes("/api/v1/jobs", "/api/v1/categories", "/api/v1/content")
    await sync_store_categories_to_cms()
    return {"message": "Job deleted successfully"}
