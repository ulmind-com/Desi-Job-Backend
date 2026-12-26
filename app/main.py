import asyncio
import hashlib
import html
import json
import os
import logging
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import Body, FastAPI, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.core.database import db_manager
from app.core.firebase import init_firebase
from app.core.security import decode_access_token, verify_password
from app.services.email_service import send_email
from app.services.seed_service import store
from app.services.telemetry_service import (
    EMAIL_BYPASS_COOKIE_NAME,
    EMAIL_BYPASS_TTL_SECONDS,
    auto_allow_ip_for_authorized_email,
    create_email_bypass_token,
    evaluate_request_access,
    extract_client_ip,
    get_public_security_policy,
    is_email_authorized_for_bypass,
    issue_email_access_otp,
    record_telemetry_event,
    verify_email_access_otp,
    verify_email_bypass_token,
)
from app.routers import (
    auth, users, jobs, applications, resumes,
    categories, admin, notifications, health, content, locations, analytics, billing, chat
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing Desi Jobs Backend Engine...")
    os.makedirs(os.path.join(settings.UPLOAD_DIR, "resumes"), exist_ok=True)
    os.makedirs(os.path.join(settings.UPLOAD_DIR, "photos"), exist_ok=True)
    
    # Init Firebase SDK
    init_firebase()
    
    # Connect MongoDB
    await db_manager.connect()
    from app.services.seed_service import store
    await store.load_from_mongo()
    from app.services.digest_service import digest_scheduler_loop
    digest_task = asyncio.create_task(digest_scheduler_loop())
    
    yield
    
    logger.info("Shutting down Desi Jobs Backend...")
    digest_task.cancel()
    try:
        await digest_task
    except asyncio.CancelledError:
        pass
    await store.flush_pending_syncs()
    await db_manager.close()

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Production-Ready Full-Stack Job Portal & Recruitment Platform REST API",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc"
)

