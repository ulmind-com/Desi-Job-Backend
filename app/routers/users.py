import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode, urlparse
from fastapi import APIRouter, HTTPException, Depends, Query, status
from pydantic import BaseModel
from app.schemas.user import UserUpdateRequest, UserDashboardStats
from app.core.media import slim_media_ref
from app.core.security import get_current_user_payload, get_optional_user_payload
from app.core.validators import (
    is_valid_location,
    validate_full_name,
    validate_location,
    validate_phone,
)
from app.routers.locations import resolve_us_state
from app.services.digest_service import ensure_user_subscriptions
from app.services.quota_service import (
    get_candidate_quota_status,
    get_monetization_config,
    unlock_candidate_for_employer,
)
from app.services.seed_service import store
from app.services.profile_sections import CATALOG, profile_sections, validate_entries
from app.services.profile_community import community_view, persist_change, new_recommendation, notify_recommendation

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


@router.get("/me/photo-options")
async def get_photo_options(payload: dict = Depends(get_current_user_payload)):
    from app.services.profile_photo_options import PHOTO_OPTIONS
    return PHOTO_OPTIONS


@router.get("/me/recommendation-candidates")
async def recommendation_candidates(q: str = "", payload: dict = Depends(get_current_user_payload)):
    query = q.strip().lower()
    if len(query) < 2:
        return []
    caller = str(payload.get("sub") or "")
    return [{"id": u["id"], "name": u.get("name") or "Member", "headline": u.get("headline") or ""}
            for u in store.users.values() if u.get("id") and u["id"] != caller
            and u.get("is_active", True) and query in str(u.get("name") or "").lower()][:20]


class RecommendationRequestInput(BaseModel):
    recipient_id: str
    message: str = ""


@router.post("/me/recommendation-requests")
async def request_recommendation(req: RecommendationRequestInput, payload: dict = Depends(get_current_user_payload)):
    caller = str(payload.get("sub") or "")
    sender = store.users.get(caller)
    recipient = store.users.get(req.recipient_id)
    if not sender or not recipient or not recipient.get("is_active", True) or caller == req.recipient_id:
        raise HTTPException(status_code=400, detail="Choose another active member.")
    message = req.message.strip()
    if len(message) > 1000:
        raise HTTPException(status_code=400, detail="Message is too long.")
    requests = list(sender.get("profile_recommendation_requests") or [])
    now = datetime.now(timezone.utc)
    for item in requests:
        if item.get("recipient_id") == req.recipient_id:
            try:
                if (now - datetime.fromisoformat(item["created_at"])).days < 7:
                    raise HTTPException(status_code=409, detail="You recently requested a recommendation from this member.")
            except (ValueError, KeyError, TypeError):
                pass
    from uuid import uuid4
    requests.append({"recipient_id": req.recipient_id, "created_at": now.isoformat()})
    await persist_change(sender, "profile_recommendation_requests", requests[-200:])
    notification_id = "notif_" + uuid4().hex
    store.notifications[notification_id] = {
        "id": notification_id, "user_id": req.recipient_id, "actor_id": caller,
        "title": "Recommendation request",
        "message": f"{sender.get('name') or 'A member'} requested a recommendation." + (f" {message}" if message else ""),
        "type": "profile_recommendation_request",
        "link": f"/profile/{caller}", "is_read": False, "created_at": now,
    }
    store.save_state()
    return {"ok": True}


@router.get("/me")
async def get_my_profile(payload: dict = Depends(get_current_user_payload)):
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    safe = user.copy()
    safe.pop("hashed_password", None)
    full = str(safe.get("name") or "").strip()
    parts = full.split(" ", 1) if full else [""]
    safe.setdefault("first_name", parts[0] if parts else "")
    safe.setdefault("last_name", parts[1] if len(parts) > 1 else "")
    return safe


