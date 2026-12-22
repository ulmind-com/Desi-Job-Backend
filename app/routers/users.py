import re
from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, HTTPException, Depends, Query, status
from app.schemas.user import UserUpdateRequest, UserDashboardStats
from app.core.security import get_current_user_payload
from app.core.validators import (
    is_valid_location,
    validate_full_name,
    validate_location,
    validate_phone,
)
from app.routers.locations import resolve_us_state
from app.services.seed_service import store

router = APIRouter(prefix="/users", tags=["Users"])


def _location_matches(candidate_location: Optional[str], query_filter: str, allow_anywhere: bool = False) -> bool:
    needle = (query_filter or "").strip().lower()
    if not needle:
        return True
    haystack = (candidate_location or "").strip()
    if not haystack:
        return False
    hay_lower = haystack.lower()
    if allow_anywhere and any(tok in hay_lower for tok in ("anywhere", "relocate", "remote")):
        return True
    if needle in hay_lower:
        return True
    resolved = resolve_us_state(query_filter)
    if resolved:
        code_pat = rf"\b{re.escape(resolved['code'])}\b"
        if re.search(code_pat, haystack, re.IGNORECASE) or resolved["name"].lower() in hay_lower:
            return True
    tokens = [t.strip().lower() for t in re.split(r"[,\s]+", needle) if len(t.strip()) >= 2]
    return all(tok in hay_lower for tok in tokens) if tokens else False


@router.get("/me")
async def get_my_profile(payload: dict = Depends(get_current_user_payload)):
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    safe = user.copy()
    safe.pop("hashed_password", None)
    return safe


@router.patch("/me")
async def update_my_profile(req: UserUpdateRequest, payload: dict = Depends(get_current_user_payload)):
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    update_data = req.model_dump(exclude_unset=True)
    if "name" in update_data:
        try:
            update_data["name"] = validate_full_name(update_data["name"])
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if "phone" in update_data:
        try:
            update_data["phone"] = validate_phone(update_data["phone"])
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if "location" in update_data and update_data["location"] is not None:
        if update_data["location"].strip():
            try:
                update_data["location"] = validate_location(update_data["location"])
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if "preferred_location" in update_data:
        raw_pref = update_data["preferred_location"]
        if raw_pref and raw_pref.strip():
            try:
                update_data["preferred_location"] = validate_location(raw_pref)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        else:
            update_data["preferred_location"] = None

    for k, v in update_data.items():
        if v is not None or k == "preferred_location":
            user[k] = v
    user["updated_at"] = datetime.now(timezone.utc)
    store.save_state()

    safe = user.copy()
    safe.pop("hashed_password", None)
    return safe


@router.get("/candidates")
async def search_candidates_for_employer(
    q: str = "",
    current_location: str = "",
    required_location: str = "",
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=50),
    payload: dict = Depends(get_current_user_payload),
):
    """Search active job seekers by Current Location, Required Work Location, and skills/keywords."""
    caller_role = str(payload.get("role") or "")
    if caller_role not in ("employer", "admin", "super_admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Employers / Recruiters can search candidates.",
        )

    # Index latest resume details & application counts per candidate
    latest_resumes = {}
    for res in store.resumes.values():
        uid = res.get("user_id")
        if not uid:
            continue
        prev = latest_resumes.get(uid)
        if not prev or str(res.get("updated_at") or res.get("created_at") or "") > str(prev.get("updated_at") or prev.get("created_at") or ""):
            latest_resumes[uid] = res

    app_counts = {}
    for app in store.applications.values():
        uid = app.get("user_id")
        if uid:
            app_counts[uid] = app_counts.get(uid, 0) + 1

    q_clean = (q or "").strip().lower()
    curr_clean = (current_location or "").strip()
    req_clean = (required_location or "").strip()

    matched_items = []
    for u in store.users.values():
        if u.get("role") != "job_seeker" or not u.get("is_active", True):
            continue

        u_loc = u.get("location") or ""
        u_req_loc = u.get("preferred_location") or ""

        if curr_clean and not _location_matches(u_loc, curr_clean, allow_anywhere=False):
            continue
        if req_clean:
            # Match either explicitly required location OR current location if required_location isn't set yet
            matches_req = _location_matches(u_req_loc, req_clean, allow_anywhere=True)
            matches_curr_fallback = (not u_req_loc) and _location_matches(u_loc, req_clean, allow_anywhere=False)
            if not (matches_req or matches_curr_fallback):
                continue

        res_doc = latest_resumes.get(u["id"], {})
        res_data = res_doc.get("data") or {}
        combined_skills = list(
            dict.fromkeys([
                *(u.get("skills") or []),
                *(res_data.get("skills") or []),
            ])
        )
        summary_text = res_data.get("professional_summary") or u.get("about") or ""

        if q_clean:
            haystack = " ".join([
                u.get("name") or "",
                u.get("headline") or "",
                u_loc,
                u_req_loc,
                summary_text,
                " ".join(str(s) for s in combined_skills),
            ]).lower()
            if q_clean not in haystack:
                continue

        matched_items.append({
            "id": u["id"],
            "name": u.get("name") or "Candidate",
            "email": u.get("email") or "",
            "phone": u.get("phone") or "",
            "avatar_url": u.get("avatar_url"),
            "headline": u.get("headline") or "Job Seeker",
            "location": u_loc if is_valid_location(u_loc) else "",
            "preferred_location": u_req_loc if is_valid_location(u_req_loc) else "",
            "skills": combined_skills[:12],
            "summary": summary_text[:280],
            "applications_count": app_counts.get(u["id"], 0),
            "created_at": u.get("created_at"),
        })

    matched_items.sort(
        key=lambda c: (
            1 if c["preferred_location"] else 0,
            1 if c["location"] else 0,
            str(c.get("created_at") or ""),
        ),
        reverse=True,
    )

    total = len(matched_items)
    total_pages = max(1, (total + limit - 1) // limit)
    start = (page - 1) * limit
    return {
        "items": matched_items[start : start + limit],
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages,
    }


@router.get("/me/dashboard", response_model=UserDashboardStats)
async def get_user_dashboard(payload: dict = Depends(get_current_user_payload)):
    user_id = payload.get("sub")
    
    apps_count = sum(1 for a in store.applications.values() if a["user_id"] == user_id)
    posted_count = sum(1 for j in store.jobs.values() if j.get("employer_id") == user_id)
    res_count = sum(1 for r in store.resumes.values() if r["user_id"] == user_id)
    
    return {
        "applied_jobs_count": apps_count,
        "saved_jobs_count": 0,
        "posted_jobs_count": posted_count,
        "resumes_count": res_count
    }


@router.get("/{user_id}")
async def get_user_public_profile(user_id: str):
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {
        "id": user["id"],
        "name": user["name"],
        "headline": user.get("headline"),
        "location": user.get("location"),
        "preferred_location": user.get("preferred_location"),
        "about": user.get("about"),
        "skills": user.get("skills", []),
        "avatar_url": user.get("avatar_url"),
        "created_at": user.get("created_at"),
    }
