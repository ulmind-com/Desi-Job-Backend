import uuid
from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, HTTPException, Query, Depends
from pydantic import BaseModel, EmailStr
from app.schemas.application import (
    ApplicationCreate, ApplicationStatusUpdate, ApplicationOut, ApplicationListResponse
)
from app.core.media import slim_resume_snapshot
from app.core.pagination import paginate_items
from app.core.security import require_auth
from app.services.seed_service import store
from app.services.email_service import (
    send_application_emails,
    send_forward_to_hiring_manager_email,
    send_status_update_email,
)
from app.services.quota_service import access_job_for_user, get_monetization_config

router = APIRouter(prefix="/applications", tags=["Applications"])

@router.post("", response_model=ApplicationOut)
async def submit_application(req: ApplicationCreate, user: dict = Depends(require_auth)):
    user_id = user.get("sub")
    user_role = user.get("role") or "job_seeker"
    mon_cfg = get_monetization_config()

    if mon_cfg.get("maintenance_mode_enabled"):
        raise HTTPException(
            status_code=503,
            detail=mon_cfg.get("maintenance_message") or "Platform is currently in maintenance mode.",
        )

    if not mon_cfg.get("allow_job_apply_enabled", True):
        raise HTTPException(
            status_code=403,
            detail="Job applications are temporarily paused by the Administrator.",
        )

    if user_role == "employer" and not mon_cfg.get("allow_employer_apply_jobs", True):
        raise HTTPException(
            status_code=403,
            detail="Employer accounts must switch to Job Seeker mode before applying for jobs.",
        )

    # Check if job exists and is active
    job = store.jobs.get(req.job_id)
    if not job or job.get("status") != "active":
        raise HTTPException(status_code=400, detail="This job opening is no longer active or accepting applications")

    max_apps = int(mon_cfg.get("max_applications_per_job") or 0)
    if max_apps > 0:
        cur_apps = sum(1 for a in store.applications.values() if a.get("job_id") == req.job_id)
        if cur_apps >= max_apps:
            raise HTTPException(
                status_code=400,
                detail="This job opening has reached the maximum number of applications.",
            )

    # Prevent duplicate applications
    for app in store.applications.values():
        if app.get("job_id") == req.job_id and app.get("user_id") == user_id:
            raise HTTPException(status_code=400, detail="You have already applied for this position")

    # Enforce configured free job view/unlock quota so Apply Now cannot bypass the gate on unseen jobs
    allowed, _, quota = access_job_for_user(
        user_id=user_id,
        job_id=req.job_id,
        user_role=user_role,
        job=job,
    )
    if not allowed:
        limit_n = mon_cfg["job_free_limit"]
        cooldown_lbl = mon_cfg.get("job_cooldown_label") or f"{mon_cfg['job_cooldown_hours']} hours"
        price_n = mon_cfg["job_unlock_price_usd"]
        if quota.get("free_limit_exhausted"):
            err_msg = f"Your lifetime free job view limit has been reached. Unlock {limit_n} more jobs for ${price_n}."
        else:
            err_msg = f"You have used all {limit_n} job views for this period. Wait {cooldown_lbl} or unlock {limit_n} more jobs for ${price_n}."
        raise HTTPException(
            status_code=402,
            detail={
                "code": "QUOTA_EXCEEDED",
                "message": err_msg,
                "quota": quota,
            },
        )

    # Locate resume snapshot
    resume_snapshot = None
    resume_id = req.resume_id
    if not resume_id:
        # Check user's default resume
        user_obj = store.users.get(user_id, {})
        resume_id = user_obj.get("default_resume_id")
        
    if resume_id and resume_id in store.resumes:
        resume_snapshot = store.resumes[resume_id]["data"]
    elif req.custom_resume_data:
        resume_snapshot = req.custom_resume_data
        # Ensure submitted resume is also recorded in store.resumes if user has none saved there yet
        if not resume_id or resume_id not in store.resumes:
            new_res_id = f"res_{uuid.uuid4().hex[:10]}"
            snap_name = (resume_snapshot.get("full_name") or req.full_name or "Candidate").strip()
            now_res = datetime.now(timezone.utc)
            store.resumes[new_res_id] = {
                "id": new_res_id,
                "user_id": user_id,
                "title": f"{snap_name} — Application Resume",
                "data": resume_snapshot,
                "is_default": not any(r.get("user_id") == user_id for r in store.resumes.values()),
                "source_type": "manual",
                "source_image_url": None,
                "pdf_download_url": f"/api/v1/resumes/{new_res_id}/download-pdf",
                "created_at": now_res,
                "updated_at": now_res,
            }
            resume_id = new_res_id

    app_id = f"app_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    
    application = {
        "id": app_id,
        "job_id": req.job_id,
        "job_title": job["title"],
        "company_name": job["company"],
        "job_location": job["location"],
        "user_id": user_id,
        "full_name": req.full_name,
        "email": req.email,
        "phone": req.phone,
        "cover_letter": req.cover_letter,
        "resume_id": resume_id,
        "resume_snapshot": resume_snapshot,
        "status": "Applied",
        "employer_notes": None,
        "created_at": now,
        "updated_at": now
    }
    
    store.applications[app_id] = application
    job["applications_count"] = sum(
        1 for a in store.applications.values()
        if a.get("job_id") == req.job_id and a.get("status") != "Withdrawn"
    )
    
    # Trigger notification to job owner/employer
    employer_id = job.get("employer_id")
    if employer_id:
        store.notifications[f"notif_{uuid.uuid4().hex[:8]}"] = {
            "id": f"notif_{uuid.uuid4().hex[:8]}",
            "user_id": employer_id,
            "actor_id": user_id,
            "title": f"New Application: {job['title']}",
            "message": f"{req.full_name} has just applied for '{job['title']}'.",
            "type": "application",
            "link": f"/dashboard?tab=applications",
            "is_read": False,
            "created_at": now
        }
        
    store.save_state()
    employer_email = store.users.get(employer_id, {}).get("email") if employer_id else None
    hm_emails = [
        job.get("hiring_manager_email"),
        job.get("contact_email"),
        employer_email,
    ]
    await send_application_emails(
        applicant_email=req.email,
        applicant_name=req.full_name,
        job_title=job["title"],
        company_name=job["company"],
        job_location=job.get("location", "USA"),
        employer_email=hm_emails,
        applicant_phone=req.phone,
        cover_letter=req.cover_letter,
    )
    return application

