import asyncio
import hashlib
import html
import json
import os
import logging
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import Body, FastAPI, Header, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders

from app.core.cache_gateway import gateway_cache, match_cache_policy, rate_limiter
from app.core.config import settings
from app.core.database import db_manager
from app.core.firebase import init_firebase
from app.core.http_client import close_http_client
from app.core.security import decode_access_token, verify_password
from app.services.email_service import send_email
from app.services.seed_service import store
from app.services.telemetry_service import (
    EMAIL_BYPASS_COOKIE_NAME,
    EMAIL_BYPASS_TTL_SECONDS,
    auto_allow_ip_for_authorized_email,
    check_ip_access,
    create_email_bypass_token,
    evaluate_request_access,
    extract_client_ip,
    get_public_security_policy,
    is_email_authorized_for_bypass,
    issue_email_access_otp,
    record_edge_block_event,
    record_telemetry_event,
    should_throttle_blocked_telemetry,
    verify_email_access_otp,
    verify_email_bypass_token,
)
from app.routers import (
    auth, users, jobs, applications, resumes,
    categories, admin, admin_db, notifications, health, content, locations, analytics, billing, chat, wallet, network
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
    await categories.sync_store_categories_to_cms()
    from app.services.digest_service import digest_scheduler_loop
    digest_task = asyncio.create_task(digest_scheduler_loop()) if settings.ENABLE_DIGEST_SCHEDULER else None
    
    yield
    
    logger.info("Shutting down Desi Jobs Backend...")
    if digest_task is not None:
        digest_task.cancel()
        try:
            await digest_task
        except asyncio.CancelledError:
            pass
    await store.flush_pending_syncs()
    await close_http_client()
    await db_manager.close()

_is_prod = str(settings.ENVIRONMENT or "").strip().lower() == "production"

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Production-Ready Full-Stack Job Portal & Recruitment Platform REST API",
    lifespan=lifespan,
    docs_url=None if _is_prod else "/docs",
    redoc_url=None if _is_prod else "/redoc",
    openapi_url=None if _is_prod else "/openapi.json",
)

gateway_cache.max_entries = max(32, int(settings.GATEWAY_CACHE_MAX_ENTRIES or 256))
rate_limiter.public_get_per_min = max(10, int(settings.RATE_LIMIT_PUBLIC_GET_PER_MIN or 120))
rate_limiter.auth_per_min = max(5, int(settings.RATE_LIMIT_AUTH_PER_MIN or 25))
rate_limiter.write_per_min = max(10, int(settings.RATE_LIMIT_WRITE_PER_MIN or 50))


