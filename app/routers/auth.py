import uuid
from datetime import datetime, timezone
from typing import Optional
from fastapi import APIRouter, HTTPException, status, Depends, Request
from pydantic import BaseModel
from app.schemas.auth import (
    RegisterRequest, LoginRequest, FirebaseVerifyRequest, SwitchRoleRequest,
    TokenResponse, VerifyTokenResponse, AdminChangePasswordRequest, AdminLoginRequest
)
from app.core.security import (
    get_password_hash, verify_password, create_access_token,
    get_current_user_payload, get_optional_user_payload, require_admin
)
from app.core.firebase import verify_firebase_id_token
from app.core.validators import (
    is_valid_full_name,
    is_valid_location,
    is_valid_phone,
    normalize_full_name,
    normalize_location,
    validate_full_name,
    validate_location,
    validate_phone,
)
from app.core.config import settings
from app.services.seed_service import store
from app.services.digest_service import ensure_user_subscriptions
from app.services.semantic_search import normalize_skills_list
from app.services.email_service import send_welcome_email
from app.routers.locations import resolve_us_location_from_request
from app.routers.content import get_cms_section
from app.services.telemetry_service import (
    auto_allow_ip_for_authorized_email,
    create_user_session,
    extract_client_ip,
    record_failed_auth,
    terminate_client_session,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])

def _stamp_user_ip(user: dict, request: Request, is_registration: bool = False) -> None:
    """Capture registration and latest login IP/country on the user account for Admin visibility & per-user IP restriction."""
    ip = extract_client_ip(request)
    if not ip or ip == "unknown":
        return
    cc = (request.headers.get("cf-ipcountry") or "").strip().upper()
    if cc in ("XX", "T1", "LOCAL"):
        cc = ""
    if not cc:
        cc = str((store.ip_geo_cache.get(ip) or {}).get("country_code") or "").strip().upper()
    if is_registration or not (user.get("registration_ip") or "").strip():
        user["registration_ip"] = ip
        if cc:
            user["registration_country"] = cc
    user["last_ip"] = ip
    if cc:
        user["last_ip_country"] = cc


def _split_names(full_name: Optional[str], first_name: Optional[str] = None, last_name: Optional[str] = None) -> tuple[str, str, str]:
    fn = (first_name or "").strip()
    ln = (last_name or "").strip()
    full = (full_name or "").strip() or f"{fn} {ln}".strip()
    parts = full.split(" ", 1) if full else [""]
    return (
        full,
        fn or (parts[0] if parts else ""),
        ln or (parts[1] if len(parts) > 1 else ""),
    )


def _user_auth_payload(user: dict) -> dict:
    full, fn, ln = _split_names(user.get("name"), user.get("first_name"), user.get("last_name"))
    active_role = user.get("role") or "job_seeker"
    raw_roles = list(user.get("roles") or [])
    if active_role not in raw_roles:
        raw_roles.append(active_role)
    return {
        "id": user["id"],
        "name": full,
        "first_name": fn,
        "last_name": ln,
        "email": user["email"],
        "role": active_role,
        "roles": raw_roles,
        "avatar_url": user.get("avatar_url"),
        "avatar_frame": user.get("avatar_frame"),
        "social_links": user.get("social_links") or {},
        "banner_url": user.get("banner_url"),
        "pronouns": user.get("pronouns"),
        "open_to_work": user.get("open_to_work", True),
        "work_preferences": user.get("work_preferences") or [],
        "current_company": user.get("current_company"),
        "education_label": user.get("education_label"),
        "languages": user.get("languages") or ["English"],
        "headline": user.get("headline"),
        "about": user.get("about"),
        "skills": user.get("skills") or [],
        "is_verified": bool(user.get("is_verified", False)),
        "phone": user.get("phone"),
        "location": user.get("location"),
        "preferred_location": user.get("preferred_location"),
        "email_subscriptions": ensure_user_subscriptions(user) if user.get("role") not in ("admin", "super_admin") else None,
        "created_at": user.get("created_at"),
        "updated_at": user.get("updated_at"),
    }


