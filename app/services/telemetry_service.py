import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

from fastapi import Request

from app.core.config import settings
from app.core.http_client import get_http_client
from app.core.pagination import paginate_items
from app.services.seed_service import _default_cookie_config, _default_security_policy, store

logger = logging.getLogger(__name__)

# Sliding-window memory buffers for real-time velocity & anomaly scoring
_IP_REQUEST_TIMES: Dict[str, Deque[float]] = defaultdict(deque)
_IP_FAILED_AUTHS: Dict[str, Deque[float]] = defaultdict(deque)
_IP_DISTINCT_USERS: Dict[str, Dict[str, float]] = defaultdict(dict)
_SESSION_VISIT_TRACKER: Dict[str, float] = {}
_GEO_INFLIGHT: set[str] = set()
_BLOCKED_LOG_THROTTLE: Dict[str, float] = {}
_LAST_PERSIST_TS: float = 0.0
_EMAIL_ACCESS_OTPS: Dict[str, Tuple[str, float]] = {}
EMAIL_BYPASS_COOKIE_NAME = "desi_access_pass"
EMAIL_BYPASS_TTL_SECONDS = 14 * 86400

MAX_VISITOR_PROFILES = 120
MAX_SESSIONS = 150
VISIT_SESSION_GAP_SECONDS = 1800  # 30 minutes = 1 visit session (page-to-page browsing does not inflate count)
LIVE_WINDOW_SECONDS = 300       # 5 minutes = Live traffic
RECENT_ACTIVE_SECONDS = 60      # < 1 minute = Active right now
GEO_CACHE_TTL_HOURS = 24

KNOWN_CRAWLER_SIGNATURES: List[Tuple[str, str]] = [
    (r"googlebot|google-inspectiontool|adsbot-google|mediapartners-google", "Googlebot"),
    (r"bingbot|msnbot|adidxbot", "Bingbot"),
    (r"duckduckbot", "DuckDuckBot"),
    (r"applebot", "Applebot"),
    (r"meta-externalagent|meta-externalfetcher|meta-webindexer|facebookexternalhit|facebookbot|facebot", "Meta / Facebook Crawler"),
    (r"twitterbot", "Twitterbot"),
    (r"linkedinbot", "LinkedInBot"),
    (r"whatsapp", "WhatsApp Link Preview"),
    (r"slackbot", "Slackbot"),
    (r"telegrambot", "TelegramBot"),
    (r"yandexbot", "YandexBot"),
    (r"baiduspider", "Baiduspider"),
    (r"gptbot|chatgpt-user|oai-searchbot", "OpenAI Bot"),
    (r"claudebot|anthropic-ai", "ClaudeBot"),
    (r"perplexitybot", "PerplexityBot"),
    (r"ahrefsbot", "AhrefsBot"),
    (r"semrushbot", "SemrushBot"),
    (r"mj12bot", "MJ12bot"),
    (r"bytespider", "Bytespider"),
    (r"petalbot", "PetalBot"),
    (r"uptimerobot|pingdom|render/|cloudflare-healthchecks", "Health Monitor Bot"),
]

SCRAPER_AUTOMATION_SIGNATURES: List[Tuple[str, str]] = [
    (r"headlesschrome", "Headless Chrome"),
    (r"playwright", "Playwright Automation"),
    (r"puppeteer", "Puppeteer Automation"),
    (r"selenium|webdriver", "Selenium WebDriver"),
    (r"phantomjs", "PhantomJS"),
    (r"scrapy", "Scrapy Scraper"),
    (r"python-requests|python-urllib|aiohttp|httpx", "Python HTTP Client"),
    (r"\bcurl/", "cURL CLI"),
    (r"\bwget/", "Wget CLI"),
    (r"go-http-client", "Go HTTP Client"),
    (r"postmanruntime|insomnia", "API Probe Client"),
    (r"sqlmap|nikto|nmap|masscan|nuclei|zgrab", "Security Scanner"),
    (r"bot\b|crawler|spider|scraper", "Generic Bot"),
]

SUSPICIOUS_PATH_PATTERNS = re.compile(
    r"(/\.env|/\.git|/wp-login|/wp-admin|/xmlrpc\.php|/phpmyadmin|/pma\b|"
    r"/config\.php|/actuator|/\.aws|/cgi-bin/|/bare/?$|/openapi\.json|/swagger|/redoc|\.\./|<script|union\s+select|"
    r"select\s+.*\s+from|drop\s+table|\bor\s+1\s*=\s*1)",
    re.IGNORECASE,
)

CLOUD_HOSTING_ISP_KEYWORDS = (
    "amazon", "aws", "google cloud", "microsoft azure", "digitalocean",
    "linode", "akamai connected", "vultr", "hetzner", "ovh", "contabo", "leaseweb",
    "oracle cloud", "choopa", "m247", "scaleway", "datacamp", "ionos",
    "hosthatch", "coloup", "orion network", "clouvider", "stark industries",
    "tzulo", "quadranet", "psychz", "multacom", "frantech", "buyvm", "zenlayer",
    "alibaba", "tencent", "ramnode",
)

VPN_ISP_KEYWORDS = (
    "nordvpn", "protonvpn", "mullvad", "surfshark", "expressvpn",
    "private internet access", "cyberghost", "ipvanish", "windscribe",
    "torguard", "brightdata", "luminati", "oxylabs", "smartproxy", "packetstream",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(val: Any) -> Optional[datetime]:
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val:
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def _throttled_save(force: bool = False) -> None:
    global _LAST_PERSIST_TS
    now_ts = time.time()
    if force or (now_ts - _LAST_PERSIST_TS) >= 300.0:
        _LAST_PERSIST_TS = now_ts
        store.save_state(immediate=force, scope="telemetry")


def extract_client_ip(request: Request) -> str:
    """Resolve the true visitor IP behind Cloudflare / Render reverse proxies."""
    for header in ("cf-connecting-ip", "true-client-ip", "x-real-ip"):
        val = (request.headers.get(header) or "").strip()
        if val:
            return val.split(",")[0].strip()

    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        for part in xff.split(","):
            cand = part.strip()
            if cand and not is_private_ip(cand):
                return cand
        first = xff.split(",")[0].strip()
        if first:
            return first

    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def is_private_ip(ip: str) -> bool:
    if not ip or ip == "unknown":
        return True
    try:
        obj = ipaddress.ip_address(ip)
        return obj.is_private or obj.is_loopback or obj.is_link_local or obj.is_reserved
    except ValueError:
        return True


def parse_user_agent(ua: str) -> Dict[str, Any]:
    raw = (ua or "").strip()
    low = raw.lower()

    bot_name: Optional[str] = None
    is_crawler = False
    is_automation_tool = False

    if not raw:
        return {
            "browser": "None (Empty UA)",
            "os": "Unknown",
            "bot_name": "Missing User-Agent",
            "is_crawler": False,
            "is_automation_tool": True,
        }

    for pat, label in KNOWN_CRAWLER_SIGNATURES:
        if re.search(pat, low):
            bot_name = label
            is_crawler = True
            break

    if not bot_name:
        for pat, label in SCRAPER_AUTOMATION_SIGNATURES:
            if re.search(pat, low):
                bot_name = label
                is_automation_tool = True
                break

    if "edg/" in low:
        browser = "Edge"
    elif "opr/" in low or "opera" in low:
        browser = "Opera"
    elif "brave" in low:
        browser = "Brave"
    elif "chrome/" in low and "chromium" not in low:
        browser = "Chrome"
    elif "firefox/" in low:
        browser = "Firefox"
    elif "safari/" in low and "chrome" not in low:
        browser = "Safari"
    else:
        browser = bot_name or "Other Client"

    if "iphone" in low or "ipad" in low or "ios" in low:
        os_name = "iOS"
    elif "android" in low:
        os_name = "Android"
    elif "mac os x" in low or "macintosh" in low:
        os_name = "macOS"
    elif "windows" in low:
        os_name = "Windows"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = "Bot / Server" if (is_crawler or is_automation_tool) else "Unknown"

    return {
        "browser": browser,
        "os": os_name,
        "bot_name": bot_name,
        "is_crawler": is_crawler,
        "is_automation_tool": is_automation_tool,
    }


def _default_geo(ip: str, cf_country: str = "") -> Dict[str, Any]:
    if is_private_ip(ip):
        return {
            "country": "Local Network",
            "country_code": "LOCAL",
            "region": "Private",
            "city": "Localhost",
            "isp": "Local / Private Network",
            "org": "Private",
            "asn": "",
            "hosting": False,
            "proxy": False,
            "mobile": False,
            "resolved": True,
        }
    return {
        "country": cf_country or "Unknown",
        "country_code": cf_country or "",
        "region": "",
        "city": "Unknown",
        "isp": "Resolving...",
        "org": "",
        "asn": "",
        "hosting": False,
        "proxy": False,
        "mobile": False,
        "resolved": False,
    }


async def _fetch_and_cache_geo(ip: str, cf_country: str = "") -> Dict[str, Any]:
    """Fetch real Country, City, ISP, ASN, and Hosting/Proxy intelligence for a public IP."""
    if ip in _GEO_INFLIGHT or is_private_ip(ip):
        return store.ip_geo_cache.get(ip) or _default_geo(ip, cf_country)

    _GEO_INFLIGHT.add(ip)
    try:
        geo: Optional[Dict[str, Any]] = None
        client = get_http_client()
        # Primary provider: ip-api (returns country, city, isp, org, as, hosting, proxy)
        try:
            r = await client.get(
                f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,regionName,city,isp,org,as,hosting,proxy,mobile,query",
                timeout=2.0,
            )
            if r.status_code == 200:
                d = r.json()
                if d.get("status") == "success":
                    isp_val = d.get("isp") or d.get("org") or "Unknown ISP"
                    isp_hay = f"{isp_val} {d.get('org') or ''} {d.get('as') or ''}".lower()
                    geo = {
                        "country": d.get("country") or cf_country or "Unknown",
                        "country_code": d.get("countryCode") or cf_country or "",
                        "region": d.get("regionName") or "",
                        "city": d.get("city") or "Unknown",
                        "isp": isp_val,
                        "org": d.get("org") or "",
                        "asn": d.get("as") or "",
                        "hosting": bool(d.get("hosting", False) or any(k in isp_hay for k in CLOUD_HOSTING_ISP_KEYWORDS)),
                        "proxy": bool(d.get("proxy", False) or any(k in isp_hay for k in VPN_ISP_KEYWORDS)),
                        "mobile": bool(d.get("mobile", False)),
                        "resolved": True,
                        "resolved_at": _now().isoformat(),
                    }
        except Exception:
            pass

        # Secondary fallback: ipwho.is
        if geo is None:
            try:
                r2 = await client.get(f"https://ipwho.is/{ip}", timeout=2.0)
                if r2.status_code == 200:
                    d2 = r2.json()
                    if d2.get("success"):
                        conn = d2.get("connection") or {}
                        sec = d2.get("security") or {}
                        isp_val = conn.get("isp") or conn.get("org") or "Unknown ISP"
                        isp_hay = f"{isp_val} {conn.get('org') or ''} {conn.get('asn') or ''}".lower()
                        geo = {
                            "country": d2.get("country") or cf_country or "Unknown",
                            "country_code": d2.get("country_code") or cf_country or "",
                            "region": d2.get("region") or "",
                            "city": d2.get("city") or "Unknown",
                            "isp": isp_val,
                            "org": conn.get("org") or "",
                            "asn": str(conn.get("asn") or ""),
                            "hosting": bool(sec.get("hosting") or any(k in isp_hay for k in CLOUD_HOSTING_ISP_KEYWORDS)),
                            "proxy": bool(sec.get("proxy") or sec.get("vpn") or sec.get("tor") or any(k in isp_hay for k in VPN_ISP_KEYWORDS)),
                            "mobile": False,
                            "resolved": True,
                            "resolved_at": _now().isoformat(),
                        }
            except Exception:
                pass

        if geo:
            # Cap geo cache cleanly at 200 IPs
            if len(store.ip_geo_cache) > 200:
                oldest_keys = list(store.ip_geo_cache.keys())[:50]
                for k in oldest_keys:
                    store.ip_geo_cache.pop(k, None)
            store.ip_geo_cache[ip] = geo
            # Backfill existing visitor profiles & active sessions using this IP
            for prof in store.visitor_profiles.values():
                if prof.get("ip") == ip:
                    prof["country"] = geo["country"]
                    prof["country_code"] = geo["country_code"]
                    prof["region"] = geo["region"]
                    prof["city"] = geo["city"]
                    prof["isp"] = geo["isp"]
                    prof["org"] = geo["org"]
                    prof["asn"] = geo["asn"]
                    prof["hosting"] = geo["hosting"]
                    prof["proxy"] = geo["proxy"]
            for sess in store.sessions.values():
                if sess.get("ip") == ip:
                    sess["country"] = geo["country"]
                    sess["city"] = geo["city"]
                    sess["isp"] = geo["isp"]
            _throttled_save(force=False)
            return geo
    finally:
        _GEO_INFLIGHT.discard(ip)

    return store.ip_geo_cache.get(ip) or _default_geo(ip, cf_country)


def get_cached_geo(ip: str, cf_country: str = "") -> Tuple[Dict[str, Any], bool]:
    """Return cached geo immediately plus whether an async lookup should run."""
    if is_private_ip(ip):
        return _default_geo(ip, cf_country), False
    cached = store.ip_geo_cache.get(ip)
    if cached and cached.get("resolved"):
        resolved_at = _parse_dt(cached.get("resolved_at"))
        if resolved_at and (_now() - resolved_at) < timedelta(hours=GEO_CACHE_TTL_HOURS):
            return cached, False
    return cached or _default_geo(ip, cf_country), True


def schedule_geo_resolution(ip: str, cf_country: str = "") -> None:
    if is_private_ip(ip) or ip in _GEO_INFLIGHT:
        return
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_fetch_and_cache_geo(ip, cf_country))
    except RuntimeError:
        pass