@router.patch("/me")
async def update_my_profile(req: UserUpdateRequest, payload: dict = Depends(get_current_user_payload)):
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    update_data = req.model_dump(exclude_unset=True)
    if ("first_name" in update_data or "last_name" in update_data) and "name" not in update_data:
        fn = str(update_data.get("first_name") if "first_name" in update_data else user.get("first_name") or "").strip()
        ln = str(update_data.get("last_name") if "last_name" in update_data else user.get("last_name") or "").strip()
        combined = f"{fn} {ln}".strip()
        if combined:
            update_data["name"] = combined
    if "name" in update_data:
        try:
            update_data["name"] = validate_full_name(update_data["name"])
            parts = update_data["name"].split(" ", 1)
            update_data.setdefault("first_name", parts[0])
            update_data.setdefault("last_name", parts[1] if len(parts) > 1 else "")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if "phone" in update_data:
        try:
            update_data["phone"] = validate_phone(update_data["phone"]) if str(update_data["phone"] or "").strip() else None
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

    for list_field in ("skills", "work_preferences", "languages"):
        if list_field in update_data and isinstance(update_data[list_field], list):
            cleaned = []
            for item in update_data[list_field]:
                val = str(item).strip()
                if val and val not in cleaned:
                    cleaned.append(val)
            update_data[list_field] = cleaned[:25]

    if "social_links" in update_data:
        links = update_data["social_links"] or {}
        if len(links) > 12:
            raise HTTPException(status_code=400, detail="Too many profile links")
        cleaned_links = {}
        for label, url in links.items():
            label, url = str(label).strip(), str(url).strip()
            parsed = urlparse(url)
            if not label or len(label) > 80 or len(url) > 500 or parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise HTTPException(status_code=400, detail="Enter a label and a valid HTTP or HTTPS URL for each link")
            cleaned_links[label] = url
        update_data["social_links"] = cleaned_links

    previous = user.copy()
    if "skills" in update_data and isinstance(update_data["skills"], list):
        active_skills = set(update_data["skills"])
        if isinstance(user.get("skill_endorsements"), dict):
            user["skill_endorsements"] = {k: v for k, v in user["skill_endorsements"].items() if k in active_skills}
    for k, v in update_data.items():
        if v is not None or k in ("phone", "preferred_location", "banner_url", "avatar_url", "avatar_source_url", "avatar_frame", "pronouns", "current_company", "education_label"):
            user[k] = v
    user["updated_at"] = datetime.now(timezone.utc)
    try:
        await store.save_to_mongo(scope="core", strict=True)
    except Exception:
        user.clear()
        user.update(previous)
        raise HTTPException(status_code=503, detail="Could not save profile changes. Please try again.")
    store.save_state()

    safe = user.copy()
    safe.pop("hashed_password", None)
    return safe


class ProfileSectionEntry(BaseModel):
    id: Optional[str] = None
    fields: dict[str, str]


class ProfileSectionUpdate(BaseModel):
    entries: list[ProfileSectionEntry]


@router.put("/me/profile-sections/{section_key}")
async def update_profile_section(section_key: str, req: ProfileSectionUpdate,
                                 payload: dict = Depends(get_current_user_payload)):
    user_id = str(payload.get("sub") or "")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    resumes = [r for r in store.resumes.values() if r.get("user_id") == user_id]
    current = profile_sections(user, resumes)
    try:
        entries = validate_entries(section_key, [e.model_dump() for e in req.entries], current.get(section_key, []))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    previous = user.get("editable_sections")
    user["editable_sections"] = {**(previous or {}), section_key: entries}
    user["updated_at"] = datetime.now(timezone.utc)
    try:
        await store.save_to_mongo(scope="core", strict=True)
    except Exception:
        if previous is None:
            user.pop("editable_sections", None)
        else:
            user["editable_sections"] = previous
        raise HTTPException(status_code=503, detail="Could not save profile changes. Please try again.")
    store.save_state()
    return {"section": section_key, "entries": entries}


class EndorsementRequest(BaseModel):
    skill: str
    endorsed: bool


class RecommendationRequest(BaseModel):
    text: str


class RecommendationStatusRequest(BaseModel):
    status: str


def _community_target(user_id):
    target = store.users.get(user_id)
    if not target or not target.get("is_active", True):
        raise HTTPException(status_code=404, detail="User not found")
    return target


@router.get("/{user_id}/profile-community")
async def get_profile_community(user_id: str, viewer: dict = Depends(get_current_user_payload)):
    return community_view(_community_target(user_id), str(viewer.get("sub") or ""))