@router.post("/register", response_model=TokenResponse)
async def register(req: RegisterRequest, request: Request):
    # Check if user already exists
    for u in store.users.values():
        if u["email"].lower() == req.email.lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An account with this email already exists"
            )
            
    now = datetime.now(timezone.utc)
    resolved_role = req.role if req.role in ["job_seeker", "employer"] else "job_seeker"
    preferred_location: Optional[str] = req.preferred_location
    if resolved_role == "job_seeker":
        if not is_valid_location(preferred_location):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Required Work Location is mandatory for candidates.",
            )
        preferred_location = validate_location(preferred_location)

    user_id = f"user_{uuid.uuid4().hex[:12]}"
    full_name, first_name, last_name = _split_names(req.name, req.first_name, req.last_name)
    initial_skills = normalize_skills_list(req.skills, limit=25)
    new_user = {
        "id": user_id,
        "name": full_name,
        "first_name": first_name,
        "last_name": last_name,
        "email": req.email.lower(),
        "phone": req.phone,
        "hashed_password": get_password_hash(req.password),
        "role": resolved_role,
        "roles": [resolved_role],
        "avatar_url": None,
        "location": req.location,
        "preferred_location": preferred_location,
        "headline": "Job Seeker" if resolved_role == "job_seeker" else "Hiring Manager",
        "about": "",
        "skills": initial_skills,
        "social_links": {},
        "is_active": True,
        "is_verified": False,
        "created_at": now,
        "updated_at": now
    }
    _stamp_user_ip(new_user, request, is_registration=True)
    ensure_user_subscriptions(new_user)
    store.users[user_id] = new_user
    store.save_state()
    send_welcome_email(new_user["email"], new_user["name"], new_user["role"])

    sid = create_user_session(new_user, request=request)
    token = create_access_token({"sub": user_id, "email": new_user["email"], "role": new_user["role"], "name": new_user["name"], "sid": sid})
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _user_auth_payload(new_user),
    }

def _role_display_label(auth_cfg: dict, role_val: str) -> str:
    for item in (auth_cfg.get("roles") or []):
        if isinstance(item, dict) and item.get("value") == role_val and item.get("title"):
            return str(item["title"])
    if role_val == "employer":
        return "Hiring (Employer)"
    if role_val == "job_seeker":
        return "Job Seeker"
    return role_val


def _apply_or_validate_login_role(auth_cfg: dict, user: dict, selected_role: Optional[str]) -> None:
    """Enforce role selection popup on login; allow seamless dual-role activation or optional strict mismatch."""
    actual_role = (user.get("role") or "job_seeker").strip()
    if actual_role in ("admin", "super_admin"):
        return

    restrict_strictly = bool(auth_cfg.get("restrict_login_by_selected_role", False))
    ask_popup = bool(auth_cfg.get("ask_role_popup_on_login", True)) or bool(
        auth_cfg.get("force_role_popup_on_login", True)
    )
    allow_dual_switch = bool(auth_cfg.get("allow_dual_role_switch_on_login", True)) or bool(
        auth_cfg.get("allow_dual_role_mode", True)
    )

    clean_selected = (selected_role or "").strip()
    if (restrict_strictly or ask_popup) and clean_selected not in ("job_seeker", "employer"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "ROLE_REQUIRED",
                "message": auth_cfg.get("role_required_error")
                or "Please select whether you are logging in as a Job Seeker or Hiring Employer.",
            },
        )

    if clean_selected in ("job_seeker", "employer") and clean_selected != actual_role:
        if restrict_strictly and not allow_dual_switch:
            actual_lbl = _role_display_label(auth_cfg, actual_role)
            selected_lbl = _role_display_label(auth_cfg, clean_selected)
            tpl = str(
                auth_cfg.get("role_mismatch_error_template")
                or "This account is registered as {actual_role}, not {selected_role}. Please log in under {actual_role}."
            )
            msg = tpl.replace("{actual_role}", actual_lbl).replace("{selected_role}", selected_lbl)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "ROLE_MISMATCH",
                    "actual_role": actual_role,
                    "selected_role": clean_selected,
                    "message": msg,
                },
            )
        if allow_dual_switch:
            roles_list = list(user.get("roles") or [actual_role])
            for r in (actual_role, clean_selected):
                if r not in roles_list:
                    roles_list.append(r)
            user["roles"] = roles_list
            user["role"] = clean_selected
            if not (user.get("headline") or "").strip() or user.get("headline") in ("Job Seeker", "Hiring Manager"):
                user["headline"] = "Hiring Manager" if clean_selected == "employer" else "Job Seeker"
            user["updated_at"] = datetime.now(timezone.utc)
            store.save_state(immediate=False, scope="core")