def record_failed_auth(ip: str) -> None:
    now_ts = time.time()
    q = _IP_FAILED_AUTHS[ip]
    q.append(now_ts)
    while q and (now_ts - q[0]) > 600:
        q.popleft()


def _evaluate_risk_and_classification(
    ip: str,
    path: str,
    ua_info: Dict[str, Any],
    geo: Dict[str, Any],
    user_id: Optional[str],
    status_code: int = 200,
    has_js_beacon: bool = False,
) -> Dict[str, Any]:
    now_ts = time.time()

    # 1. Sliding 60s request velocity
    req_q = _IP_REQUEST_TIMES[ip]
    req_q.append(now_ts)
    while req_q and (now_ts - req_q[0]) > 60.0:
        req_q.popleft()
    rpm = len(req_q)

    # 2. Failed auth burst tracking (last 10 mins)
    auth_q = _IP_FAILED_AUTHS[ip]
    while auth_q and (now_ts - auth_q[0]) > 600.0:
        auth_q.popleft()
    failed_auths = len(auth_q)

    # 3. Distinct logged-in accounts per IP (last 30 mins)
    if user_id:
        _IP_DISTINCT_USERS[ip][user_id] = now_ts
    stale_uids = [uid for uid, ts in _IP_DISTINCT_USERS[ip].items() if (now_ts - ts) > 1800.0]
    for uid in stale_uids:
        _IP_DISTINCT_USERS[ip].pop(uid, None)
    distinct_users = len(_IP_DISTINCT_USERS[ip])

    risk_score = 0
    flags: List[str] = []

    if SUSPICIOUS_PATH_PATTERNS.search(path or ""):
        risk_score += 65
        flags.append("Sensitive / exploit path probe")

    if failed_auths >= 5:
        risk_score += 75
        flags.append(f"Brute-force auth burst ({failed_auths} failures/10m)")
    elif failed_auths >= 3:
        risk_score += 45
        flags.append(f"Multiple failed logins ({failed_auths}/10m)")

    if rpm > 70:
        risk_score += 55
        flags.append(f"Extreme request burst ({rpm} req/min)")
    elif rpm > 35:
        risk_score += 35
        flags.append(f"High-velocity scraping ({rpm} req/min)")

    if ua_info.get("is_automation_tool"):
        risk_score += 40
        flags.append(f"Automation/scraper agent ({ua_info.get('bot_name')})")

    isp_low = (geo.get("isp") or "").lower()
    is_cloud_isp = bool(geo.get("hosting")) or any(k in isp_low for k in CLOUD_HOSTING_ISP_KEYWORDS)
    if geo.get("proxy"):
        risk_score += 25
        flags.append("VPN / Proxy / Tor network")
    elif is_cloud_isp and not ua_info.get("is_crawler"):
        risk_score += 20
        flags.append("Datacenter / Cloud Hosting ISP")

    if distinct_users >= 4:
        risk_score += 35
        flags.append(f"Account switching ({distinct_users} accounts from IP)")

    if status_code == 403 and ip in store.blocked_ips:
        risk_score = max(risk_score, 90)
        flags.append("Blocked IP attempted access")

    risk_score = min(100, risk_score)
    is_bot = bool(ua_info.get("is_crawler") or ua_info.get("is_automation_tool"))
    if is_cloud_isp and not has_js_beacon and not ua_info.get("is_crawler") and rpm >= 5:
        is_bot = True
        if "Automated datacenter client" not in flags:
            flags.append("Automated datacenter client")

    is_suspicious = risk_score >= 40
    if is_suspicious:
        traffic_type = "suspicious"
    elif is_bot:
        traffic_type = "bot"
    else:
        traffic_type = "human"

    return {
        "risk_score": risk_score,
        "threat_flags": flags,
        "is_bot": is_bot,
        "is_suspicious": is_suspicious,
        "traffic_type": traffic_type,
        "rpm": rpm,
    }


def _prune_visitor_profiles() -> None:
    if len(store.visitor_profiles) <= MAX_VISITOR_PROFILES:
        return
    ordered = sorted(
        store.visitor_profiles.items(),
        key=lambda kv: _parse_dt(kv[1].get("last_seen_at")) or datetime.min.replace(tzinfo=timezone.utc),
    )
    excess = len(store.visitor_profiles) - MAX_VISITOR_PROFILES
    for k, _ in ordered[:excess]:
        store.visitor_profiles.pop(k, None)


def _prune_sessions() -> None:
    if len(store.sessions) <= MAX_SESSIONS:
        return
    ordered = sorted(
        store.sessions.items(),
        key=lambda kv: _parse_dt(kv[1].get("last_activity_at")) or datetime.min.replace(tzinfo=timezone.utc),
    )
    excess = len(store.sessions) - MAX_SESSIONS
    for k, _ in ordered[:excess]:
        store.sessions.pop(k, None)


def _effective_session_timeout_minutes() -> int:
    """Return active idle timeout in minutes (0 means persistent Facebook/Instagram stay-logged-in sessions)."""
    pol = getattr(store, "security_policy", None) or {}
    if bool(pol.get("persistent_sessions_enabled", True)):
        return 0
    try:
        mins = max(0, int(pol.get("session_idle_timeout_minutes") or 0))
    except (TypeError, ValueError):
        mins = 0
    if mins > 0:
        return mins
    return max(0, int(getattr(settings, "SESSION_IDLE_TIMEOUT_MINUTES", 0) or 0))


def sweep_idle_sessions(now: Optional[datetime] = None) -> int:
    """Expire any active user session that has been idle >= configured timeout (0 = persistent/disabled)."""
    timeout_mins = _effective_session_timeout_minutes()
    if timeout_mins <= 0:
        return 0
    now = now or _now()
    timeout_delta = timedelta(minutes=timeout_mins)
    expired_count = 0
    for sess in store.sessions.values():
        if not sess.get("active", False):
            continue
        last_act = _parse_dt(sess.get("last_activity_at")) or _parse_dt(sess.get("created_at"))
        if last_act and (now - last_act) >= timeout_delta:
            sess["active"] = False
            sess["terminated_at"] = now.isoformat()
            sess["terminated_reason"] = f"idle_{timeout_mins}m_timeout"
            sess["terminated_by"] = f"system_auto_{timeout_mins}m"
            expired_count += 1
    if expired_count > 0:
        _throttled_save(force=True)
    return expired_count


def create_user_session(
    user: Dict[str, Any],
    request: Optional[Request] = None,
    visitor_id: Optional[str] = None,
) -> str:
    """Create a real server-side tracked user session honoring backend persistence policy."""
    now = _now()
    session_id = f"sess_{uuid.uuid4().hex[:16]}"
    ip = extract_client_ip(request) if request else "unknown"
    cf_country = (request.headers.get("cf-ipcountry") or "").strip() if request else ""
    ua = (request.headers.get("user-agent") or "") if request else ""
    ua_info = parse_user_agent(ua)
    geo, needs_lookup = get_cached_geo(ip, cf_country)
    if needs_lookup:
        schedule_geo_resolution(ip, cf_country)

    timeout_mins = _effective_session_timeout_minutes()
    timeout_dt = (now + timedelta(minutes=timeout_mins)).isoformat() if timeout_mins > 0 else None
    sess = {
        "session_id": session_id,
        "user_id": user.get("id"),
        "user_name": user.get("name"),
        "user_email": user.get("email"),
        "user_role": user.get("role"),
        "visitor_id": visitor_id,
        "ip": ip,
        "country": geo.get("country"),
        "city": geo.get("city"),
        "isp": geo.get("isp"),
        "browser": ua_info.get("browser"),
        "os": ua_info.get("os"),
        "created_at": now.isoformat(),
        "last_activity_at": now.isoformat(),
        "expires_idle_at": timeout_dt,
        "active": True,
        "terminated_at": None,
        "terminated_reason": None,
        "terminated_by": None,
    }
    store.sessions[session_id] = sess
    _prune_sessions()
    _throttled_save(force=False)
    return session_id


def validate_and_touch_session(
    payload: Dict[str, Any],
    touch_activity: bool = True,
) -> Tuple[bool, Optional[str]]:
    """
    Verify JWT against server-side session state, Admin Force Logoff, and backend session policy.
    When persistent_sessions_enabled is True (timeout=0), sessions stay signed in across reloads/days.
    Returns (is_valid, error_message).
    """
    now = _now()
    user_id = payload.get("sub")
    user = store.users.get(user_id) if user_id else None
    if user is None:
        return False, "This account no longer exists. Please sign in again."
    if user and not user.get("is_active", True):
        return False, "Account suspended by administrator."

    # Check user-wide force_logout_before timestamp (covers both new and legacy JWTs)
    if user and user.get("force_logout_before"):
        cutoff = _parse_dt(user.get("force_logout_before"))
        iat_ts = payload.get("iat")
        if cutoff and isinstance(iat_ts, (int, float)):
            issued_at = datetime.fromtimestamp(float(iat_ts), tz=timezone.utc)
            if issued_at <= cutoff:
                return False, "Your session was force-logged off by an administrator. Please sign in again."

    sid = payload.get("sid")
    if not sid:
        return True, None

    sess = store.sessions.get(sid)
    if not sess:
        return True, None

    timeout_mins = _effective_session_timeout_minutes()

    if not sess.get("active", False):
        reason = str(sess.get("terminated_reason") or "")
        # Auto-reactivate sessions that previously hit legacy 30m idle sweep when persistent mode is ON
        if timeout_mins <= 0 and reason.startswith("idle_"):
            sess["active"] = True
            sess["terminated_at"] = None
            sess["terminated_reason"] = None
            sess["terminated_by"] = None
            sess["last_activity_at"] = now.isoformat()
            sess["expires_idle_at"] = None
            _throttled_save(force=False)
            return True, None
        if reason.startswith("idle_"):
            return False, f"Session expired after {timeout_mins or 30} minutes of inactivity. Please sign in again."
        if reason == "admin_forced_logoff":
            return False, "You were force-logged off by an administrator. Please sign in again."
        return False, "Session has ended. Please sign in again."

    # Enforce configured idle timeout only if persistent sessions are disabled (timeout_mins > 0)
    if timeout_mins > 0:
        timeout_delta = timedelta(minutes=timeout_mins)
        last_act = _parse_dt(sess.get("last_activity_at")) or _parse_dt(sess.get("created_at"))
        if last_act and (now - last_act) >= timeout_delta:
            sess["active"] = False
            sess["terminated_at"] = now.isoformat()
            sess["terminated_reason"] = f"idle_{timeout_mins}m_timeout"
            sess["terminated_by"] = f"system_auto_{timeout_mins}m"
            _throttled_save(force=True)
            return False, f"Session expired after {timeout_mins} minutes of inactivity. Please sign in again."

    if touch_activity:
        sess["last_activity_at"] = now.isoformat()
        sess["expires_idle_at"] = (now + timedelta(minutes=timeout_mins)).isoformat() if timeout_mins > 0 else None
        _throttled_save(force=False)

    return True, None