@router.put("/{user_id}/skill-endorsement")
async def set_skill_endorsement(user_id: str, req: EndorsementRequest,
                                viewer: dict = Depends(get_current_user_payload)):
    viewer_id = str(viewer.get("sub") or "")
    target = _community_target(user_id)
    _community_target(viewer_id)
    if viewer_id == user_id:
        raise HTTPException(status_code=400, detail="You cannot endorse your own skills")
    if req.skill not in (target.get("skills") or []):
        raise HTTPException(status_code=404, detail="Skill not found")
    endorsements = {k: list(v) for k, v in (target.get("skill_endorsements") or {}).items()}
    ids = set(endorsements.get(req.skill, []))
    if req.endorsed:
        ids.add(viewer_id)
    else:
        ids.discard(viewer_id)
    endorsements[req.skill] = sorted(ids)
    await persist_change(target, "skill_endorsements", endorsements)
    return community_view(target, viewer_id)


@router.put("/{user_id}/recommendation")
async def write_recommendation(user_id: str, req: RecommendationRequest,
                               viewer: dict = Depends(get_current_user_payload)):
    viewer_id = str(viewer.get("sub") or "")
    target = _community_target(user_id)
    _community_target(viewer_id)
    if viewer_id == user_id:
        raise HTTPException(status_code=400, detail="You cannot recommend yourself")
    text = req.text.strip()
    if not 20 <= len(text) <= 5000:
        raise HTTPException(status_code=400, detail="Recommendation must be between 20 and 5000 characters")
    recs = [dict(r) for r in target.get("profile_recommendations") or []]
    existing = next((r for r in recs if r["author_id"] == viewer_id), None)
    if existing:
        existing.update(text=text, status="pending", updated_at=datetime.now(timezone.utc).isoformat())
    else:
        recs.append(new_recommendation(viewer_id, text))
    await persist_change(target, "profile_recommendations", recs)
    notify_recommendation(user_id, viewer_id)
    return community_view(target, viewer_id)


@router.patch("/{user_id}/recommendations/{recommendation_id}")
async def review_recommendation(user_id: str, recommendation_id: str, req: RecommendationStatusRequest,
                                viewer: dict = Depends(get_current_user_payload)):
    viewer_id = str(viewer.get("sub") or "")
    target = _community_target(user_id)
    if viewer_id != user_id:
        raise HTTPException(status_code=403, detail="Only the recipient can review recommendations")
    if req.status not in ("visible", "hidden"):
        raise HTTPException(status_code=400, detail="Invalid status")
    recs = [dict(r) for r in target.get("profile_recommendations") or []]
    rec = next((r for r in recs if r["id"] == recommendation_id), None)
    if not rec:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    rec["status"] = req.status
    await persist_change(target, "profile_recommendations", recs)
    return community_view(target, viewer_id)