def _serialize_application_row(app_row: dict) -> dict:
    snap = app_row.get("resume_snapshot")
    slim_snap = slim_resume_snapshot(snap)
    if slim_snap is snap:
        return app_row
    copied = app_row.copy()
    copied["resume_snapshot"] = slim_snap
    return copied


@router.get("/my-applications", response_model=ApplicationListResponse)
async def get_my_applications(
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    user: dict = Depends(require_auth)
):
    user_id = user.get("sub")
    apps = [a for a in store.applications.values() if a["user_id"] == user_id]
    apps.sort(key=lambda x: x["created_at"], reverse=True)
    
    total = len(apps)
    total_pages = max(1, (total + limit - 1) // limit)
    start_idx = (page - 1) * limit
    
    return {
        "items": [_serialize_application_row(a) for a in apps[start_idx:start_idx + limit]],
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages
    }

@router.get("/received", response_model=ApplicationListResponse)
async def get_received_applications(
    status: Optional[str] = Query(None),
    job_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    user: dict = Depends(require_auth),
):
    """Return paginated applications received across all jobs posted by the logged-in user."""
    user_id = user.get("sub")
    my_job_ids = {jid for jid, j in store.jobs.items() if j.get("employer_id") == user_id}
    apps = [
        a for a in store.applications.values()
        if a.get("job_id") in my_job_ids
        and (not job_id or a.get("job_id") == job_id)
        and (not status or status.lower() == "all" or a.get("status") == status)
    ]
    apps.sort(key=lambda x: x["created_at"], reverse=True)
    paged, meta = paginate_items(apps, page, limit)
    return {"items": [_serialize_application_row(a) for a in paged], **meta}

@router.get("/job/{job_id}")
async def get_applications_for_job(
    job_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=50),
    user: dict = Depends(require_auth),
):
    job = store.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
        
    user_id = user.get("sub")
    role = user.get("role")
    
    if job.get("employer_id") != user_id and role not in ["admin", "super_admin"]:
        raise HTTPException(status_code=403, detail="Unauthorized to view applicants for this job")
        
    apps = [a for a in store.applications.values() if a["job_id"] == job_id]
    apps.sort(key=lambda x: x["created_at"], reverse=True)
    paged, meta = paginate_items(apps, page, limit)
    return {"items": [_serialize_application_row(a) for a in paged], **meta}