@router.post("/login", response_model=TokenResponse)
async def login(req: LoginRequest, request: Request):
    user = None
    for u in store.users.values():
        if u["email"].lower() == req.email.lower():
            user = u
            break

    if not user or not verify_password(req.password, user.get("hashed_password", "")):
        record_failed_auth(extract_client_ip(request))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )

    if not user.get("is_active", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is suspended. Please contact administrator."
        )

    auth_cfg = await get_cms_section("auth_signup")
    _apply_or_validate_login_role(auth_cfg, user, req.role)
    _stamp_user_ip(user, request, is_registration=False)
    auto_allow_ip_for_authorized_email(user.get("email"), extract_client_ip(request))
    store.save_state(immediate=False, scope="core")

    sid = create_user_session(user, request=request)
    token = create_access_token({"sub": user["id"], "email": user["email"], "role": user["role"], "name": user["name"], "sid": sid})
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _user_auth_payload(user),
    }

def _profile_completion_payload(
    *,
    email: str,
    suggested_name: str,
    suggested_location: str = "",
    suggested_preferred_location: str = "",
    avatar_url: Optional[str],
    role: str,
    is_new_user: bool,
    message: str,
    require_phone: bool = True,
) -> dict:
    missing_fields = []
    if role not in ("job_seeker", "employer"):
        missing_fields.append("role")
    if not is_valid_full_name(suggested_name):
        missing_fields.append("name")
    if require_phone:
        missing_fields.append("phone")
    if is_new_user and not is_valid_location(suggested_location):
        missing_fields.append("location")
    if is_new_user and role == "job_seeker" and not is_valid_location(suggested_preferred_location):
        missing_fields.append("preferred_location")
    return {
        "access_token": None,
        "token_type": "bearer",
        "user": None,
        "requires_profile_completion": True,
        "missing_fields": missing_fields,
        "prefill": {
            "name": suggested_name,
            "location": suggested_location,
            "preferred_location": suggested_preferred_location,
            "email": email,
            "avatar_url": avatar_url,
            "role": role,
            "is_new_user": is_new_user,
        },
        "message": message,
    }