@router.delete("/{user_id}/recommendations/{recommendation_id}")
async def delete_recommendation(user_id: str, recommendation_id: str,
                                viewer: dict = Depends(get_current_user_payload)):
    viewer_id = str(viewer.get("sub") or "")
    target = _community_target(user_id)
    recs = target.get("profile_recommendations") or []
    rec = next((r for r in recs if r["id"] == recommendation_id), None)
    if not rec:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    if viewer_id not in (user_id, rec["author_id"]):
        raise HTTPException(status_code=403, detail="You cannot delete this recommendation")
    await persist_change(target, "profile_recommendations", [r for r in recs if r["id"] != recommendation_id])
    return community_view(target, viewer_id)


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
    caller_id = str(payload.get("sub") or "")
    caller_user = store.users.get(caller_id) or {}
    caller_role = str(payload.get("role") or caller_user.get("role") or "")
    caller_roles = set(caller_user.get("roles") or [])
    if caller_role not in ("employer", "admin", "super_admin") and "employer" not in caller_roles:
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

    caller_id = str(payload.get("sub") or "")
    mon_cfg = get_monetization_config()
    cand_quota = get_candidate_quota_status(caller_id)
    unlocked_set = set(cand_quota.get("unlocked_candidate_ids") or [])
    free_visible = bool(mon_cfg.get("candidate_contact_free_visible", False)) or caller_role in ("admin", "super_admin")

    matched_items = []
    for u in store.users.values():
        if not u.get("is_active", True):
            continue
        is_candidate = u.get("role") == "job_seeker" or (
            u.get("open_to_work", False) is True and "job_seeker" in (u.get("roles") or [])
        )
        if not is_candidate:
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

        full_name = str(u.get("name") or "Candidate").strip()
        name_parts = full_name.split(" ", 1) if full_name else ["Candidate"]
        fn = (u.get("first_name") or name_parts[0]).strip()
        ln = (u.get("last_name") or (name_parts[1] if len(name_parts) > 1 else "")).strip()
        is_unlocked = free_visible or (u["id"] in unlocked_set)

        matched_items.append({
            "id": u["id"],
            "name": full_name,
            "first_name": fn,
            "last_name": ln,
            "email": (u.get("email") or "") if is_unlocked else "",
            "phone": (u.get("phone") or "") if is_unlocked else "",
            "has_email": bool((u.get("email") or "").strip()),
            "has_phone": bool((u.get("phone") or "").strip()),
            "contact_unlocked": is_unlocked,
            "avatar_url": slim_media_ref(u.get("avatar_url")),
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
        "monetization": cand_quota,
    }


@router.post("/candidates/{candidate_id}/unlock")
async def unlock_candidate_contact(
    candidate_id: str,
    payload: dict = Depends(get_current_user_payload),
):
    """Unlock a candidate's full Phone & Email under backend-configurable monetization limits."""
    caller_id = str(payload.get("sub") or "")
    caller_user = store.users.get(caller_id) or {}
    caller_role = str(payload.get("role") or caller_user.get("role") or "")
    caller_roles = set(caller_user.get("roles") or [])
    if caller_role not in ("employer", "admin", "super_admin") and "employer" not in caller_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Employers / Recruiters can unlock candidate contacts.",
        )
    cand = store.users.get(candidate_id)
    is_cand = bool(
        cand
        and (
            cand.get("role") == "job_seeker"
            or (cand.get("open_to_work", False) is True and "job_seeker" in (cand.get("roles") or []))
        )
    )
    if not is_cand:
        raise HTTPException(status_code=404, detail="Candidate not found")

    caller_id = str(payload.get("sub") or "")
    allowed, already_unlocked, quota = unlock_candidate_for_employer(caller_id, candidate_id, caller_role)
    if not allowed:
        return {
            "allowed": False,
            "already_unlocked": False,
            "reason": "candidate_quota_exceeded",
            "quota": quota,
        }
    from app.services.profile_access_audit import access_source, record_access
    source, payment_id = access_source(caller_id, candidate_id,
        free_visible=bool(get_monetization_config().get("candidate_contact_free_visible")),
        admin=caller_role in ("admin", "super_admin"))
    await record_access(caller_id, candidate_id, "contact_unlock", source, payment_id)
    return {
        "allowed": True,
        "already_unlocked": already_unlocked,
        "candidate": {
            "id": cand["id"],
            "name": cand.get("name"),
            "phone": cand.get("phone") or "",
            "email": cand.get("email") or "",
        },
        "quota": quota,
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


@router.get("/me/profile-insights")
async def get_my_profile_insights(payload: dict = Depends(get_current_user_payload)):
    """Dynamic backend profile completion suggestions & similar public network profiles (zero PII)."""
    user_id = str(payload.get("sub") or "")
    me = store.users.get(user_id)
    if not me:
        raise HTTPException(status_code=404, detail="User not found")

    role = str(me.get("role") or "job_seeker")
    res_count = sum(1 for r in store.resumes.values() if r.get("user_id") == user_id)
    posted_count = sum(1 for j in store.jobs.values() if j.get("employer_id") == user_id)

    suggestions = []
    if not (me.get("about") or "").strip():
        suggestions.append({
            "key": "about",
            "title": "Add a summary about your work experience",
            "description": "Stand out to hiring managers by highlighting shifts, stores, or skills.",
            "cta": "Add summary",
            "action": "edit_about",
        })
    if len(me.get("skills") or []) < 3:
        suggestions.append({
            "key": "skills",
            "title": "Highlight top skills on your profile",
            "description": "Members with 3+ skills appear higher in employer searches.",
            "cta": "Add skills",
            "action": "edit_skills",
        })
    if role != "employer" and res_count == 0:
        suggestions.append({
            "key": "resume",
            "title": "Create an ATS resume with AI Photo OCR",
            "description": "Snap a photo of your existing resume to unlock 1-click applications.",
            "cta": "Build Resume",
            "action": "route:/resume-builder",
        })
    if not (me.get("banner_url") or "").strip():
        suggestions.append({
            "key": "banner",
            "title": "Personalize your profile cover banner",
            "description": "Add a clean cover photo so your profile feels polished and trustworthy.",
            "cta": "Add banner",
            "action": "edit_banner",
        })
    if role == "employer" and posted_count == 0:
        suggestions.append({
            "key": "post_job",
            "title": "Publish your first verified US job opening",
            "description": "Reach active local candidates searching in your state and city.",
            "cta": "Post a Job",
            "action": "route:/post-job",
        })

    my_loc = str(me.get("location") or "").lower()
    my_state = my_loc.split(",")[-1].strip() if "," in my_loc else ""
    candidates = []
    for u in store.users.values():
        uid = u.get("id")
        if not uid or uid == user_id or not u.get("is_active", True):
            continue
        u_loc = str(u.get("location") or "")
        score = 0
        if my_state and my_state in u_loc.lower():
            score += 2
        if u.get("role") == role:
            score += 1
        if u.get("avatar_url"):
            score += 1
        candidates.append((score, str(u.get("created_at") or ""), {
            "id": uid,
            "name": u.get("name") or "Member",
            "headline": u.get("headline") or ("Hiring Manager" if u.get("role") == "employer" else "Job Seeker"),
            "location": u_loc if is_valid_location(u_loc) else "",
            "avatar_url": slim_media_ref(u.get("avatar_url")),
            "role": u.get("role") or "job_seeker",
            "is_verified": bool(u.get("is_verified", False)),
        }))

    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    all_ranked = [item[2] for item in candidates]
    similar_profiles = all_ranked[:4]
    similar_ids = {p["id"] for p in similar_profiles}
    people_you_may_know = [p for p in all_ranked if p["id"] not in similar_ids][:5]
    if not people_you_may_know:
        people_you_may_know = all_ranked[:5]

    return {
        "suggestions": suggestions[:4],
        "similar_profiles": similar_profiles,
        "people_you_may_know": people_you_may_know,
        **_build_dynamic_profile_cards(me, is_owner=True),
    }


def _profile_sections(resumes: list[dict]) -> dict:
    resume = next((r for r in resumes if r.get("is_default")), resumes[0] if resumes else {})
    data = resume.get("data") or {}
    return {
        "work_experience": data.get("work_experience") or data.get("experience") or [],
        "education": data.get("education") or [],
        "certifications": data.get("certifications") or [],
    }


def _build_dynamic_profile_cards(target_user: dict, is_owner: bool) -> dict:
    """Shared helper for dynamic analytics, featured items, and suggested categories (zero hardcoding)."""
    from app.routers.categories import _default_photo_by_name, category_job_counts, ordered_categories

    user_id = str(target_user.get("id") or "")
    role = str(target_user.get("role") or "job_seeker")
    roles = set(target_user.get("roles") or [role])
    is_employer = role == "employer" or "employer" in roles

    user_resumes = [r for r in store.resumes.values() if r.get("user_id") == user_id]
    user_resumes.sort(key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""), reverse=True)

    posted_jobs = [
        j for j in store.jobs.values()
        if j.get("employer_id") == user_id
        and (
            is_owner
            or (j.get("status", "active") == "active" and j.get("moderation_status", "approved") == "approved")
        )
    ]
    posted_jobs.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
    posted_job_ids = {j.get("id") for j in posted_jobs if j.get("id")}

    apps_sent = sum(1 for a in store.applications.values() if a.get("user_id") == user_id)
    apps_received = sum(1 for a in store.applications.values() if a.get("job_id") in posted_job_ids)
    total_job_views = sum(int(j.get("views_count") or 0) for j in posted_jobs)
    profile_views = int(target_user.get("profile_views_count") or 0)

    if is_employer:
        analytics_items = [
            {
                "key": "profile_views",
                "count": profile_views,
                "label": "profile views",
                "description": "Discover who's viewed your hiring profile.",
                "sublabel": "",
                "href": f"/profile/{user_id}",
            },
            {
                "key": "post_impressions",
                "count": total_job_views,
                "label": "job impressions",
                "description": "Check out candidates engaging with your openings.",
                "sublabel": f"{len(posted_jobs)} active jobs",
                "href": "/dashboard?tab=posted_jobs" if is_owner else "/jobs",
            },
            {
                "key": "applicants_received",
                "count": apps_received,
                "label": "applicants received",
                "description": "Direct candidates applying across your listings.",
                "sublabel": "",
                "href": "/dashboard?tab=received_applicants" if is_owner else "/jobs",
            },
        ]
    else:
        combined_skills = list(
            dict.fromkeys([
                *(target_user.get("skills") or []),
                *(((user_resumes[0].get("data") or {}).get("skills") or []) if user_resumes else []),
            ])
        )
        analytics_items = [
            {
                "key": "profile_views",
                "count": profile_views,
                "label": "profile views",
                "description": "Discover employers who viewed your profile.",
                "sublabel": "",
                "href": f"/profile/{user_id}",
            },
            {
                "key": "applications_sent",
                "count": apps_sent,
                "label": "applications sent",
                "description": "Track roles you applied to across the USA.",
                "sublabel": "",
                "href": "/dashboard?tab=applications" if is_owner else "/jobs",
            },
            {
                "key": "skills_resumes",
                "count": len(combined_skills) if combined_skills else len(user_resumes),
                "label": "skills indexed" if combined_skills else "ATS resumes",
                "description": "Boost visibility in employer candidate searches.",
                "sublabel": f"{len(user_resumes)} ATS resume" + ("" if len(user_resumes) == 1 else "s"),
                "href": "/dashboard?tab=resumes" if is_owner else "/resume-builder",
            },
        ]

    featured_items = []
    for j in posted_jobs[:4]:
        loc = ", ".join(part for part in [j.get("city"), j.get("state")] if part) or "United States"
        s_min = j.get("salary_min")
        s_max = j.get("salary_max")
        salary_txt = f"${s_min:,}-${s_max:,}" if s_min and s_max else (f"${s_min:,}+" if s_min else (j.get("job_type") or "Verified Opening"))
        j_apps = sum(1 for a in store.applications.values() if a.get("job_id") == j.get("id"))
        j_views = int(j.get("views_count") or 0)
        featured_items.append({
            "id": str(j.get("id") or ""),
            "kind": "job",
            "tag": "Job Post",
            "title": str(j.get("title") or "Job Opening"),
            "subtitle": f"{loc} · {salary_txt}",
            "image_url": slim_media_ref(j.get("image_url")),
            "metric_label": f"{j_views} views · {j_apps} applicants",
            "href": f"/jobs?currentJobId={j.get('id')}",
        })

    if is_owner or target_user.get("open_to_work", True):
        for r in user_resumes[:3]:
            rdata = r.get("data") or {}
            rskills = rdata.get("skills") or []
            featured_items.append({
                "id": str(r.get("id") or ""),
                "kind": "resume",
                "tag": "ATS Resume",
                "title": str(r.get("title") or rdata.get("full_name") or "Saved ATS Resume"),
                "subtitle": str(rdata.get("professional_summary") or "AI-structured US resume ready for employers.")[:110],
                "image_url": None,
                "metric_label": f"{len(rskills)} skills · Ready to apply",
                "href": "/dashboard?tab=resumes" if is_owner else f"/profile/{user_id}",
            })

    counts = category_job_counts()
    default_photos = _default_photo_by_name()
    suggested_cats = []
    for cat in ordered_categories():
        cat_id = cat["id"]
        if cat.get("is_active") is False:
            continue
        cname = str(cat.get("name") or "").strip()
        if not cname:
            continue
        jobs_cnt = counts.get(cat_id, 0)
        if not jobs_cnt:
            continue
        photo_ref = cat.get("photo") or default_photos.get(cname.lower(), "")
        suggested_cats.append({
            "id": cat_id,
            "name": cname,
            "slug": cat.get("slug") or cat_id,
            "jobs_count": jobs_cnt,
            "image_url": slim_media_ref(photo_ref),
            "href": "/jobs?" + urlencode({"category": cat_id}),
        })

    return {
        "analytics": analytics_items if is_owner else [],
        "featured_items": [item for item in featured_items if is_owner or item["kind"] == "job"][:6],
        "suggested_categories": suggested_cats[:3],
        "profile_sections": {
            **_profile_sections(user_resumes),
            "editable_sections": profile_sections(target_user, user_resumes, owner=is_owner),
            "section_catalog": CATALOG,
        },
    }