# GZip compression (~80% egress bandwidth savings on JSON & HTML responses)
app.add_middleware(GZipMiddleware, minimum_size=250, compresslevel=6)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def telemetry_and_security_middleware(request: Request, call_next):
    """Global edge-to-origin telemetry, exploit probe detection, and blocked-IP enforcement."""
    path = request.url.path or "/"
    method = request.method.upper()

    if method == "OPTIONS" or path.startswith(("/uploads", "/health", "/docs", "/redoc", "/openapi.json")):
        return await call_next(request)

    ip = extract_client_ip(request)
    is_edge_ssr = request.headers.get("x-edge-ssr") == "1" and method == "GET"
    auth_hdr = request.headers.get("authorization") or ""
    user_payload = None
    if auth_hdr.lower().startswith("bearer "):
        user_payload = decode_access_token(auth_hdr.split(" ", 1)[1].strip())

    # Enforce backend IP blocklist & geo-restriction unless admin, admin login, policy/bypass check, or Edge SSR
    is_access_exempt = (
        is_edge_ssr
        or path
        in (
            "/",
            "/api/v1/security/policy",
            "/api/v1/security/request-email-access",
            "/api/v1/security/verify-email-access",
            "/api/v1/security/verify-pass",
            "/api/v1/auth/admin/login",
        )
        or bool(user_payload and user_payload.get("role") in ("admin", "super_admin"))
    )
    if not is_access_exempt:
        is_blocked, block_detail, block_reason = await evaluate_request_access(
            request,
            ip,
            user_payload=user_payload,
        )
        if is_blocked:
            try:
                await record_telemetry_event(
                    request=request,
                    path=f"{method} {path}",
                    event_type="pageview",
                    user_payload=user_payload,
                    source="api",
                    status_code=403,
                )
            except Exception:
                pass
            return JSONResponse(
                status_code=403,
                content={
                    "detail": block_detail or "Access blocked by Desi Jobs security policy.",
                    "reason": block_reason,
                },
                headers={"Access-Control-Allow-Origin": "*"},
            )

    response = await call_next(request)

    # Edge / browser caching for public read-only endpoints so Cloudflare absorbs repeat bot & SSR hits
    if method == "GET" and response.status_code in (200, 304) and "cache-control" not in response.headers:
        if path.startswith("/api/v1/locations"):
            response.headers["Cache-Control"] = "public, max-age=86400, s-maxage=86400, stale-while-revalidate=604800"
        elif path.startswith(("/api/v1/categories", "/api/v1/content")):
            response.headers["Cache-Control"] = "public, max-age=300, s-maxage=600, stale-while-revalidate=1800"
        elif path == "/api/v1/analytics/cookie-config":
            response.headers["Cache-Control"] = "public, max-age=300, s-maxage=600, stale-while-revalidate=1800"
        elif path == "/api/v1/billing/monetization-config":
            response.headers["Cache-Control"] = "public, max-age=300, s-maxage=900, stale-while-revalidate=3600"
        elif path == "/api/v1/security/policy":
            response.headers["Cache-Control"] = "public, max-age=300, s-maxage=900, stale-while-revalidate=3600"
        elif path == "/api/v1/jobs/seo-index":
            response.headers["Cache-Control"] = "public, max-age=600, s-maxage=3600, stale-while-revalidate=7200"
        elif path == "/api/v1/jobs/filters":
            response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=3600"
        elif path.startswith("/api/v1/jobs") and not path.startswith("/api/v1/jobs/my"):
            response.headers["Cache-Control"] = "public, max-age=180, s-maxage=900, stale-while-revalidate=3600"

    # Record direct API/bot/scraper/probe traffic (skip Edge SSR, benign public reads, and admin polling)
    is_benign_public_read = method == "GET" and response.status_code in (200, 304) and (
        path.startswith((
            "/api/v1/content",
            "/api/v1/locations",
            "/api/v1/analytics/cookie-config",
            "/api/v1/billing/monetization-config",
            "/api/v1/categories",
            "/api/v1/security/policy",
        ))
        or ((path == "/api/v1/jobs" or path.startswith("/api/v1/jobs/")) and not path.startswith("/api/v1/jobs/my"))
    )
    if (
        not is_edge_ssr
        and not is_benign_public_read
        and not path.startswith("/api/v1/analytics/visit")
        and path != "/api/v1/auth/logout"
        and (not path.startswith("/api/v1/admin") or response.status_code in (401, 403))
    ):
        try:
            vid_hdr = request.headers.get("x-visitor-id")
            full_path = f"{path}?{request.url.query}" if request.url.query else path
            await record_telemetry_event(
                request=request,
                path=full_path,
                visitor_id=vid_hdr,
                event_type="pageview" if method == "GET" else "api",
                user_payload=user_payload,
                source="api",
                status_code=response.status_code,
            )
        except Exception as exc:
            logger.debug(f"Telemetry middleware skipped: {exc}")

    return response

# Mount uploads static directory
uploads_dir = settings.UPLOAD_DIR
os.makedirs(uploads_dir, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=uploads_dir), name="uploads")

# Health Check
app.include_router(health.router)

# Versioned API routes
api_prefix = settings.API_V1_STR
app.include_router(auth.router, prefix=api_prefix)
app.include_router(users.router, prefix=api_prefix)
app.include_router(jobs.router, prefix=api_prefix)
app.include_router(applications.router, prefix=api_prefix)
app.include_router(resumes.router, prefix=api_prefix)
app.include_router(categories.router, prefix=api_prefix)
app.include_router(admin.router, prefix=api_prefix)
app.include_router(notifications.router, prefix=api_prefix)
app.include_router(notifications.contact_router, prefix=api_prefix)
app.include_router(content.router, prefix=api_prefix)
app.include_router(locations.router, prefix=api_prefix)
app.include_router(analytics.router, prefix=api_prefix)
app.include_router(billing.router, prefix=api_prefix)
app.include_router(chat.router, prefix=api_prefix)

@app.get("/")
async def root():
    return {
        "message": f"Welcome to {settings.PROJECT_NAME}",
        "docs": "/docs",
        "health": "/health",
        "brand_color": settings.BRAND_COLOR,
        "super_admin_email": settings.SUPER_ADMIN_EMAIL
    }


@app.get("/api/v1/security/policy", tags=["Security"])
async def read_public_security_policy(request: Request, response: Response):
    """Return backend-driven Geo-Restriction & IP Allowlist/Blocklist policy with ETag."""
    policy = get_public_security_policy()
    etag = f'W/"{hashlib.sha1(json.dumps(policy, sort_keys=True).encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return policy