@router.post("/verify", response_model=VerifyTokenResponse)
async def verify_token(req: FirebaseVerifyRequest, request: Request):
    """
    Verify Firebase token or ID token, require valid Full Name & Phone Number
    before auto-provisioning or issuing an API access token, and return token.
    """
    claims = await verify_firebase_id_token(req.id_token)
    email = claims.get("email") if claims else req.email
    if not email:
        raise HTTPException(status_code=400, detail="Unable to retrieve valid email from authentication token")

    email = str(email).lower()
    user = None
    for u in store.users.values():
        if u["email"].lower() == email:
            user = u
            break

    if user and not user.get("is_active", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is suspended. Please contact administrator."
        )

    now = datetime.now(timezone.utc)
    auth_cfg = await get_cms_section("auth_signup")
    require_explicit_role = bool(auth_cfg.get("require_explicit_role_selection", True))
    explicit_role = req.role if req.role in ["job_seeker", "employer"] else ""
    fallback_avatar = req.avatar_url or (claims.get("picture") if claims else None)

    if user:
        existing_name_ok = is_valid_full_name(user.get("name"))
        existing_phone_ok = is_valid_phone(user.get("phone"))
        if not (existing_name_ok and existing_phone_ok):
            if req.phone is None:
                suggested_name = (
                    user.get("name")
                    if existing_name_ok
                    else normalize_full_name(req.name or (claims.get("name") if claims else ""))
                )
                suggested_location = normalize_location(req.location or user.get("location") or "")
                if not is_valid_location(suggested_location):
                    detected = await resolve_us_location_from_request(request)
                    if detected.get("detected") and detected.get("formatted"):
                        suggested_location = detected["formatted"]
                return _profile_completion_payload(
                    email=email,
                    suggested_name=suggested_name,
                    suggested_location=suggested_location,
                    suggested_preferred_location=normalize_location(req.preferred_location or user.get("preferred_location") or ""),
                    avatar_url=user.get("avatar_url") or fallback_avatar,
                    role=explicit_role or ("" if auth_cfg.get("ask_role_popup_on_login", True) else user.get("role") or ""),
                    is_new_user=False,
                    message="Select your account role and complete your Name and Phone Number to continue.",
                )

            candidate_name = req.name if req.name is not None else (
                user.get("name") if existing_name_ok else (claims.get("name") if claims else "")
            )
            try:
                validated_name = validate_full_name(candidate_name)
                validated_phone = validate_phone(req.phone)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

            _apply_or_validate_login_role(auth_cfg, user, explicit_role)

            user["name"] = validated_name
            user["phone"] = validated_phone
            if req.location is not None and is_valid_location(req.location):
                user["location"] = validate_location(req.location)
            if req.preferred_location is not None and is_valid_location(req.preferred_location):
                user["preferred_location"] = validate_location(req.preferred_location)
            if req.skills:
                user["skills"] = normalize_skills_list([*(user.get("skills") or []), *req.skills], limit=25)
            if not user.get("avatar_url") and fallback_avatar:
                user["avatar_url"] = fallback_avatar
            user["updated_at"] = now
            store.save_state()
        else:
            actual_role = (user.get("role") or "job_seeker").strip()
            force_popup = bool(auth_cfg.get("ask_role_popup_on_login", True)) or bool(
                auth_cfg.get("force_role_popup_on_login", True)
            )
            if (
                actual_role not in ("admin", "super_admin")
                and not explicit_role
                and force_popup
            ):
                return _profile_completion_payload(
                    email=email,
                    suggested_name=str(user.get("name") or ""),
                    suggested_location=str(user.get("location") or ""),
                    suggested_preferred_location=str(user.get("preferred_location") or ""),
                    avatar_url=user.get("avatar_url") or fallback_avatar,
                    role="",
                    is_new_user=False,
                    require_phone=False,
                    message=auth_cfg.get("role_popup_login_subtitle")
                    or "Please select whether you want to log in as an Employee (Job Seeker) or Employer (Hiring) to continue.",
                )
            _apply_or_validate_login_role(auth_cfg, user, explicit_role)
    else:
        missing_role = require_explicit_role and not explicit_role
        preview_role = explicit_role or ("" if require_explicit_role else "job_seeker")
        needs_preferred = preview_role == "job_seeker" and not is_valid_location(req.preferred_location)
        if missing_role or req.phone is None or req.location is None or needs_preferred:
            suggested_name = normalize_full_name(req.name or (claims.get("name") if claims else ""))
            suggested_location = normalize_location(req.location or "") if is_valid_location(req.location) else ""
            if not suggested_location:
                detected = await resolve_us_location_from_request(request)
                if detected.get("detected") and detected.get("formatted"):
                    suggested_location = detected["formatted"]
            suggested_pref = normalize_location(req.preferred_location or "") if is_valid_location(req.preferred_location) else ""
            return _profile_completion_payload(
                email=email,
                suggested_name=suggested_name,
                suggested_location=suggested_location,
                suggested_preferred_location=suggested_pref,
                avatar_url=fallback_avatar,
                role=preview_role,
                is_new_user=True,
                message=(
                    auth_cfg.get("role_required_error")
                    or "Please select whether you are a Job Seeker or Hiring Employer and complete your details."
                ),
            )

        resolved_role = explicit_role or "job_seeker"

        candidate_name = req.name if req.name is not None else (
            claims.get("name") if claims else ""
        )
        try:
            validated_name = validate_full_name(candidate_name)
            validated_phone = validate_phone(req.phone)
            validated_location = validate_location(req.location)
            validated_preferred_location = (
                validate_location(req.preferred_location)
                if resolved_role == "job_seeker" or is_valid_location(req.preferred_location)
                else None
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

        user_id = f"user_{uuid.uuid4().hex[:12]}"
        full_n, first_n, last_n = _split_names(validated_name, req.first_name, req.last_name)
        initial_skills = normalize_skills_list(req.skills, limit=25)
        user = {
            "id": user_id,
            "name": full_n,
            "first_name": first_n,
            "last_name": last_n,
            "email": email,
            "phone": validated_phone,
            "hashed_password": "",
            "role": resolved_role,
            "roles": [resolved_role],
            "avatar_url": fallback_avatar,
            "location": validated_location,
            "preferred_location": validated_preferred_location,
            "headline": "Job Seeker" if resolved_role == "job_seeker" else "Hiring Manager",
            "about": "",
            "skills": initial_skills,
            "social_links": {},
            "is_active": True,
            "is_verified": True,
            "created_at": now,
            "updated_at": now
        }
        _stamp_user_ip(user, request, is_registration=True)
        ensure_user_subscriptions(user)
        store.users[user_id] = user
        store.save_state()
        send_welcome_email(user["email"], user["name"], user["role"])

    _stamp_user_ip(user, request, is_registration=False)
    auto_allow_ip_for_authorized_email(user.get("email"), extract_client_ip(request))
    sid = create_user_session(user, request=request)
    token = create_access_token({"sub": user["id"], "email": user["email"], "role": user["role"], "name": user["name"], "sid": sid})
    return {
        "access_token": token,
        "token_type": "bearer",
        "requires_profile_completion": False,
        "missing_fields": [],
        "user": _user_auth_payload(user),
    }

@router.get("/me")
async def get_current_user_profile(payload: dict = Depends(get_current_user_payload)):
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User account not found")
    safe_user = user.copy()
    safe_user.pop("hashed_password", None)
    return safe_user


@router.post("/switch-role", response_model=TokenResponse)
async def switch_account_role(
    req: SwitchRoleRequest,
    request: Request,
    payload: dict = Depends(get_current_user_payload),
):
    """Allow an authenticated non-admin user to explicitly switch between job_seeker and employer."""
    user_id = payload.get("sub")
    user = store.users.get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User account not found")
    if user.get("role") in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="Admin role cannot be switched via this endpoint")

    old_role = user.get("role") or "job_seeker"
    roles_list = list(user.get("roles") or [old_role])
    for r in (old_role, req.role):
        if r not in roles_list:
            roles_list.append(r)
    user["roles"] = roles_list
    user["role"] = req.role
    if not (user.get("headline") or "").strip() or user.get("headline") in ("Job Seeker", "Hiring Manager"):
        user["headline"] = "Hiring Manager" if req.role == "employer" else "Job Seeker"
    user["updated_at"] = datetime.now(timezone.utc)
    if old_role != req.role:
        store.audit_logs.append({
            "id": f"role_{uuid.uuid4().hex[:8]}",
            "admin_email": user.get("email"),
            "action": "USER_ROLE_SWITCHED",
            "resource_type": "USER",
            "resource_id": user_id,
            "details": f"User switched account role from {old_role} to {req.role}",
            "timestamp": user["updated_at"],
        })
    store.save_state(immediate=True, scope="core")
    sid = payload.get("sid") or create_user_session(user, request=request)
    token = create_access_token({
        "sub": user["id"],
        "email": user["email"],
        "role": user["role"],
        "name": user["name"],
        "sid": sid,
    })
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": _user_auth_payload(user),
    }