class EmailSubscriptionUpdateRequest(BaseModel):
    job_alerts: Optional[bool] = None
    weekly_digest: Optional[bool] = None
    product_updates: Optional[bool] = None
    marketing_announcements: Optional[bool] = None


@router.get("/me/subscriptions")
async def get_my_email_subscriptions(payload: dict = Depends(get_current_user_payload)):
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return ensure_user_subscriptions(user)


@router.put("/me/subscriptions")
async def update_my_email_subscriptions(
    req: EmailSubscriptionUpdateRequest,
    payload: dict = Depends(get_current_user_payload),
):
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    subs = dict(ensure_user_subscriptions(user))
    for k in ("job_alerts", "weekly_digest", "product_updates", "marketing_announcements"):
        val = getattr(req, k)
        if val is not None:
            subs[k] = bool(val)
    if any(subs.get(k) for k in ("job_alerts", "weekly_digest", "product_updates", "marketing_announcements")):
        subs["unsubscribed_at"] = None
    else:
        subs["unsubscribed_at"] = datetime.now(timezone.utc).isoformat()
    user["email_subscriptions"] = subs
    user["updated_at"] = datetime.now(timezone.utc)
    store.save_state(immediate=False, scope="core")
    return subs


@router.get("/{user_id}/public-insights")
async def get_user_public_insights(
    user_id: str,
    viewer: Optional[dict] = Depends(get_optional_user_payload),
):
    """Dynamic network cards, featured jobs/resumes, analytics & categories for public profile rail (zero PII)."""
    from app.routers.content import get_cms_section

    auth_cfg = await get_cms_section("auth_signup")
    if bool(auth_cfg.get("require_auth_for_public_profile", True)) and not viewer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in to view member profiles.",
        )
    target = store.users.get(user_id)
    if not target or not target.get("is_active", True):
        raise HTTPException(status_code=404, detail="User not found")

    viewer_id = str(viewer.get("sub") or "") if viewer else ""
    is_owner = bool(viewer_id and viewer_id == user_id)

    t_loc = str(target.get("location") or "").lower()
    t_state = t_loc.split(",")[-1].strip() if "," in t_loc else ""
    t_role = str(target.get("role") or "job_seeker")

    candidates = []
    for u in store.users.values():
        uid = u.get("id")
        if not uid or uid == user_id or not u.get("is_active", True):
            continue
        u_loc = str(u.get("location") or "")
        score = 0
        if t_state and t_state in u_loc.lower():
            score += 2
        if u.get("role") == t_role:
            score += 1
        if u.get("avatar_url"):
            score += 1
        candidates.append((score, str(u.get("created_at") or ""), {
            "id": uid,
            "name": u.get("name") or "Member",
            "headline": u.get("headline") or ("Hiring Manager" if u.get("role") == "employer" else "Job Seeker"),
            "location": u_loc if is_valid_location(u_loc) else "",
            "avatar_url": slim_media_ref(u.get("avatar_url")),
            "role": u.get("role") or "job_seeker",
            "is_verified": bool(u.get("is_verified", False)),
        }))
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    all_ranked = [item[2] for item in candidates]
    similar_profiles = all_ranked[:4]
    similar_ids = {p["id"] for p in similar_profiles}
    people_you_may_know = [p for p in all_ranked if p["id"] not in similar_ids][:5]
    if not people_you_may_know:
        people_you_may_know = all_ranked[:5]

    return {
        "similar_profiles": similar_profiles,
        "people_you_may_know": people_you_may_know,
        **_build_dynamic_profile_cards(target, is_owner=is_owner),
    }