@router.patch("/{application_id}/status")
async def update_application_status(
    application_id: str,
    req: ApplicationStatusUpdate,
    user: dict = Depends(require_auth)
):
    app = store.applications.get(application_id)
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")
        
    job = store.jobs.get(app["job_id"])
    user_id = user.get("sub")
    role = user.get("role")
    
    if job and job.get("employer_id") != user_id and role not in ["admin", "super_admin"]:
        raise HTTPException(status_code=403, detail="Unauthorized to modify application status")

    app["status"] = req.status
    if req.employer_notes is not None:
        app["employer_notes"] = req.employer_notes
    now = datetime.now(timezone.utc)
    app["updated_at"] = now
    
    # Notify applicant
    store.notifications[f"notif_{uuid.uuid4().hex[:8]}"] = {
        "id": f"notif_{uuid.uuid4().hex[:8]}",
        "user_id": app["user_id"],
        "title": "Application Status Update",
        "message": f"Your application for '{app['job_title']}' has been updated to '{req.status}'.",
        "type": "status_update",
        "link": "/dashboard?tab=applications",
        "is_read": False,
        "created_at": now
    }

    store.save_state()
    await send_status_update_email(
        applicant_email=app.get("email", ""),
        applicant_name=app.get("full_name", "Candidate"),
        job_title=app.get("job_title", "Position"),
        new_status=req.status,
    )
    return app

@router.post("/{application_id}/withdraw")
async def withdraw_application(application_id: str, user: dict = Depends(require_auth)):
    app = store.applications.get(application_id)
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")
        
    user_id = user.get("sub")
    if app["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    app["status"] = "Withdrawn"
    app["updated_at"] = datetime.now(timezone.utc)
    job = store.jobs.get(app.get("job_id") or "")
    if job:
        job["applications_count"] = sum(
            1 for a in store.applications.values()
            if a.get("job_id") == app.get("job_id") and a.get("status") != "Withdrawn"
        )
    store.save_state()
    return {"message": "Application withdrawn successfully"}


class ForwardApplicationRequest(BaseModel):
    hiring_manager_email: EmailStr
    hiring_manager_name: str = "Hiring Manager"
    note: Optional[str] = None


@router.post("/{application_id}/forward")
async def forward_application_to_hiring_manager(
    application_id: str,
    req: ForwardApplicationRequest,
    user: dict = Depends(require_auth),
):
    """Forward a candidate's application & phone directly to the actual Hiring Manager."""
    app = store.applications.get(application_id)
    if not app:
        raise HTTPException(status_code=404, detail="Application not found")
    job = store.jobs.get(app.get("job_id") or "", {})
    uid = user.get("sub")
    role = user.get("role")
    if role not in ("admin", "super_admin") and job.get("employer_id") != uid:
        raise HTTPException(status_code=403, detail="Unauthorized to forward this application")

    res_snap = app.get("resume_snapshot") or {}
    summary = res_snap.get("professional_summary") or app.get("cover_letter") or "Applied on Desi Jobs"
    skills = ", ".join(res_snap.get("skills") or [])
    body = f"{summary}" + (f"\nSkills: {skills}" if skills else "")

    email_res = await send_forward_to_hiring_manager_email(
        to_email=str(req.hiring_manager_email),
        hiring_manager_name=req.hiring_manager_name,
        subject_title=f"{app.get('job_title', 'Job')} at {app.get('company_name', '')}",
        candidate_name=app.get("full_name") or "Candidate",
        candidate_email=app.get("email"),
        candidate_phone=app.get("phone"),
        message_body=body,
        admin_note=req.note,
    )
    forwarded_list = app.setdefault("forwarded_to", [])
    forwarded_list.append({
        "email": str(req.hiring_manager_email),
        "name": req.hiring_manager_name,
        "by": user.get("email"),
        "at": datetime.now(timezone.utc).isoformat(),
    })
    app["updated_at"] = datetime.now(timezone.utc)
    store.save_state()
    return {"ok": True, "email_sent": bool(email_res.get("sent")), "application": app}