@router.post("/admin/login", response_model=TokenResponse)
async def admin_login(req: AdminLoginRequest, request: Request):
    """
    Special Super Admin Authentication.
    """
    admin_user = None
    for u in store.users.values():
        if u["email"].lower() == req.email.lower() and u.get("role") in ["admin", "super_admin"]:
            admin_user = u
            break

    if not admin_user or not verify_password(req.password, admin_user.get("hashed_password", "")):
        record_failed_auth(extract_client_ip(request))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Super Admin credentials"
        )

    sid = create_user_session(admin_user, request=request)
    token = create_access_token({
        "sub": admin_user["id"],
        "email": admin_user["email"],
        "role": "admin",
        "name": admin_user["name"],
        "sid": sid,
    })
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": admin_user["id"],
            "name": admin_user["name"],
            "email": admin_user["email"],
            "role": "admin",
            "avatar_url": admin_user.get("avatar_url")
        }
    }

@router.post("/admin/change-password")
async def change_admin_password(
    req: AdminChangePasswordRequest,
    admin_payload: dict = Depends(require_admin)
):
    """
    Allows the Super Admin to safely change their login password.
    """
    admin_id = admin_payload.get("sub")
    admin_user = store.users.get(admin_id)
    if not admin_user:
        raise HTTPException(status_code=404, detail="Admin account not found")

    if not verify_password(req.current_password, admin_user.get("hashed_password", "")):
        raise HTTPException(status_code=400, detail="Current password entered is incorrect")

    admin_user["hashed_password"] = get_password_hash(req.new_password)
    admin_user["updated_at"] = datetime.now(timezone.utc)
    
    # Log the action in Audit Logs
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_user["email"],
        "action": "ADMIN_PASSWORD_CHANGED",
        "resource_type": "SECURITY",
        "resource_id": admin_id,
        "details": "Super Admin successfully updated their master password.",
        "timestamp": datetime.now(timezone.utc)
    })
    store.save_state()

    return {"message": "Admin password successfully updated. Please use your new password on subsequent logins."}