def _unlink_profiles_for_logout(
    *,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    visitor_id: Optional[str] = None,
    ip: Optional[str] = None,
    now_iso: str,
) -> None:
    """Clear logged-in identity & mark explicit logoff on matching visitor profiles so Admin drops them from LIVE immediately."""
    for prof in store.visitor_profiles.values():
        matched = False
        if session_id and prof.get("session_id") == session_id:
            matched = True
        if visitor_id and prof.get("visitor_id") == visitor_id:
            matched = True
        if user_id and prof.get("user_id") == user_id:
            matched = True
        if (not session_id and not visitor_id and not user_id) and ip and prof.get("ip") == ip and prof.get("user_id"):
            matched = True
        if matched:
            prof["user_id"] = None
            prof["user_name"] = None
            prof["user_email"] = None
            prof["user_role"] = None
            prof["session_id"] = None
            prof["explicit_logged_off_at"] = now_iso


def terminate_client_session(
    *,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    visitor_id: Optional[str] = None,
    ip: Optional[str] = None,
    reason: str = "user_logout",
    terminated_by: str = "client",
) -> int:
    """Immediately deactivate matching sessions and unlink visitor profiles on explicit logout."""
    now = _now()
    now_iso = now.isoformat()
    terminated = 0

    for sid, sess in store.sessions.items():
        if not sess.get("active", False):
            continue
        match = False
        if session_id and sid == session_id:
            match = True
        elif visitor_id and sess.get("visitor_id") == visitor_id and (not user_id or sess.get("user_id") == user_id):
            match = True
        elif user_id and ip and sess.get("user_id") == user_id and sess.get("ip") == ip:
            match = True
        if match:
            sess["active"] = False
            sess["terminated_at"] = now_iso
            sess["terminated_reason"] = reason or "user_logout"
            sess["terminated_by"] = terminated_by or "client"
            terminated += 1

    _unlink_profiles_for_logout(
        session_id=session_id,
        user_id=user_id,
        visitor_id=visitor_id,
        ip=ip,
        now_iso=now_iso,
    )
    store.save_state(immediate=True, scope="telemetry")
    return terminated


def force_logoff_session(session_id: str, admin_email: str = "admin") -> bool:
    sess = store.sessions.get(session_id)
    if not sess:
        return False
    now = _now()
    now_iso = now.isoformat()
    sess["active"] = False
    sess["terminated_at"] = now_iso
    sess["terminated_reason"] = "admin_forced_logoff"
    sess["terminated_by"] = admin_email
    _unlink_profiles_for_logout(session_id=session_id, visitor_id=sess.get("visitor_id"), now_iso=now_iso)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "FORCE_LOGOFF_SESSION",
        "resource_type": "SESSION",
        "resource_id": session_id,
        "details": f"Force logged off user {sess.get('user_email') or sess.get('user_id')} (IP {sess.get('ip')}).",
        "timestamp": now,
    })
    store.save_state(immediate=True, scope="telemetry")
    return True


def force_logoff_user(user_id: str, admin_email: str = "admin") -> int:
    """Immediately terminate ALL active sessions for a user and invalidate prior JWTs."""
    now = _now()
    now_iso = now.isoformat()
    terminated = 0
    for sess in store.sessions.values():
        if sess.get("user_id") == user_id and sess.get("active", False):
            sess["active"] = False
            sess["terminated_at"] = now_iso
            sess["terminated_reason"] = "admin_forced_logoff"
            sess["terminated_by"] = admin_email
            terminated += 1

    user = store.users.get(user_id)
    if user:
        user["force_logout_before"] = now_iso

    _unlink_profiles_for_logout(user_id=user_id, now_iso=now_iso)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "FORCE_LOGOFF_USER",
        "resource_type": "USER",
        "resource_id": user_id,
        "details": f"Force logged off user {user.get('email') if user else user_id} ({terminated} active sessions).",
        "timestamp": now,
    })
    store.save_state(immediate=True, scope="telemetry")
    return terminated


async def record_telemetry_event(
    request: Request,
    path: str,
    visitor_id: Optional[str] = None,
    referrer: Optional[str] = None,
    page_title: Optional[str] = None,
    event_type: str = "pageview",
    user_payload: Optional[Dict[str, Any]] = None,
    source: str = "frontend",
    status_code: int = 200,
) -> Dict[str, Any]:
    """
    Master telemetry recorder for both frontend JS beacons & backend global middleware.
    Tracks IP, Country, City, ISP, Bot/Suspicious scoring, Page Visited trail, Logged-in User, and Time Online.
    """
    now = _now()
    ip = extract_client_ip(request)
    cf_country = (request.headers.get("cf-ipcountry") or "").strip()
    ua = (request.headers.get("user-agent") or "")
    ua_info = parse_user_agent(ua)

    geo, needs_lookup = get_cached_geo(ip, cf_country)
    if needs_lookup:
        schedule_geo_resolution(ip, cf_country)

    user_id = user_payload.get("sub") if user_payload else None
    sid = user_payload.get("sid") if user_payload else None
    user_obj = store.users.get(user_id) if user_id else None

    clean_vid = (visitor_id or "").strip()
    visitor_key = clean_vid if clean_vid else f"ip_{ip}"

    risk = _evaluate_risk_and_classification(
        ip=ip,
        path=path,
        ua_info=ua_info,
        geo=geo,
        user_id=user_id,
        status_code=status_code,
        has_js_beacon=(source == "frontend"),
    )

    profile = store.visitor_profiles.get(visitor_key)
    is_new_profile = profile is None
    if profile is None:
        profile = {
            "visitor_id": visitor_key,
            "ip": ip,
            "country": geo.get("country", "Unknown"),
            "country_code": geo.get("country_code", ""),
            "region": geo.get("region", ""),
            "city": geo.get("city", "Unknown"),
            "isp": geo.get("isp", "Unknown"),
            "org": geo.get("org", ""),
            "asn": geo.get("asn", ""),
            "hosting": bool(geo.get("hosting", False)),
            "proxy": bool(geo.get("proxy", False)),
            "user_agent": ua[:300],
            "browser": ua_info["browser"],
            "os": ua_info["os"],
            "bot_name": ua_info["bot_name"],
            "traffic_type": risk["traffic_type"],
            "is_bot": risk["is_bot"],
            "is_suspicious": risk["is_suspicious"],
            "risk_score": risk["risk_score"],
            "threat_flags": risk["threat_flags"],
            "user_id": None,
            "user_name": None,
            "user_email": None,
            "user_role": None,
            "session_id": None,
            "first_seen_at": now.isoformat(),
            "last_seen_at": now.isoformat(),
            "active_seconds": 0,
            "current_path": path[:200],
            "referrer": (referrer or "")[:200] or None,
            "page_views_count": 0,
            "request_count": 0,
            "visited_pages": [],
        }
        store.visitor_profiles[visitor_key] = profile
    else:
        # Update elapsed active time cleanly (cap single interval at 60s to avoid sleep/close distortion)
        prev_dt = _parse_dt(profile.get("last_seen_at"))
        if prev_dt:
            delta_s = int((now - prev_dt).total_seconds())
            if 0 < delta_s <= 60:
                profile["active_seconds"] = int(profile.get("active_seconds", 0)) + delta_s
        profile["last_seen_at"] = now.isoformat()
        profile["ip"] = ip
        if geo.get("resolved"):
            profile["country"] = geo.get("country", profile.get("country"))
            profile["country_code"] = geo.get("country_code", profile.get("country_code"))
            profile["region"] = geo.get("region", profile.get("region"))
            profile["city"] = geo.get("city", profile.get("city"))
            profile["isp"] = geo.get("isp", profile.get("isp"))
            profile["org"] = geo.get("org", profile.get("org"))
            profile["asn"] = geo.get("asn", profile.get("asn"))
            profile["hosting"] = bool(geo.get("hosting", False))
            profile["proxy"] = bool(geo.get("proxy", False))
        profile["browser"] = ua_info["browser"]
        profile["os"] = ua_info["os"]
        if ua_info["bot_name"]:
            profile["bot_name"] = ua_info["bot_name"]

        # Escalate threat / bot intelligence cleanly without dropping past evidence
        profile["risk_score"] = max(int(profile.get("risk_score", 0)), risk["risk_score"])
        merged_flags = list(dict.fromkeys([*(profile.get("threat_flags") or []), *risk["threat_flags"]]))
        profile["threat_flags"] = merged_flags[-10:]
        profile["is_bot"] = bool(profile.get("is_bot") or risk["is_bot"])
        profile["is_suspicious"] = bool(profile.get("is_suspicious") or risk["is_suspicious"] or profile["risk_score"] >= 40)
        profile["traffic_type"] = (
            "suspicious" if profile["is_suspicious"] else ("bot" if profile["is_bot"] else "human")
        )

    # Link currently authenticated user or clear stale identity on unauthenticated requests
    if user_obj:
        profile["user_id"] = user_obj.get("id")
        profile["user_name"] = user_obj.get("name")
        profile["user_email"] = user_obj.get("email")
        profile["user_role"] = user_obj.get("role")
        profile["explicit_logged_off_at"] = None
    else:
        profile["user_id"] = None
        profile["user_name"] = None
        profile["user_email"] = None
        profile["user_role"] = None
        profile["session_id"] = None
    if sid:
        profile["session_id"] = sid
        sess = store.sessions.get(sid)
        if sess and not sess.get("visitor_id"):
            sess["visitor_id"] = visitor_key
    elif event_type != "heartbeat" and source == "frontend":
        # A genuine fresh frontend page view clears an old explicit_logged_off override only after user is unlinked above
        logged_off_dt = _parse_dt(profile.get("explicit_logged_off_at"))
        if logged_off_dt and (now - logged_off_dt).total_seconds() > 3:
            profile["explicit_logged_off_at"] = None

    profile["request_count"] = int(profile.get("request_count", 0)) + 1

    # Record visited page trail (skip duplicate noisy heartbeats for the same path)
    clean_path = (path or "/")[:200]
    if event_type != "heartbeat":
        profile["current_path"] = clean_path
        profile["page_views_count"] = int(profile.get("page_views_count", 0)) + 1
        trail: List[Dict[str, Any]] = profile.setdefault("visited_pages", [])
        if not trail or trail[-1].get("path") != clean_path:
            trail.append({
                "path": clean_path,
                "title": (page_title or "")[:120] or None,
                "referrer": (referrer or "")[:200] or None,
                "timestamp": now.isoformat(),
            })
            if len(trail) > 5:
                profile["visited_pages"] = trail[-5:]
        else:
            trail[-1]["timestamp"] = now.isoformat()

        # Persistent daily + all-time canonical visitor deduplication:
        # Exclude bots/crawlers/blocked-ISPs from human visit counters when configured in backend policy.
        sec_pol = _normalize_security_policy(store.security_policy)
        bot_matched, _, _ = _match_blocked_bot(ua, geo, sec_pol)
        is_excluded_bot_visit = bool(
            sec_pol.get("ignore_bot_visits_in_analytics", True)
            and (
                profile.get("is_bot")
                or profile.get("is_suspicious")
                or ua_info.get("is_crawler")
                or ua_info.get("is_automation_tool")
                or bot_matched
            )
        )
        if source == "frontend" and not is_excluded_bot_visit:
            from app.core.timezone_utils import portal_day_key

            today_key = portal_day_key(now)
            uid = str(user_obj["id"]) if user_obj and user_obj.get("id") else ""
            has_pub_ip = bool(ip and not is_private_ip(ip) and ip != "testclient")
            canon_id = f"uid:{uid}" if uid else (f"ip:{ip}" if has_pub_ip else visitor_key)

            visits = store.visits
            all_canon = visits.setdefault("unique_visitor_ids", [])
            known_vkeys = visits.setdefault("known_visitor_keys", [])
            known_users = visits.setdefault("known_user_ids", [])
            known_ips = visits.setdefault("known_ips", [])

            seen_ever = (
                (visitor_key in all_canon)
                or (visitor_key in known_vkeys)
                or (bool(uid) and uid in known_users)
                or (has_pub_ip and ip in known_ips)
            )
            if not seen_ever and canon_id not in all_canon:
                all_canon.append(canon_id)
            if visitor_key not in known_vkeys:
                known_vkeys.append(visitor_key)
            if uid and uid not in known_users:
                known_users.append(uid)
            if has_pub_ip and ip not in known_ips:
                known_ips.append(ip)

            daily = visits.setdefault("daily", {})
            day_entry = daily.setdefault(
                today_key,
                {"visits": 0, "unique_ids": [], "seen_visitor_keys": [], "seen_user_ids": [], "seen_ips": []},
            )
            day_canon = day_entry.setdefault("unique_ids", [])
            day_vkeys = day_entry.setdefault("seen_visitor_keys", [])
            day_uids = day_entry.setdefault("seen_user_ids", [])
            day_ips = day_entry.setdefault("seen_ips", [])

            seen_today = (
                (visitor_key in day_canon)
                or (visitor_key in day_vkeys)
                or (bool(uid) and uid in day_uids)
                or (has_pub_ip and ip in day_ips)
            )

            if visitor_key not in day_vkeys:
                day_vkeys.append(visitor_key)
            if uid and uid not in day_uids:
                day_uids.append(uid)
            if has_pub_ip and ip not in day_ips:
                day_ips.append(ip)

            if not seen_today:
                if canon_id not in day_canon:
                    day_canon.append(canon_id)
                day_entry["visits"] = int(day_entry.get("visits", 0)) + 1
                visits["total_visits"] = int(visits.get("total_visits", 0)) + 1

            recent = visits.setdefault("recent", [])
            recent.append({
                "path": clean_path,
                "visitor_id": visitor_key,
                "ip": ip,
                "country": profile["country"],
                "city": profile["city"],
                "isp": profile["isp"],
                "traffic_type": profile["traffic_type"],
                "user_email": profile.get("user_email"),
                "referrer": (referrer or "")[:200] or None,
                "timestamp": now.isoformat(),
            })
            if len(recent) > 40:
                visits["recent"] = recent[-40:]

    _prune_visitor_profiles()
    _throttled_save(force=False)

    return {
        "visitor_id": visitor_key,
        "traffic_type": profile["traffic_type"],
        "risk_score": profile["risk_score"],
        "total_visits": int(store.visits.get("total_visits", 0)),
        "unique_visitors": len(store.visits.get("unique_visitor_ids", [])),
    }