# Register API Gateway middleware BEFORE GZip and CORS so execution order is:
# CORS -> GZip -> [1. Cache/ETag -> 2. Rate Limiter -> 3. Security & Route Gateway]
@app.middleware("http")
async def telemetry_and_security_middleware(request: Request, call_next):
    """3-Layer API Gateway: Response Cache/304 -> Sliding-Window Rate Limiter -> Security & Router."""
    path = request.url.path or "/"
    method = request.method.upper()

    if method == "OPTIONS" or path.startswith(("/uploads", "/health")) or (not _is_prod and path.startswith(("/docs", "/redoc", "/openapi.json"))):
        return await call_next(request)

    ip = extract_client_ip(request)
    is_edge_ssr = request.headers.get("x-edge-ssr") == "1" and method == "GET"
    auth_hdr = request.headers.get("authorization") or ""
    user_payload = None
    if auth_hdr.lower().startswith("bearer "):
        user_payload = decode_access_token(auth_hdr.split(" ", 1)[1].strip())

    # 3rd-Layer Security Gate Pre-Check (blocks banned/geo/bot/proxy IPs BEFORE touching cache or app CPU)
    is_access_exempt = (
        is_edge_ssr
        or path
        in (
            "/",
            "/api/v1/security/policy",
            "/api/v1/security/check-ip",
            "/api/v1/security/report-edge-block",
            "/api/v1/security/request-email-access",
            "/api/v1/security/verify-email-access",
            "/api/v1/security/verify-pass",
            "/api/v1/auth/admin/login",
            "/api/v1/digest/cron-tick",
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
            if not should_throttle_blocked_telemetry(ip, window_seconds=60.0):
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
            )

    # Layer 1: Response Cache + ETag 304 Fast-Path (user-agnostic public GET routes)
    # Bypass shared cache on /api/v1/jobs when authenticated so skill-personalized jobs never leak across users.
    is_personalized_jobs_req = bool(auth_hdr and path.rstrip("/") == "/api/v1/jobs")
    cache_policy = (
        match_cache_policy(method, path)
        if (settings.GATEWAY_CACHE_ENABLED and not is_personalized_jobs_req)
        else None
    )
    effective_cc = (
        "private, max-age=60, must-revalidate"
        if (cache_policy is not None and auth_hdr)
        else (cache_policy.cache_control if cache_policy is not None else "")
    )
    cache_key = f"{path}?{request.url.query}" if request.url.query else path
    if cache_policy is not None:
        cached = gateway_cache.get(cache_key)
        if cached is not None:
            cached_body, cached_etag, _ = cached
            inm = (request.headers.get("if-none-match") or "").strip()
            cached_bare = cached_etag[2:].strip() if cached_etag.startswith("W/") else cached_etag
            inm_tokens = [t.strip() for t in inm.split(",") if t.strip()] if inm else []
            etag_matched = any(
                tok == "*"
                or tok == cached_etag
                or (tok[2:].strip() if tok.startswith("W/") else tok) == cached_bare
                for tok in inm_tokens
            )
            if etag_matched:
                gateway_cache.hits_304 += 1
                return Response(
                    status_code=304,
                    headers={
                        "ETag": cached_etag,
                        "Cache-Control": effective_cc,
                        "X-Gateway-Cache": "HIT-304",
                        "X-Gateway-Pipeline": "cache->ratelimit->gateway",
                    },
                )
            gateway_cache.hits += 1
            return Response(
                content=cached_body,
                status_code=200,
                media_type="application/json",
                headers={
                    "ETag": cached_etag,
                    "Cache-Control": effective_cc,
                    "X-Gateway-Cache": "HIT",
                    "X-Gateway-Pipeline": "cache->ratelimit->gateway",
                },
            )
        gateway_cache.misses += 1

    # Layer 2: Sliding-Window Rate Limiter (skips privileged Admin / whitelisted / Edge SSR)
    is_privileged = bool(
        is_edge_ssr
        or (user_payload and user_payload.get("role") in ("admin", "super_admin"))
        or is_email_authorized_for_bypass(user_payload.get("email") if user_payload else None)
    )
    rl_headers: dict[str, str] = {}
    if settings.RATE_LIMIT_ENABLED and not is_privileged:
        allowed, rl_limit, rl_remaining, retry_after = rate_limiter.check(ip, method, path)
        rl_headers = {
            "X-RateLimit-Limit": str(rl_limit),
            "X-RateLimit-Remaining": str(rl_remaining),
        }
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please wait a moment and try again."},
                headers={
                    **rl_headers,
                    "Retry-After": str(retry_after),
                    "X-Gateway-Pipeline": "cache->ratelimit->gateway",
                },
            )

    # Layer 3: Forward to Route Handler
    response = await call_next(request)

    if cache_policy is not None and "cache-control" not in response.headers and response.status_code in (200, 304):
        response.headers["Cache-Control"] = effective_cc

    # Populate Layer-1 Response Cache for cacheable JSON 200 GET responses
    if (
        cache_policy is not None
        and response.status_code == 200
        and "json" in (response.headers.get("content-type") or "").lower()
    ):
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        body_bytes = b"".join(chunks)
        etag_hdr = gateway_cache.put(
            cache_key=cache_key,
            body=body_bytes,
            ttl_seconds=cache_policy.ttl_seconds,
            cache_control=cache_policy.cache_control,
            etag=response.headers.get("etag"),
        )
        headers_obj = MutableHeaders(headers=dict(response.headers))
        if "content-length" in headers_obj:
            del headers_obj["content-length"]
        headers_obj["etag"] = etag_hdr
        headers_obj["cache-control"] = effective_cc
        headers_obj["x-gateway-cache"] = "MISS"
        headers_obj["x-gateway-pipeline"] = "cache->ratelimit->gateway"
        for k, v in rl_headers.items():
            headers_obj[k] = v
        response = Response(
            content=body_bytes,
            status_code=200,
            headers=dict(headers_obj),
            media_type=response.media_type or "application/json",
        )
    else:
        response.headers.setdefault("X-Gateway-Cache", "BYPASS")
        response.headers.setdefault("X-Gateway-Pipeline", "cache->ratelimit->gateway")
        for k, v in rl_headers.items():
            response.headers[k] = v

    # Record direct API/bot/scraper/probe traffic (skip Edge SSR, benign public/client reads, and admin polling; VisitTracker covers frontend telemetry)
    is_benign_public_read = method == "GET" and response.status_code in (200, 304) and (
        path.startswith((
            "/api/v1/content",
            "/api/v1/locations",
            "/api/v1/analytics/cookie-config",
            "/api/v1/billing/monetization-config",
            "/api/v1/billing/quota",
            "/api/v1/categories",
            "/api/v1/security/policy",
            "/api/v1/auth/me",
            "/api/v1/users/me",
            "/api/v1/notifications",
            "/api/v1/chat",
            "/api/v1/resumes/my",
            "/api/v1/wallet",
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


# GZip compression (~80% egress bandwidth savings on JSON & HTML responses)
app.add_middleware(GZipMiddleware, minimum_size=250, compresslevel=6)

# CORS (Outermost wrapper so 304/403/429 responses always preserve CORS headers)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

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
app.include_router(network.router, prefix=api_prefix)
app.include_router(jobs.router, prefix=api_prefix)
app.include_router(applications.router, prefix=api_prefix)
app.include_router(resumes.router, prefix=api_prefix)
app.include_router(categories.router, prefix=api_prefix)
app.include_router(admin.router, prefix=api_prefix)
app.include_router(admin_db.router, prefix=api_prefix)
app.include_router(notifications.router, prefix=api_prefix)
app.include_router(notifications.contact_router, prefix=api_prefix)
app.include_router(content.router, prefix=api_prefix)
app.include_router(locations.router, prefix=api_prefix)
app.include_router(analytics.router, prefix=api_prefix)
app.include_router(billing.router, prefix=api_prefix)
app.include_router(chat.router, prefix=api_prefix)
app.include_router(wallet.router, prefix=api_prefix)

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


@app.get("/api/v1/security/check-ip", tags=["Security"])
async def check_visitor_ip_access(
    request: Request,
    ip: Optional[str] = Query(default=None),
    cc: Optional[str] = Query(default=None),
    asn: Optional[str] = Query(default=None),
    org: Optional[str] = Query(default=None),
    ua: Optional[str] = Query(default=None),
    path: Optional[str] = Query(default="/"),
):
    """Real-time Edge IP/ASN/VPN/Datacenter verification called before SSR page render."""
    target_ip = (ip or "").strip() or extract_client_ip(request)
    return await check_ip_access(
        ip=target_ip,
        ua=(ua or request.headers.get("user-agent") or ""),
        cf_country=(cc or request.headers.get("cf-ipcountry") or ""),
        cf_asn=(asn or ""),
        cf_org=(org or ""),
        path=(path or "/"),
    )


@app.get("/api/v1/security/report-edge-block", tags=["Security"])
async def report_edge_block_telemetry(
    request: Request,
    ip: Optional[str] = Query(default=None),
    cc: Optional[str] = Query(default=None),
    asn: Optional[str] = Query(default=None),
    org: Optional[str] = Query(default=None),
    reason: Optional[str] = Query(default="edge_blocked"),
    path: Optional[str] = Query(default="/"),
    ua: Optional[str] = Query(default=None),
):
    """Lightweight deduplicated telemetry sink so Cloudflare Edge blocks appear in Admin Live Traffic."""
    target_ip = (ip or "").strip() or extract_client_ip(request)
    return await record_edge_block_event(
        ip=target_ip,
        cf_country=(cc or request.headers.get("cf-ipcountry") or ""),
        cf_asn=(asn or ""),
        cf_org=(org or ""),
        reason=(reason or "edge_blocked"),
        path=(path or "/"),
        ua=(ua or request.headers.get("user-agent") or ""),
    )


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


@app.post("/api/v1/digest/cron-tick", tags=["Security"])
async def trigger_digest_via_external_cron(x_cron_secret: Optional[str] = Header(default=None)):
    """Optional external EventBridge/Cron endpoint so AWS can disable in-process scheduler loops."""
    expected = (settings.CRON_SECRET or "").strip()
    if not expected or x_cron_secret != expected:
        return JSONResponse(status_code=403, content={"detail": "Invalid or unconfigured CRON_SECRET."})
    from app.services.digest_service import run_weekly_digest_dispatch
    return await run_weekly_digest_dispatch(force=False, triggered_by="external_cron")