class LogoutRequest(BaseModel):
    reason: str = "user_logout"
    visitor_id: Optional[str] = None


@router.post("/logout")
async def logout_session(
    request: Request,
    req: LogoutRequest = LogoutRequest(),
    payload: Optional[dict] = Depends(get_optional_user_payload),
):
    """Explicitly terminate current server-side session & clear LIVE presence immediately."""
    visitor_id = (req.visitor_id or request.headers.get("x-visitor-id") or "").strip() or None
    terminate_client_session(
        session_id=payload.get("sid") if payload else None,
        user_id=payload.get("sub") if payload else None,
        visitor_id=visitor_id,
        ip=extract_client_ip(request),
        reason=req.reason or "user_logout",
        terminated_by="client",
    )
    auth_cfg = await get_cms_section("auth_signup")
    raw_redirect = str(auth_cfg.get("logout_redirect_path") or "").strip()
    return {
        "ok": True,
        "auto_refresh_on_logout": bool(auth_cfg.get("auto_refresh_on_logout", True)),
        "logout_redirect_path": raw_redirect or "/login",
        "require_auth_for_public_profile": bool(auth_cfg.get("require_auth_for_public_profile", True)),
        "strip_protected_params_on_logout": bool(auth_cfg.get("strip_protected_params_on_logout", True)),
        "protected_routes": auth_cfg.get("protected_routes_on_logout")
        or ["/dashboard", "/post-job", "/profile", "/resume-builder"],
    }