def get_cookie_config() -> Dict[str, Any]:
    return {**_default_cookie_config(), **(store.cookie_config or {})}


def update_cookie_config(updates: Dict[str, Any], admin_email: str = "admin") -> Dict[str, Any]:
    cfg = get_cookie_config()
    for key in (
        "enabled",
        "title",
        "message",
        "reject_label",
        "accept_label",
        "accept_all_label",
        "privacy_url",
        "hide_pill_until_hover",
        "pill_label",
    ):
        if key in updates and updates[key] is not None:
            cfg[key] = updates[key]
    if "corner_hover_zone_px" in updates and updates["corner_hover_zone_px"] is not None:
        try:
            cfg["corner_hover_zone_px"] = max(40, min(300, int(updates["corner_hover_zone_px"])))
        except (TypeError, ValueError):
            pass
    store.cookie_config = cfg
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "UPDATE_COOKIE_BANNER_CONFIG",
        "resource_type": "SETTINGS",
        "resource_id": "cookie_config",
        "details": (
            f"Updated dynamic cookie consent widget "
            f"(enabled={cfg.get('enabled')}, hide_pill_until_hover={cfg.get('hide_pill_until_hover')})."
        ),
        "timestamp": _now(),
    })
    store.save_state()
    return dict(store.cookie_config)


def _normalize_str_list(items: Any) -> List[str]:
    out: List[str] = []
    for raw in items or []:
        val = str(raw).strip().lower()
        if val and val not in out:
            out.append(val)
    return out


def _normalize_security_policy(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    base = _default_security_policy()
    src = raw or {}
    merged = {**base, **src}
    countries: List[str] = []
    for c in merged.get("allowed_countries") or []:
        code = str(c).strip().upper()
        if code and len(code) == 2 and code not in countries:
            countries.append(code)
    ips: List[str] = []
    for ip in merged.get("allowed_ips") or []:
        norm = str(ip).strip()
        if norm and norm not in ips:
            ips.append(norm)
    meta = merged.get("allowed_ip_meta")
    if not isinstance(meta, dict):
        meta = {}
    clean_meta = {ip: meta.get(ip, {}) for ip in ips if isinstance(meta.get(ip), dict)}
    emails: List[str] = []
    email_src = src.get("allowed_emails") if "allowed_emails" in src else merged.get("allowed_emails")
    for em in email_src or []:
        norm_em = str(em).strip().lower()
        if norm_em and "@" in norm_em and norm_em not in emails:
            emails.append(norm_em)
    email_meta = merged.get("allowed_email_meta")
    if not isinstance(email_meta, dict):
        email_meta = {}
    clean_email_meta = {em: email_meta.get(em, {}) for em in emails if isinstance(email_meta.get(em), dict)}
    blocked_agents = (
        _normalize_str_list(src.get("blocked_bot_agents"))
        if "blocked_bot_agents" in src and src.get("blocked_bot_agents") is not None
        else _normalize_str_list(base["blocked_bot_agents"])
    )
    blocked_isps = (
        _normalize_str_list(src.get("blocked_bot_isps"))
        if "blocked_bot_isps" in src and src.get("blocked_bot_isps") is not None
        else _normalize_str_list(base["blocked_bot_isps"])
    )
    try:
        sess_timeout = max(0, int(merged.get("session_idle_timeout_minutes") or 0))
    except (TypeError, ValueError):
        sess_timeout = 0
    return {
        "geo_restriction_enabled": bool(merged.get("geo_restriction_enabled", base["geo_restriction_enabled"])),
        "allowed_countries": countries or ["US"],
        "allowed_ips": ips,
        "allowed_ip_meta": clean_meta,
        "allowed_emails": emails,
        "allowed_email_meta": clean_email_meta,
        "block_message": str(merged.get("block_message") or base["block_message"]).strip(),
        "proxy_block_message": str(
            merged.get("proxy_block_message")
            or base.get("proxy_block_message")
            or "Access via Proxy, VPN, Tor, or anonymized network is blocked by Desi Jobs security policy."
        ).strip(),
        "block_proxy_vpn": bool(merged.get("block_proxy_vpn", True)),
        "block_datacenter_vpn": bool(merged.get("block_datacenter_vpn", True)),
        "auto_ban_vpn_ips": bool(merged.get("auto_ban_vpn_ips", False)),
        "auto_ban_non_us_ips": bool(merged.get("auto_ban_non_us_ips", False)),
        "auto_ban_scanners": bool(merged.get("auto_ban_scanners", False)),
        "persistent_sessions_enabled": bool(merged.get("persistent_sessions_enabled", True)),
        "session_idle_timeout_minutes": sess_timeout,
        "block_scraper_bots": bool(merged.get("block_scraper_bots", True)),
        "block_automation_tools": bool(merged.get("block_automation_tools", True)),
        "ignore_bot_visits_in_analytics": bool(merged.get("ignore_bot_visits_in_analytics", True)),
        "blocked_bot_agents": blocked_agents,
        "blocked_bot_isps": blocked_isps,
        "geo_proxy_policy_v1": bool(merged.get("geo_proxy_policy_v1", True)),
        "vpn_anti_spy_v3": bool(merged.get("vpn_anti_spy_v3", True)),
        "usa_only_shield_v4": bool(merged.get("usa_only_shield_v4", True)),
        "admin_controlled_block_v5": bool(merged.get("admin_controlled_block_v5", True)),
        "updated_at": merged.get("updated_at"),
        "updated_by": merged.get("updated_by"),
    }


def _match_blocked_isp(geo: Optional[Dict[str, Any]], pol: Dict[str, Any]) -> Optional[str]:
    if not geo:
        return None
    isp_hay = f"{geo.get('isp') or ''} {geo.get('org') or ''} {geo.get('asn') or ''}".lower()
    if not isp_hay.strip():
        return None
    for isp_kw in pol.get("blocked_bot_isps") or []:
        if isp_kw and isp_kw in isp_hay:
            return isp_kw
    return None


def _match_blocked_bot(
    ua: str,
    geo: Optional[Dict[str, Any]],
    pol: Dict[str, Any],
) -> Tuple[bool, str, str]:
    if not pol.get("block_scraper_bots"):
        return (False, "", "")
    ua_low = (ua or "").lower()
    for pat in pol.get("blocked_bot_agents") or []:
        if pat and pat in ua_low:
            return (True, pol["block_message"], f"bot_blocked:{pat}")
    isp_kw = _match_blocked_isp(geo, pol)
    if isp_kw:
        return (True, pol["proxy_block_message"], f"isp_blocked:{isp_kw}")
    if pol.get("block_automation_tools"):
        ua_info = parse_user_agent(ua)
        if ua_info.get("is_automation_tool"):
            return (True, pol["block_message"], f"automation_blocked:{ua_info.get('bot_name') or 'scraper'}")
    return (False, "", "")


def get_security_policy() -> Dict[str, Any]:
    """Return full admin security policy including allowlisted IP notes and bot controls."""
    pol = _normalize_security_policy(store.security_policy)
    meta = pol.get("allowed_ip_meta") or {}
    entries = []
    for ip in pol["allowed_ips"]:
        info = meta.get(ip) or {}
        geo = store.ip_geo_cache.get(ip) or {}
        entries.append({
            "ip": ip,
            "note": info.get("note") or "",
            "added_by": info.get("added_by") or "",
            "added_at": info.get("added_at"),
            "country": geo.get("country") or "",
            "country_code": geo.get("country_code") or "",
            "city": geo.get("city") or "",
        })
    email_meta = pol.get("allowed_email_meta") or {}
    email_entries = []
    for em in pol.get("allowed_emails") or []:
        info = email_meta.get(em) or {}
        email_entries.append({
            "email": em,
            "note": info.get("note") or "",
            "added_by": info.get("added_by") or "",
            "added_at": info.get("added_at"),
        })
    return {
        "geo_restriction_enabled": pol["geo_restriction_enabled"],
        "allowed_countries": pol["allowed_countries"],
        "allowed_ips": pol["allowed_ips"],
        "allowed_ip_entries": entries,
        "allowed_emails": pol.get("allowed_emails") or [],
        "allowed_email_entries": email_entries,
        "block_message": pol["block_message"],
        "proxy_block_message": pol["proxy_block_message"],
        "block_proxy_vpn": pol["block_proxy_vpn"],
        "block_datacenter_vpn": pol["block_datacenter_vpn"],
        "auto_ban_vpn_ips": pol["auto_ban_vpn_ips"],
        "auto_ban_non_us_ips": pol["auto_ban_non_us_ips"],
        "auto_ban_scanners": pol["auto_ban_scanners"],
        "persistent_sessions_enabled": pol["persistent_sessions_enabled"],
        "session_idle_timeout_minutes": pol["session_idle_timeout_minutes"],
        "block_scraper_bots": pol["block_scraper_bots"],
        "block_automation_tools": pol["block_automation_tools"],
        "ignore_bot_visits_in_analytics": pol["ignore_bot_visits_in_analytics"],
        "blocked_bot_agents": pol["blocked_bot_agents"],
        "blocked_bot_isps": pol["blocked_bot_isps"],
        "updated_at": pol["updated_at"],
        "updated_by": pol["updated_by"],
    }


def _get_trusted_crawler_agents() -> List[str]:
    from app.routers.content import get_cms_section_sync

    seo_cfg = get_cms_section_sync("seo_config")
    agents = seo_cfg.get("trusted_crawler_agents")
    if isinstance(agents, list) and agents:
        out = [str(a).strip().lower() for a in agents if str(a).strip()]
        if out:
            return out
    return [
        "googlebot",
        "google-inspectiontool",
        "storebot-google",
        "adsbot-google",
        "apis-google",
        "mediapartners-google",
        "bingbot",
        "msnbot",
        "applebot",
        "duckduckbot",
        "gptbot",
        "oai-searchbot",
        "chatgpt-user",
        "perplexitybot",
        "perplexity-user",
        "claudebot",
        "claude-web",
        "anthropic-ai",
        "google-extended",
    ]


def is_trusted_search_crawler(ua: str, pol: Optional[Dict[str, Any]] = None) -> bool:
    """Allow verified search & AI answer engine crawlers (Google, Bing, OpenAI, Perplexity, Claude) to index cleanly."""
    ua_low = (ua or "").lower()
    if not ua_low:
        return False
    blocked_pats = [str(p).strip().lower() for p in ((pol or {}).get("blocked_bot_agents") or []) if str(p).strip()]
    if any(pat in ua_low for pat in blocked_pats):
        return False
    return any(agent in ua_low for agent in _get_trusted_crawler_agents())


def get_public_security_policy() -> Dict[str, Any]:
    """Return lightweight public security policy for Cloudflare Edge & middleware enforcement."""
    pol = _normalize_security_policy(store.security_policy)
    allowed_set = set(pol["allowed_ips"])
    proxy_ips = sorted(
        str(ip).strip()
        for ip, geo in (store.ip_geo_cache or {}).items()
        if str(ip).strip()
        and str(ip).strip() not in allowed_set
        and isinstance(geo, dict)
        and (
            (pol["block_proxy_vpn"] and geo.get("proxy"))
            or (pol["block_datacenter_vpn"] and geo.get("hosting"))
        )
    )
    return {
        "geo_restriction_enabled": pol["geo_restriction_enabled"],
        "allowed_countries": pol["allowed_countries"],
        "allowed_ips": pol["allowed_ips"],
        "blocked_ips": sorted(str(ip).strip() for ip in (store.blocked_ips or {}).keys() if str(ip).strip()),
        "blocked_proxy_ips": proxy_ips[:200],
        "block_proxy_vpn": pol["block_proxy_vpn"],
        "block_datacenter_vpn": pol["block_datacenter_vpn"],
        "auto_ban_vpn_ips": pol["auto_ban_vpn_ips"],
        "auto_ban_non_us_ips": pol["auto_ban_non_us_ips"],
        "auto_ban_scanners": pol["auto_ban_scanners"],
        "proxy_block_message": pol["proxy_block_message"],
        "persistent_sessions_enabled": pol["persistent_sessions_enabled"],
        "session_idle_timeout_minutes": pol["session_idle_timeout_minutes"],
        "block_scraper_bots": pol["block_scraper_bots"],
        "block_automation_tools": pol["block_automation_tools"],
        "ignore_bot_visits_in_analytics": pol["ignore_bot_visits_in_analytics"],
        "blocked_bot_agents": pol["blocked_bot_agents"],
        "blocked_bot_isps": pol["blocked_bot_isps"],
        "trusted_crawler_agents": _get_trusted_crawler_agents(),
        "block_message": pol["block_message"],
        "updated_at": pol["updated_at"],
    }


def update_security_policy(updates: Dict[str, Any], admin_email: str = "admin") -> Dict[str, Any]:
    """Update backend-driven geo-restriction, IP allowlist, and bot policy and persist immediately."""
    pol = _normalize_security_policy(store.security_policy)
    allowed_fields = (
        "geo_restriction_enabled",
        "allowed_countries",
        "allowed_ips",
        "allowed_emails",
        "block_message",
        "proxy_block_message",
        "block_proxy_vpn",
        "block_datacenter_vpn",
        "auto_ban_vpn_ips",
        "auto_ban_non_us_ips",
        "auto_ban_scanners",
        "persistent_sessions_enabled",
        "session_idle_timeout_minutes",
        "block_scraper_bots",
        "block_automation_tools",
        "ignore_bot_visits_in_analytics",
        "blocked_bot_agents",
        "blocked_bot_isps",
    )
    for key in allowed_fields:
        if key in updates and updates[key] is not None:
            pol[key] = updates[key]
    pol["updated_at"] = _now().isoformat()
    pol["updated_by"] = admin_email
    store.security_policy = _normalize_security_policy(pol)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "UPDATE_SECURITY_POLICY",
        "resource_type": "SECURITY",
        "resource_id": "security_policy",
        "details": (
            f"Geo={'ON' if store.security_policy['geo_restriction_enabled'] else 'OFF'}, "
            f"BotBlock={'ON' if store.security_policy['block_scraper_bots'] else 'OFF'}, "
            f"countries={','.join(store.security_policy['allowed_countries'])}, "
            f"allowed_ips={len(store.security_policy['allowed_ips'])}"
        ),
        "timestamp": _now(),
    })
    store.save_state()
    return get_security_policy()