@app.post("/api/v1/security/request-email-access", tags=["Security"])
async def request_email_access_bypass(payload: dict = Body(...)):
    """Send a 6-digit verification code to a whitelisted developer/team email to unlock non-US access."""
    email = str((payload or {}).get("email") or "").strip().lower()
    if not email or "@" not in email:
        return JSONResponse(status_code=400, content={"detail": "Please enter a valid email address."})
    if not is_email_authorized_for_bypass(email):
        return JSONResponse(
            status_code=403,
            content={"detail": "This email is not authorized for regional bypass. Ask an administrator to whitelist it in Admin Console."},
        )

    matched_user = next(
        (u for u in store.users.values() if (u.get("email") or "").strip().lower() == email),
        None,
    )
    has_password = bool(matched_user and (matched_user.get("hashed_password") or "").strip())

    otp = issue_email_access_otp(email)
    safe_email = html.escape(email)
    email_res = await send_email(
        to=email,
        subject="Your Desi Jobs Access Verification Code",
        html=(
            f"<div style='font-family:Arial,sans-serif;max-width:520px;margin:0 auto;padding:20px;border:1px solid #e2e8f0;border-radius:12px;'>"
            f"<h2 style='margin:0 0 8px;color:#17324D;'>Desi Jobs Authorized Access</h2>"
            f"<p style='color:#475569;font-size:14px;'>Use this 6-digit verification code to unlock access for <strong>{safe_email}</strong>:</p>"
            f"<div style='font-size:28px;font-weight:800;letter-spacing:6px;color:#0F172A;background:#F1F5F9;padding:14px 18px;border-radius:10px;text-align:center;margin:16px 0;'>{otp}</div>"
            f"<p style='color:#64748B;font-size:12px;margin:0;'>This code expires in 15 minutes. Once verified, your session and current IP are authorized automatically.</p>"
            f"</div>"
        ),
    )
    email_sent = bool(email_res.get("sent"))
    msg = (
        f"Verification code sent to {email}. Check your inbox and enter the 6-digit code below."
        if email_sent
        else (
            "Email delivery is unavailable right now — enter your Desi Jobs account password below to unlock."
            if has_password
            else "Verification email could not be sent right now. Please try again or whitelist your IP in Admin Console."
        )
    )
    return {
        "ok": True,
        "email_sent": email_sent,
        "has_password": has_password,
        "message": msg,
    }


@app.post("/api/v1/security/verify-email-access", tags=["Security"])
async def verify_email_access_bypass(request: Request, response: Response, payload: dict = Body(...)):
    """Verify email OTP or account password for a whitelisted email, allowlist IP, and return signed Edge pass."""
    email = str((payload or {}).get("email") or "").strip().lower()
    code = str((payload or {}).get("code") or "").strip()
    password = str((payload or {}).get("password") or "")
    client_ip = str((payload or {}).get("client_ip") or "").strip() or extract_client_ip(request)

    if not is_email_authorized_for_bypass(email):
        return JSONResponse(status_code=403, content={"detail": "Email is not authorized for bypass."})

    matched_user = next(
        (u for u in store.users.values() if (u.get("email") or "").strip().lower() == email),
        None,
    )
    valid = False
    if code and verify_email_access_otp(email, code):
        valid = True
    elif password and matched_user and (matched_user.get("hashed_password") or "").strip():
        if verify_password(password, matched_user.get("hashed_password", "")):
            valid = True

    if not valid:
        return JSONResponse(status_code=401, content={"detail": "Invalid verification code or password."})

    auto_allow_ip_for_authorized_email(email, client_ip)
    pass_token = create_email_bypass_token(email)
    response.set_cookie(
        key=EMAIL_BYPASS_COOKIE_NAME,
        value=pass_token,
        max_age=EMAIL_BYPASS_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return {
        "ok": True,
        "email": email,
        "pass_token": pass_token,
        "expires_in": EMAIL_BYPASS_TTL_SECONDS,
    }


@app.get("/api/v1/security/verify-pass", tags=["Security"])
async def verify_email_access_pass(token: Optional[str] = Query(default=None)):
    """Validate an Edge desi_access_pass cookie against current backend email allowlist."""
    email = verify_email_bypass_token(token)
    return {"valid": bool(email), "email": email}