@router.get("/{user_id}")
async def get_user_public_profile(
    user_id: str,
    viewer: Optional[dict] = Depends(get_optional_user_payload),
):
    from app.routers.content import get_cms_section

    auth_cfg = await get_cms_section("auth_signup")
    if bool(auth_cfg.get("require_auth_for_public_profile", True)) and not viewer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in to view member profiles.",
        )
    user = store.users.get(user_id)
    if not user or not user.get("is_active", True):
        raise HTTPException(status_code=404, detail="User not found")
    viewer_id_check = str(viewer.get("sub") or "") if viewer else ""
    if viewer_id_check != user_id:
        user["profile_views_count"] = int(user.get("profile_views_count") or 0) + 1
        store.save_state(immediate=False, scope="core")
    posted_count = sum(1 for j in store.jobs.values() if j.get("employer_id") == user_id)
    user_resumes = [r for r in store.resumes.values() if r.get("user_id") == user_id]
    user_resumes.sort(
        key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""),
        reverse=True,
    )
    latest_resume = next((r for r in user_resumes if r.get("is_default")), user_resumes[0] if user_resumes else None)
    res_data = (latest_resume or {}).get("data") or {}

    viewer_id = str(viewer.get("sub") or "") if viewer else ""
    viewer_user = store.users.get(viewer_id) or {} if viewer_id else {}
    viewer_role = str(viewer.get("role") or viewer_user.get("role") or "") if viewer else ""
    viewer_roles = set(viewer_user.get("roles") or [])
    is_owner = bool(viewer_id and viewer_id == user_id)
    is_admin = viewer_role in ("admin", "super_admin")
    is_employer_viewer = is_admin or viewer_role == "employer" or "employer" in viewer_roles

    mon_cfg = get_monetization_config()
    unlocked_by_employer = False
    cand_monetization = None
    if is_employer_viewer and not is_owner:
        cand_quota = get_candidate_quota_status(viewer_id)
        cand_monetization = cand_quota
        unlocked_ids = set(cand_quota.get("unlocked_candidate_ids") or [])
        applied_to_viewer_job = any(
            a.get("user_id") == user_id
            and (store.jobs.get(a.get("job_id") or "") or {}).get("employer_id") == viewer_id
            for a in store.applications.values()
        )
        unlocked_by_employer = (
            bool(mon_cfg.get("candidate_contact_free_visible", False))
            or is_admin
            or (user_id in unlocked_ids)
            or applied_to_viewer_job
        )

    contact_unlocked = is_owner or unlocked_by_employer
    if viewer_id and not is_owner:
        from app.services.profile_access_audit import access_source, record_access
        source, payment_id = access_source(viewer_id, user_id,
            free_visible=bool(mon_cfg.get("candidate_contact_free_visible", False)) and is_employer_viewer,
            admin=is_admin, applicant=bool(is_employer_viewer and applied_to_viewer_job))
        await record_access(viewer_id, user_id, "profile_view",
                            source if contact_unlocked else "profile", payment_id if contact_unlocked else None)
    combined_skills = user.get("skills", res_data.get("skills") or [])
    apps_count = sum(1 for a in store.applications.values() if a.get("user_id") == user_id)

    return {
        "id": user["id"],
        "name": user["name"],
        "role": user.get("role", "job_seeker"),
        "roles": user.get("roles") or [user.get("role", "job_seeker")],
        "headline": user.get("headline"),
        "location": user.get("location"),
        "preferred_location": user.get("preferred_location"),
        "about": user.get("about", res_data.get("professional_summary")),
        "skills": combined_skills,
        "avatar_url": user.get("avatar_url"),
        "banner_url": user.get("banner_url"),
        "pronouns": user.get("pronouns"),
        "open_to_work": user.get("open_to_work", True),
        "work_preferences": user.get("work_preferences") or [],
        "current_company": user.get("current_company"),
        "education_label": user.get("education_label"),
        "languages": user.get("languages", ["English"]),
        "is_verified": bool(user.get("is_verified", False)),
        "posted_jobs_count": posted_count,
        "resumes_count": len(user_resumes),
        "applications_count": apps_count,
        # Full job-seeker resume details visible to hiring managers & owner
        "resume_summary": res_data.get("professional_summary") or "",
        **_profile_sections(user_resumes),
        "editable_sections": profile_sections(user, user_resumes, owner=is_owner),
        "section_catalog": CATALOG,
        "social_links": user.get("social_links") or {},
        "has_resume": bool(latest_resume),
        # Gated contact fields (respects backend candidate contact visibility & unlock quota)
        "phone": (user.get("phone") or res_data.get("phone") or "") if contact_unlocked else "",
        "email": (user.get("email") or res_data.get("email") or "") if contact_unlocked else "",
        "has_phone": bool((user.get("phone") or res_data.get("phone") or "").strip()),
        "has_email": bool((user.get("email") or res_data.get("email") or "").strip()),
        "contact_unlocked": contact_unlocked,
        "can_unlock_contact": bool(is_employer_viewer and not is_owner and not contact_unlocked),
        "candidate_quota": cand_monetization,
        "created_at": user.get("created_at"),
    }