def add_allowed_ip(ip: str, note: str = "Whitelisted by administrator", admin_email: str = "admin") -> Dict[str, Any]:
    """Add an IP address to the persistent allowlist (and clear it from blocked_ips if present)."""
    norm_ip = (ip or "").strip()
    if not norm_ip:
        return get_security_policy()
    pol = _normalize_security_policy(store.security_policy)
    if norm_ip not in pol["allowed_ips"]:
        pol["allowed_ips"].append(norm_ip)
    meta = dict(pol.get("allowed_ip_meta") or {})
    meta[norm_ip] = {
        "note": (note or "").strip() or "Whitelisted by administrator",
        "added_by": admin_email,
        "added_at": _now().isoformat(),
    }
    pol["allowed_ip_meta"] = meta
    pol["updated_at"] = _now().isoformat()
    pol["updated_by"] = admin_email
    store.security_policy = _normalize_security_policy(pol)
    store.blocked_ips.pop(norm_ip, None)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "ALLOW_IP",
        "resource_type": "SECURITY",
        "resource_id": norm_ip,
        "details": f"Allowlisted IP {norm_ip}: {meta[norm_ip]['note']}",
        "timestamp": _now(),
    })
    store.save_state()
    return get_security_policy()


def remove_allowed_ip(ip: str, admin_email: str = "admin") -> Dict[str, Any]:
    """Remove an IP address from the persistent allowlist."""
    norm_ip = (ip or "").strip()
    pol = _normalize_security_policy(store.security_policy)
    pol["allowed_ips"] = [x for x in pol["allowed_ips"] if x != norm_ip]
    meta = dict(pol.get("allowed_ip_meta") or {})
    meta.pop(norm_ip, None)
    pol["allowed_ip_meta"] = meta
    pol["updated_at"] = _now().isoformat()
    pol["updated_by"] = admin_email
    store.security_policy = _normalize_security_policy(pol)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "REMOVE_ALLOWED_IP",
        "resource_type": "SECURITY",
        "resource_id": norm_ip,
        "details": f"Removed IP {norm_ip} from allowlist.",
        "timestamp": _now(),
    })
    store.save_state()
    return get_security_policy()


def add_allowed_email(email: str, note: str = "Whitelisted developer/team email", admin_email: str = "admin") -> Dict[str, Any]:
    """Add an email address that bypasses regional/proxy locks across the platform."""
    norm_em = (email or "").strip().lower()
    if not norm_em or "@" not in norm_em:
        return get_security_policy()
    pol = _normalize_security_policy(store.security_policy)
    if norm_em not in pol["allowed_emails"]:
        pol["allowed_emails"].append(norm_em)
    meta = dict(pol.get("allowed_email_meta") or {})
    meta[norm_em] = {
        "note": (note or "").strip() or "Whitelisted developer/team email",
        "added_by": admin_email,
        "added_at": _now().isoformat(),
    }
    pol["allowed_email_meta"] = meta
    pol["updated_at"] = _now().isoformat()
    pol["updated_by"] = admin_email
    store.security_policy = _normalize_security_policy(pol)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "ALLOW_EMAIL",
        "resource_type": "SECURITY",
        "resource_id": norm_em,
        "details": f"Allowlisted email {norm_em}: {meta[norm_em]['note']}",
        "timestamp": _now(),
    })
    store.save_state()
    return get_security_policy()


def remove_allowed_email(email: str, admin_email: str = "admin") -> Dict[str, Any]:
    """Remove an email address from the persistent allowlist."""
    norm_em = (email or "").strip().lower()
    pol = _normalize_security_policy(store.security_policy)
    pol["allowed_emails"] = [x for x in pol["allowed_emails"] if x != norm_em]
    meta = dict(pol.get("allowed_email_meta") or {})
    meta.pop(norm_em, None)
    pol["allowed_email_meta"] = meta
    pol["updated_at"] = _now().isoformat()
    pol["updated_by"] = admin_email
    store.security_policy = _normalize_security_policy(pol)
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin_email,
        "action": "REMOVE_ALLOWED_EMAIL",
        "resource_type": "SECURITY",
        "resource_id": norm_em,
        "details": f"Removed email {norm_em} from allowlist.",
        "timestamp": _now(),
    })
    store.save_state()
    return get_security_policy()


def is_email_authorized_for_bypass(email: Optional[str]) -> bool:
    """Return True when email is in security_policy.allowed_emails or belongs to an active admin."""
    norm_em = (email or "").strip().lower()
    if not norm_em or "@" not in norm_em:
        return False
    pol = _normalize_security_policy(store.security_policy)
    if norm_em in set(pol.get("allowed_emails") or []):
        return True
    for u in (store.users or {}).values():
        if (u.get("email") or "").strip().lower() == norm_em and u.get("is_active", True):
            if u.get("role") in ("admin", "super_admin"):
                return True
    return False


def create_email_bypass_token(email: str, ttl_seconds: int = EMAIL_BYPASS_TTL_SECONDS) -> str:
    """Create an HMAC-signed stateless access bypass pass scoped to an authorized email."""
    norm_em = (email or "").strip().lower()
    exp = int(time.time()) + max(300, int(ttl_seconds or EMAIL_BYPASS_TTL_SECONDS))
    payload = base64.urlsafe_b64encode(f"{norm_em}|{exp}".encode("utf-8")).decode("ascii").rstrip("=")
    secret = str(settings.SECRET_KEY or "desijobs-bypass-key").encode("utf-8")
    sig = hmac.new(secret, payload.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def verify_email_bypass_token(token: Optional[str]) -> Optional[str]:
    """Validate HMAC pass token and confirm email remains allowlisted."""
    raw = (token or "").strip()
    if not raw or "." not in raw:
        return None
    try:
        payload, sig = raw.split(".", 1)
        secret = str(settings.SECRET_KEY or "desijobs-bypass-key").encode("utf-8")
        expected = hmac.new(secret, payload.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        padded = payload + "=" * (-len(payload) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        email, exp_str = decoded.rsplit("|", 1)
        if int(exp_str) < int(time.time()):
            return None
        if not is_email_authorized_for_bypass(email):
            return None
        return email.strip().lower()
    except Exception:
        return None


def issue_email_access_otp(email: str) -> str:
    """Generate a 6-digit one-time verification code valid for 15 minutes."""
    norm_em = (email or "").strip().lower()
    code = f"{secrets.randbelow(1000000):06d}"
    _EMAIL_ACCESS_OTPS[norm_em] = (code, time.time() + 900)
    return code


def verify_email_access_otp(email: str, code: str) -> bool:
    norm_em = (email or "").strip().lower()
    clean_code = (code or "").strip()
    entry = _EMAIL_ACCESS_OTPS.get(norm_em)
    if not entry:
        return False
    expected_code, exp_ts = entry
    if time.time() > exp_ts:
        _EMAIL_ACCESS_OTPS.pop(norm_em, None)
        return False
    if hmac.compare_digest(expected_code, clean_code):
        _EMAIL_ACCESS_OTPS.pop(norm_em, None)
        return True
    return False


def auto_allow_ip_for_authorized_email(email: Optional[str], ip: Optional[str]) -> bool:
    """Automatically allowlist current client IP when an authorized bypass email signs in or verifies."""
    norm_em = (email or "").strip().lower()
    norm_ip = (ip or "").strip()
    if not norm_ip or is_private_ip(norm_ip) or not is_email_authorized_for_bypass(norm_em):
        return False
    pol = _normalize_security_policy(store.security_policy)
    if norm_ip in set(pol["allowed_ips"]):
        return True
    add_allowed_ip(norm_ip, note=f"Auto-approved for {norm_em}", admin_email=norm_em)
    return True


async def resolve_request_country_code(request: Request, ip: str) -> str:
    """Resolve 2-letter ISO country code from Cloudflare headers, cache, or IP lookup."""
    cf_cc = (request.headers.get("cf-ipcountry") or "").strip().upper()
    if len(cf_cc) == 2 and cf_cc not in ("XX", "T1"):
        return cf_cc
    cached = (store.ip_geo_cache.get(ip) or {}).get("country_code") or ""
    cached_cc = str(cached).strip().upper()
    if len(cached_cc) == 2 and cached_cc not in ("LOCAL", "XX"):
        return cached_cc
    if not is_private_ip(ip):
        geo = await _fetch_and_cache_geo(ip, cf_cc)
        resolved_cc = str((geo or {}).get("country_code") or "").strip().upper()
        if len(resolved_cc) == 2 and resolved_cc not in ("LOCAL", "XX"):
            return resolved_cc
    return ""


def _auto_ban_offending_ip(ip: str, reason: str, threat_flag: str, pol: Dict[str, Any]) -> None:
    """Automatically ban a confirmed VPN/Proxy/Datacenter/Scanner IP and invalidate Edge policy cache."""
    norm_ip = (ip or "").strip()
    if not norm_ip or is_private_ip(norm_ip) or norm_ip in set(pol.get("allowed_ips") or []):
        return
    now_iso = _now().isoformat()
    changed = False
    if norm_ip not in store.blocked_ips:
        store.blocked_ips[norm_ip] = {
            "ip": norm_ip,
            "reason": reason[:240],
            "blocked_by": "auto_anti_spy_shield",
            "blocked_at": now_iso,
        }
        pol_mut = dict(store.security_policy or {})
        pol_mut["updated_at"] = now_iso
        store.security_policy = pol_mut
        changed = True
    for prof in store.visitor_profiles.values():
        if prof.get("ip") == norm_ip:
            prof["is_suspicious"] = True
            prof["traffic_type"] = "suspicious"
            prof["risk_score"] = max(int(prof.get("risk_score") or 0), 85)
            flags = list(prof.get("threat_flags") or [])
            if threat_flag and threat_flag not in flags:
                flags.append(threat_flag)
                prof["threat_flags"] = flags[-10:]
            changed = True
    if changed:
        store.save_state(immediate=False, scope="all")


def sweep_and_block_vpn_datacenter(admin_email: str = "admin") -> Dict[str, Any]:
    """Sweep all cached telemetry profiles and auto-block VPN, Proxy & Datacenter IPs (leaving home ISPs open)."""
    pol = _normalize_security_policy(store.security_policy)
    allowed_set = set(pol.get("allowed_ips") or [])
    now_iso = _now().isoformat()
    added_count = 0

    for prof in store.visitor_profiles.values():
        ip = str(prof.get("ip") or "").strip()
        if not ip or is_private_ip(ip) or ip in allowed_set or prof.get("user_role") in ("admin", "super_admin"):
            continue
        geo_like = {"isp": prof.get("isp"), "org": prof.get("org"), "asn": prof.get("asn")}
        matched_kw = _match_blocked_isp(geo_like, pol)
        is_vpn_or_dc = bool(prof.get("proxy") or prof.get("hosting") or matched_kw)
        if is_vpn_or_dc:
            prof["is_suspicious"] = True
            prof["traffic_type"] = "suspicious"
            prof["risk_score"] = max(int(prof.get("risk_score") or 0), 85)
            label = f"Blocked VPN/Datacenter ({prof.get('isp') or matched_kw or 'Proxy'})"
            flags = list(prof.get("threat_flags") or [])
            if label not in flags:
                flags.append(label)
                prof["threat_flags"] = flags[-10:]
            if ip not in store.blocked_ips:
                store.blocked_ips[ip] = {
                    "ip": ip,
                    "reason": label,
                    "blocked_by": admin_email,
                    "blocked_at": now_iso,
                }
                added_count += 1

    pol_updated = update_security_policy(
        {"block_proxy_vpn": True, "block_datacenter_vpn": True, "auto_ban_vpn_ips": True},
        admin_email=admin_email,
    )
    return {"newly_blocked_ips": added_count, "security_policy": pol_updated}


async def check_ip_access(
    ip: str,
    ua: str = "",
    cf_country: str = "",
    cf_asn: str = "",
    cf_org: str = "",
    path: str = "/",
) -> Dict[str, Any]:
    """Real-time Edge IP/ASN/ISP verification + automatic VPN/Datacenter ban before SSR HTML render."""
    norm_ip = (ip or "").strip()
    pol = _normalize_security_policy(store.security_policy)
    if not norm_ip or is_private_ip(norm_ip):
        return {"allowed": True, "reason": "local"}
    if norm_ip in set(pol["allowed_ips"]):
        return {"allowed": True, "reason": "allowed_ip"}
    if norm_ip in store.blocked_ips:
        reason = (store.blocked_ips[norm_ip] or {}).get("reason") or pol["block_message"]
        return {"allowed": False, "reason": "ip_blocked", "message": str(reason)}

    ua_str = (ua or "").strip()
    if is_trusted_search_crawler(ua_str, pol):
        return {"allowed": True, "reason": "trusted_crawler"}

    cf_cc = (cf_country or "").strip().upper()
    if pol.get("auto_ban_vpn_ips", False) and cf_cc == "T1":
        _auto_ban_offending_ip(norm_ip, "Auto-blocked Tor exit node", "Tor exit node", pol)
    if pol.get("block_proxy_vpn") and cf_cc == "T1":
        return {"allowed": False, "reason": "proxy_blocked:tor", "message": pol["proxy_block_message"]}

    edge_geo = {"isp": cf_org, "org": cf_org, "asn": cf_asn}
    edge_kw = _match_blocked_isp(edge_geo, pol)
    if (pol.get("block_proxy_vpn") or pol.get("block_datacenter_vpn")) and edge_kw:
        msg_reason = f"Auto-blocked VPN/Datacenter ISP ({cf_org or edge_kw})"
        if pol.get("auto_ban_vpn_ips", False):
            _auto_ban_offending_ip(norm_ip, msg_reason, f"Blocked Datacenter/VPN ({edge_kw})", pol)
        return {"allowed": False, "reason": f"isp_blocked:{edge_kw}", "message": pol["proxy_block_message"]}

    if pol.get("block_scraper_bots"):
        bot_hit, bot_msg, bot_reason = _match_blocked_bot(ua_str, edge_geo, pol)
        if bot_hit:
            if pol.get("auto_ban_scanners", False):
                _auto_ban_offending_ip(norm_ip, f"Auto-blocked scraper/bot ({bot_reason})", bot_reason, pol)
            return {"allowed": False, "reason": bot_reason, "message": bot_msg}

    if pol.get("auto_ban_scanners", False) and SUSPICIOUS_PATH_PATTERNS.search(path or ""):
        _auto_ban_offending_ip(norm_ip, f"Auto-blocked recon probe ({path})", f"Suspicious path probe ({path})", pol)
        return {"allowed": False, "reason": "scanner_probe", "message": pol["block_message"]}

    geo: Optional[Dict[str, Any]] = None
    need_geo = bool(
        pol.get("block_proxy_vpn")
        or pol.get("block_datacenter_vpn")
        or pol.get("geo_restriction_enabled")
        or (pol.get("block_scraper_bots") and pol.get("blocked_bot_isps"))
    )
    if need_geo:
        cached_geo = store.ip_geo_cache.get(norm_ip)
        geo = cached_geo if (cached_geo and cached_geo.get("resolved")) else await _fetch_and_cache_geo(norm_ip, cf_cc)
        isp_kw = _match_blocked_isp(geo, pol)
        is_vpn_dc = bool(
            (pol.get("block_proxy_vpn") and (geo.get("proxy") or (isp_kw is not None)))
            or (pol.get("block_datacenter_vpn") and (geo.get("hosting") or (isp_kw is not None)))
        )
        if is_vpn_dc:
            isp_lbl = geo.get("isp") or isp_kw or ("Proxy/VPN" if geo.get("proxy") else "Datacenter")
            if pol.get("auto_ban_vpn_ips", False):
                _auto_ban_offending_ip(norm_ip, f"Auto-blocked VPN/Datacenter ({isp_lbl})", f"VPN/Datacenter IP ({isp_lbl})", pol)
            return {"allowed": False, "reason": "proxy_blocked:vpn_datacenter", "message": pol["proxy_block_message"]}

    if pol["geo_restriction_enabled"]:
        cc = (
            cf_cc
            if (len(cf_cc) == 2 and cf_cc not in ("XX", "T1"))
            else str((geo or {}).get("country_code") or "").strip().upper()
        )
        allowed_countries = set(pol["allowed_countries"])
        if allowed_countries and cc and cc not in allowed_countries:
            if pol.get("auto_ban_non_us_ips", False):
                _auto_ban_offending_ip(norm_ip, f"Auto-blocked outside USA ({cc})", f"Geo Blocked ({cc})", pol)
            return {"allowed": False, "reason": f"country_blocked:{cc}", "message": pol["block_message"]}

    return {"allowed": True, "reason": "ok"}


def should_throttle_blocked_telemetry(ip: str, window_seconds: float = 60.0) -> bool:
    """Rate-limit telemetry writes for already-blocked IPs so flood retries cost zero CPU/DB."""
    norm_ip = (ip or "").strip()
    if not norm_ip:
        return True
    now_mono = time.monotonic()
    last_ts = _BLOCKED_LOG_THROTTLE.get(norm_ip, 0.0)
    if (now_mono - last_ts) < window_seconds:
        return True
    _BLOCKED_LOG_THROTTLE[norm_ip] = now_mono
    if len(_BLOCKED_LOG_THROTTLE) > 2000:
        cutoff = now_mono - window_seconds
        stale = [k for k, ts in _BLOCKED_LOG_THROTTLE.items() if ts < cutoff]
        for k in stale[:500]:
            _BLOCKED_LOG_THROTTLE.pop(k, None)
    return False


async def record_edge_block_event(
    ip: str,
    cf_country: str = "",
    cf_asn: str = "",
    cf_org: str = "",
    reason: str = "geo_blocked",
    path: str = "/",
    ua: str = "",
) -> Dict[str, Any]:
    """Record deduplicated Cloudflare Edge 403 block in telemetry so Admin sees all auto-blocked traffic."""
    norm_ip = (ip or "").strip()
    if not norm_ip or is_private_ip(norm_ip):
        return {"ok": True, "skipped": True}
    pol = _normalize_security_policy(store.security_policy)
    if norm_ip in set(pol["allowed_ips"]):
        return {"ok": True, "skipped": "allowed"}

    if should_throttle_blocked_telemetry(norm_ip, window_seconds=120.0):
        return {"ok": True, "throttled": True}

    now = _now()
    cc = (cf_country or "").strip().upper()
    ua_info = parse_user_agent(ua)
    geo, _ = get_cached_geo(norm_ip, cc)
    if not geo.get("resolved"):
        geo_fetched = await _fetch_and_cache_geo(norm_ip, cc)
        if geo_fetched:
            geo = geo_fetched

    isp_val = (cf_org or "").strip() or geo.get("isp") or "Unknown"
    country_lbl = geo.get("country") or cc or "Unknown"
    country_code = (geo.get("country_code") or cc or "").upper()
    city_lbl = geo.get("city") or "Unknown"
    label = f"Edge Blocked ({reason or country_code or 'Policy'})"

    prof = store.visitor_profiles.get(norm_ip)
    if not prof:
        prof = {
            "visitor_id": norm_ip,
            "ip": norm_ip,
            "country": country_lbl,
            "country_code": country_code,
            "region": geo.get("region") or "",
            "city": city_lbl,
            "isp": isp_val,
            "org": cf_org or geo.get("org") or "",
            "asn": (f"AS{cf_asn}" if cf_asn else "") or geo.get("asn") or "",
            "hosting": bool(geo.get("hosting", False)),
            "proxy": bool(geo.get("proxy", False)),
            "user_agent": (ua or "")[:300],
            "browser": ua_info["browser"],
            "os": ua_info["os"],
            "bot_name": ua_info["bot_name"],
            "traffic_type": "suspicious",
            "is_bot": bool(ua_info["is_crawler"] or ua_info["is_automation_tool"]),
            "is_suspicious": True,
            "risk_score": 85,
            "threat_flags": [label],
            "user_id": None,
            "user_name": None,
            "user_email": None,
            "user_role": None,
            "session_id": None,
            "first_seen_at": now.isoformat(),
            "last_seen_at": now.isoformat(),
            "active_seconds": 0,
            "current_path": (path or "/")[:200],
            "referrer": None,
            "page_views_count": 0,
            "request_count": 1,
            "visited_pages": [{"path": (path or "/")[:200], "timestamp": now.isoformat()}],
        }
        store.visitor_profiles[norm_ip] = prof
    else:
        prof["last_seen_at"] = now.isoformat()
        prof["request_count"] = int(prof.get("request_count", 0)) + 1
        prof["is_suspicious"] = True
        prof["traffic_type"] = "suspicious"
        prof["risk_score"] = max(int(prof.get("risk_score") or 0), 85)
        if isp_val and prof.get("isp") in (None, "", "Unknown", "Resolving..."):
            prof["isp"] = isp_val
        flags = list(prof.get("threat_flags") or [])
        if label not in flags:
            flags.append(label)
            prof["threat_flags"] = flags[-10:]

    is_vpn_reason = any(k in (reason or "").lower() for k in ("proxy", "vpn", "datacenter", "isp_blocked", "tor"))
    is_geo_reason = "country_blocked" in (reason or "").lower() or "non_us" in (reason or "").lower()
    if (is_vpn_reason and pol.get("auto_ban_vpn_ips", False)) or (is_geo_reason and pol.get("auto_ban_non_us_ips", False)):
        _auto_ban_offending_ip(norm_ip, label, label, pol)
    else:
        _throttled_save(force=False)
    return {"ok": True, "ip": norm_ip, "blocked_recorded": True}


async def evaluate_request_access(
    request: Request,
    ip: str,
    user_payload: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, str]:
    """
    Evaluate whether an incoming request should be blocked by IP blocklist, proxy/VPN/Tor/Datacenter detection,
    bot/ISP/scanner rules, or non-US geo policy. Allowlisted IPs & Admin JWTs bypass cleanly.
    Returns (is_blocked, detail_message, reason_code).
    """
    norm_ip = (ip or "").strip()
    if not norm_ip or is_private_ip(norm_ip):
        return (False, "", "")
    if user_payload and (
        user_payload.get("role") in ("admin", "super_admin")
        or is_email_authorized_for_bypass(user_payload.get("email"))
    ):
        return (False, "", "")
    pass_tok = request.cookies.get(EMAIL_BYPASS_COOKIE_NAME) or request.headers.get("x-desi-access-pass")
    if pass_tok and verify_email_bypass_token(pass_tok):
        return (False, "", "")

    pol = _normalize_security_policy(store.security_policy)
    if norm_ip in set(pol["allowed_ips"]):
        return (False, "", "")

    if norm_ip in store.blocked_ips:
        reason = (store.blocked_ips[norm_ip] or {}).get("reason") or pol["block_message"]
        return (True, str(reason), "ip_blocked")

    ua = (request.headers.get("user-agent") or "")
    cf_cc = (request.headers.get("cf-ipcountry") or "").strip().upper()
    req_path = request.url.path or "/"

    # Never block verified Search / AI Search Engine crawlers (Googlebot, Bingbot, GPTBot, PerplexityBot, ClaudeBot) on public GET/HEAD reads
    if request.method in ("GET", "HEAD") and is_trusted_search_crawler(ua, pol):
        return (False, "", "")

    if pol.get("auto_ban_scanners", False) and SUSPICIOUS_PATH_PATTERNS.search(req_path):
        _auto_ban_offending_ip(norm_ip, f"Auto-blocked recon probe ({req_path})", f"Suspicious probe ({req_path})", pol)
        return (True, pol["block_message"], "scanner_probe")

    # Immediate Tor / anonymized proxy header block
    if pol.get("block_proxy_vpn") and cf_cc == "T1":
        if pol.get("auto_ban_vpn_ips", False):
            _auto_ban_offending_ip(norm_ip, "Auto-blocked Tor exit node", "Tor exit node", pol)
        return (True, pol["proxy_block_message"], "proxy_blocked:tor")

    geo: Optional[Dict[str, Any]] = None
    need_geo_check = bool(pol.get("block_proxy_vpn") or pol.get("block_datacenter_vpn") or (pol.get("block_scraper_bots") and pol.get("blocked_bot_isps")))
    if need_geo_check:
        cached_geo = store.ip_geo_cache.get(norm_ip)
        geo = cached_geo if (cached_geo and cached_geo.get("resolved")) else await _fetch_and_cache_geo(norm_ip, cf_cc)
        isp_kw = _match_blocked_isp(geo, pol)
        if pol.get("block_proxy_vpn") and (geo.get("proxy") or isp_kw is not None):
            isp_lbl = geo.get("isp") or isp_kw or "Proxy/VPN"
            if pol.get("auto_ban_vpn_ips", False):
                _auto_ban_offending_ip(norm_ip, f"Auto-blocked VPN/Proxy ({isp_lbl})", f"VPN/Proxy ({isp_lbl})", pol)
            return (True, pol["proxy_block_message"], "proxy_blocked:vpn_proxy")
        if pol.get("block_datacenter_vpn") and (geo.get("hosting") or isp_kw is not None):
            isp_lbl = geo.get("isp") or isp_kw or "Datacenter"
            if pol.get("auto_ban_vpn_ips", False):
                _auto_ban_offending_ip(norm_ip, f"Auto-blocked Datacenter VPN ({isp_lbl})", f"Datacenter ({isp_lbl})", pol)
            return (True, pol["proxy_block_message"], "proxy_blocked:datacenter_vpn")

    if pol.get("block_scraper_bots"):
        # Fast path: check UA and ISP against bot/scraper rules
        bot_hit, bot_msg, bot_reason = _match_blocked_bot(ua, geo, pol)
        if bot_hit:
            if pol.get("auto_ban_scanners", False):
                _auto_ban_offending_ip(norm_ip, f"Auto-blocked bot/scraper ({bot_reason})", bot_reason, pol)
            return (True, bot_msg, bot_reason)

    if pol["geo_restriction_enabled"]:
        cc = (
            cf_cc
            if (len(cf_cc) == 2 and cf_cc not in ("XX", "T1"))
            else (str((geo or {}).get("country_code") or "").strip().upper() if geo else await resolve_request_country_code(request, norm_ip))
        )
        allowed_countries = set(pol["allowed_countries"])
        if allowed_countries and cc and cc not in allowed_countries:
            if pol.get("auto_ban_non_us_ips", False):
                _auto_ban_offending_ip(norm_ip, f"Auto-blocked outside USA ({cc})", f"Geo Blocked ({cc})", pol)
            return (True, pol["block_message"], f"country_blocked:{cc}")

    return (False, "", "")


async def record_cookie_consent(
    request: Request,
    choice: str,
    visitor_id: Optional[str] = None,
    path: str = "/",
    user_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Record visitor's cookie choice ('reject' | 'accept' | 'accept_all') AND trace IP, Country, City & ISP
    even when the visitor clicks Reject.
    """
    norm_choice = choice if choice in ("reject", "accept", "accept_all") else "accept"
    now = _now()
    stats = await record_telemetry_event(
        request=request,
        path=path or "/",
        visitor_id=visitor_id,
        event_type="pageview",
        user_payload=user_payload,
        source="frontend",
        status_code=200,
    )
    visitor_key = stats["visitor_id"]
    prof = store.visitor_profiles.get(visitor_key) or {}
    prof["cookie_consent"] = norm_choice
    prof["cookie_consent_at"] = now.isoformat()

    event_row = {
        "id": f"ck_{uuid.uuid4().hex[:10]}",
        "visitor_id": visitor_key,
        "choice": norm_choice,
        "ip": prof.get("ip", extract_client_ip(request)),
        "country": prof.get("country", "Unknown"),
        "country_code": prof.get("country_code", ""),
        "city": prof.get("city", "Unknown"),
        "isp": prof.get("isp", "Unknown"),
        "traffic_type": prof.get("traffic_type", "human"),
        "path": (path or "/")[:200],
        "user_id": prof.get("user_id"),
        "user_name": prof.get("user_name"),
        "user_email": prof.get("user_email"),
        "browser": prof.get("browser"),
        "os": prof.get("os"),
        "timestamp": now.isoformat(),
    }
    store.cookie_consents.append(event_row)
    if len(store.cookie_consents) > 500:
        store.cookie_consents = store.cookie_consents[-500:]

    _throttled_save(force=False)
    return {
        "ok": True,
        "choice": norm_choice,
        "visitor_id": visitor_key,
        "ip": event_row["ip"],
        "country": event_row["country"],
        "city": event_row["city"],
        "isp": event_row["isp"],
    }


def get_visitor_telemetry_detail(visitor_id: str) -> Optional[Dict[str, Any]]:
    prof = store.visitor_profiles.get(visitor_id)
    if not prof:
        return None
    now = _now()
    last_dt = _parse_dt(prof.get("last_seen_at"))
    seconds_ago = max(0, int((now - last_dt).total_seconds())) if last_dt else 999999
    is_live = seconds_ago <= LIVE_WINDOW_SECONDS
    status = (
        "active_now" if seconds_ago <= RECENT_ACTIVE_SECONDS
        else "live" if is_live
        else "idle" if seconds_ago <= 1800
        else "offline"
    )
    sid = prof.get("session_id")
    sess = store.sessions.get(sid) if sid else None
    session_active = bool(sess and sess.get("active"))
    idle_seconds_left = 0
    if sess and session_active:
        exp_dt = _parse_dt(sess.get("expires_idle_at"))
        if exp_dt:
            idle_seconds_left = max(0, int((exp_dt - now).total_seconds()))
    return {
        **prof,
        "visited_pages": list(prof.get("visited_pages") or []),
        "visited_pages_count": len(prof.get("visited_pages") or []),
        "is_live": is_live,
        "seconds_since_last_seen": seconds_ago,
        "presence_status": status,
        "session_active": session_active,
        "idle_logoff_seconds_left": idle_seconds_left,
        "is_ip_blocked": prof.get("ip") in store.blocked_ips,
        "is_ip_allowed": prof.get("ip") in set(_normalize_security_policy(store.security_policy)["allowed_ips"]),
    }


def build_admin_traffic_intelligence(
    visitor_page: int = 1,
    visitor_limit: int = 25,
    visitor_filter: str = "all",
    q: str = "",
    session_page: int = 1,
    session_limit: int = 25,
    consent_page: int = 1,
    consent_limit: int = 25,
    include_visited_pages: bool = False,
    viewer_ip: str = "",
    viewer_country: str = "",
) -> Dict[str, Any]:
    """
    Aggregate full real-time visitor telemetry, geo/ISP stats, bots, suspicious threats,
    active sessions with 30-min idle countdown, and Force Logoff controls (paginated).
    """
    now = _now()
    sweep_idle_sessions(now)

    visitors_all: List[Dict[str, Any]] = []
    live_count = 0
    active_human_count = 0
    bot_count = 0
    suspicious_count = 0
    country_counts: Dict[str, int] = defaultdict(int)
    city_counts: Dict[str, int] = defaultdict(int)
    isp_counts: Dict[str, int] = defaultdict(int)
    page_counts: Dict[str, int] = defaultdict(int)

    q_clean = (q or "").strip().lower()
    v_filter = (visitor_filter or "all").strip().lower()
    norm_pol = _normalize_security_policy(store.security_policy)
    eff_timeout_mins = _effective_session_timeout_minutes()
    allowed_ip_set = set(norm_pol["allowed_ips"])

    for prof in store.visitor_profiles.values():
        last_dt = _parse_dt(prof.get("last_seen_at"))
        logged_off_dt = _parse_dt(prof.get("explicit_logged_off_at"))
        explicitly_logged_off = bool(
            logged_off_dt and (not last_dt or logged_off_dt >= last_dt or (last_dt - logged_off_dt).total_seconds() <= 15)
        )
        seconds_ago = max(0, int((now - last_dt).total_seconds())) if last_dt else 999999
        is_live = (not explicitly_logged_off) and (seconds_ago <= LIVE_WINDOW_SECONDS)
        status = (
            "offline" if explicitly_logged_off
            else "active_now" if seconds_ago <= RECENT_ACTIVE_SECONDS
            else "live" if is_live
            else "idle" if seconds_ago <= 1800
            else "offline"
        )

        sid = prof.get("session_id")
        sess = store.sessions.get(sid) if sid else None
        session_active = bool(sess and sess.get("active"))
        idle_seconds_left = 0
        if sess and session_active and eff_timeout_mins > 0:
            exp_dt = _parse_dt(sess.get("expires_idle_at"))
            if exp_dt:
                idle_seconds_left = max(0, int((exp_dt - now).total_seconds()))

        if is_live:
            live_count += 1
        ttype = prof.get("traffic_type", "human")
        if ttype == "suspicious":
            suspicious_count += 1
        elif ttype == "bot":
            bot_count += 1
        elif is_live:
            active_human_count += 1

        c_name = prof.get("country") or "Unknown"
        city_name = prof.get("city") or "Unknown"
        isp_name = prof.get("isp") or "Unknown"
        country_counts[c_name] += 1
        if city_name != "Unknown":
            city_counts[f"{city_name}, {prof.get('country_code') or c_name}"] += 1
        if isp_name not in ("Unknown", "Resolving..."):
            isp_counts[isp_name] += 1
        trail = prof.get("visited_pages") or []
        for vp in trail:
            p = vp.get("path")
            if p:
                page_counts[p] += 1

        # Apply filter & search before pagination
        if v_filter == "live" and not is_live:
            continue
        if v_filter == "logged_in" and not prof.get("user_id"):
            continue
        if v_filter == "suspicious" and not prof.get("is_suspicious"):
            continue
        if v_filter == "bot" and not prof.get("is_bot"):
            continue
        if v_filter == "human" and (prof.get("is_bot") or prof.get("is_suspicious")):
            continue

        if q_clean:
            hay = " ".join(
                str(x)
                for x in [
                    prof.get("ip"),
                    prof.get("country"),
                    prof.get("city"),
                    prof.get("isp"),
                    prof.get("user_name"),
                    prof.get("user_email"),
                    prof.get("current_path"),
                    prof.get("browser"),
                    prof.get("bot_name"),
                    *(prof.get("threat_flags") or []),
                ]
                if x
            ).lower()
            if q_clean not in hay:
                continue

        slim_trail = trail[-10:] if include_visited_pages else trail[-3:]
        v_ip = prof.get("ip") or ""
        v_allowed = v_ip in allowed_ip_set
        v_blocked = v_ip in store.blocked_ips
        v_trusted_crawler = bool(
            prof.get("is_bot")
            and is_trusted_search_crawler(prof.get("user_agent") or "", norm_pol)
        )
        v_pol_hit = False
        block_label = ""
        if v_blocked:
            block_label = "IP BLOCKED"
        elif not v_allowed and not v_trusted_crawler:
            geo_like = {"isp": prof.get("isp"), "org": prof.get("org"), "asn": prof.get("asn")}
            v_cc = str(prof.get("country_code") or "").strip().upper()
            allowed_cc_set = set(norm_pol.get("allowed_countries") or ["US"])
            if (
                (norm_pol.get("block_proxy_vpn") and prof.get("proxy"))
                or (norm_pol.get("block_datacenter_vpn") and prof.get("hosting"))
                or ((norm_pol.get("block_proxy_vpn") or norm_pol.get("block_datacenter_vpn")) and _match_blocked_isp(geo_like, norm_pol) is not None)
            ):
                v_pol_hit = True
                block_label = "VPN / PROXY BLOCKED"
            elif norm_pol.get("block_scraper_bots") and _match_blocked_bot(prof.get("user_agent") or "", geo_like, norm_pol)[0]:
                v_pol_hit = True
                block_label = "BOT POLICY BLOCKED"
            elif (
                norm_pol.get("geo_restriction_enabled")
                and len(v_cc) == 2
                and v_cc not in ("LOCAL", "XX")
                and allowed_cc_set
                and v_cc not in allowed_cc_set
            ):
                v_pol_hit = True
                block_label = f"GEO BLOCKED ({v_cc})"

        if v_filter == "blocked" and not (v_blocked or v_pol_hit):
            continue

        visitors_all.append({
            **prof,
            "visited_pages": slim_trail,
            "visited_pages_count": len(trail),
            "is_live": is_live,
            "seconds_since_last_seen": seconds_ago,
            "presence_status": status,
            "session_active": session_active,
            "idle_logoff_seconds_left": idle_seconds_left,
            "is_ip_blocked": v_blocked,
            "is_ip_allowed": v_allowed,
            "is_policy_blocked": v_pol_hit,
            "is_trusted_crawler": v_trusted_crawler,
            "block_label": block_label,
        })

    visitors_all.sort(key=lambda x: _parse_dt(x.get("last_seen_at")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    paged_visitors, visitors_meta = paginate_items(visitors_all, visitor_page, visitor_limit)

    # Sessions list (active & recently terminated/expired)
    sessions_all: List[Dict[str, Any]] = []
    active_sessions_count = 0
    for sess in store.sessions.values():
        is_act = bool(sess.get("active"))
        idle_left = 0
        if is_act and eff_timeout_mins > 0:
            active_sessions_count += 1
            exp_dt = _parse_dt(sess.get("expires_idle_at"))
            if exp_dt:
                idle_left = max(0, int((exp_dt - now).total_seconds()))
        elif is_act:
            active_sessions_count += 1
        if q_clean:
            s_hay = " ".join(
                str(x)
                for x in [
                    sess.get("user_name"),
                    sess.get("user_email"),
                    sess.get("ip"),
                    sess.get("country"),
                    sess.get("city"),
                    sess.get("isp"),
                    sess.get("terminated_reason"),
                ]
                if x
            ).lower()
            if q_clean not in s_hay:
                continue
        sessions_all.append({
            **sess,
            "idle_logoff_seconds_left": idle_left,
            "timeout_minutes": eff_timeout_mins,
            "persistent_sessions_enabled": bool(norm_pol.get("persistent_sessions_enabled", True)),
        })
    sessions_all.sort(
        key=lambda x: (1 if x.get("active") else 0, _parse_dt(x.get("last_activity_at")) or datetime.min.replace(tzinfo=timezone.utc)),
        reverse=True,
    )
    paged_sessions, sessions_meta = paginate_items(sessions_all, session_page, session_limit)

    def _top_list(d: Dict[str, int], limit: int = 8) -> List[Dict[str, Any]]:
        return [{"name": k, "count": v} for k, v in sorted(d.items(), key=lambda kv: -kv[1])[:limit]]

    cookie_stats = {"reject": 0, "accept": 0, "accept_all": 0, "pending": 0, "total_responses": 0}
    for prof in store.visitor_profiles.values():
        ch = prof.get("cookie_consent")
        if ch in ("reject", "accept", "accept_all"):
            cookie_stats[ch] += 1
            cookie_stats["total_responses"] += 1
        else:
            cookie_stats["pending"] += 1

    consents_all = list(reversed(store.cookie_consents))
    paged_consents, consents_meta = paginate_items(consents_all, consent_page, consent_limit)

    return {
        "summary": {
            "total_tracked_visitors": len(store.visitor_profiles),
            "filtered_visitors": len(visitors_all),
            "live_visitors": live_count,
            "live_humans": active_human_count,
            "bot_visitors": bot_count,
            "suspicious_visitors": suspicious_count,
            "active_logged_in_sessions": active_sessions_count,
            "blocked_ips_count": len(store.blocked_ips),
            "allowed_ips_count": len(allowed_ip_set),
            "persistent_sessions_enabled": bool(norm_pol.get("persistent_sessions_enabled", True)),
            "idle_timeout_minutes": eff_timeout_mins,
            "total_visits": int(store.visits.get("total_visits", 0)),
            "unique_visitors": len(store.visits.get("unique_visitor_ids", [])),
        },
        "cookie_stats": cookie_stats,
        "cookie_consents": paged_consents,
        "consents_pagination": consents_meta,
        "cookie_config": get_cookie_config(),
        "security_policy": get_security_policy(),
        "viewer_ip": viewer_ip,
        "viewer_country": viewer_country,
        "visitors": paged_visitors,
        "visitors_pagination": visitors_meta,
        "sessions": paged_sessions,
        "sessions_pagination": sessions_meta,
        "blocked_ips": list(store.blocked_ips.values()),
        "top_countries": _top_list(country_counts),
        "top_cities": _top_list(city_counts),
        "top_isps": _top_list(isp_counts),
        "top_pages": _top_list(page_counts, 10),
        "generated_at": now.isoformat(),
        "timezone_meta": __import__("app.core.timezone_utils", fromlist=["get_portal_time_meta"]).get_portal_time_meta(),
    }
