import asyncio
import ipaddress
import json
import logging
import time
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from app.core.security import get_password_hash
from app.core.config import settings
from app.core.database import db_manager

logger = logging.getLogger(__name__)

STORE_FILE_PATH = Path(__file__).resolve().parents[2] / "data" / "store_state.json"

DATETIME_KEYS = {"created_at", "updated_at", "timestamp", "applied_at", "closed_at", "last_message_at"}


def _serialize_value(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, dict):
        return {k: _serialize_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_serialize_value(v) for v in val]
    return val


def _deserialize_value(val: Any, key: Optional[str] = None) -> Any:
    if isinstance(val, str) and key in DATETIME_KEYS:
        try:
            return datetime.fromisoformat(val)
        except Exception:
            return val
    if isinstance(val, dict):
        return {k: _deserialize_value(v, k) for k, v in val.items()}
    if isinstance(val, list):
        return [_deserialize_value(v, key) for v in val]
    return val


def _default_visits() -> Dict[str, Any]:
    return {
        "total_visits": 0,
        "unique_visitor_ids": [],
        "known_visitor_keys": [],
        "known_user_ids": [],
        "known_ips": [],
        "daily": {},
        "recent": [],
        "session_dedup_v1": True,
        "session_dedup_v2": True,
    }


def _canonical_identity_from_profile(vid: str, visitor_profiles: Optional[Dict[str, Dict[str, Any]]]) -> tuple[str, str, str]:
    """Return (canonical_id, user_id, ip) for a stored visitor_id using profile telemetry."""
    prof = (visitor_profiles or {}).get(vid) or {}
    uid = str(prof.get("user_id") or "").strip()
    ip = str(prof.get("ip") or "").strip()
    is_pub_ip = False
    if ip and ip not in ("unknown", "testclient"):
        try:
            ip_obj = ipaddress.ip_address(ip)
            is_pub_ip = not (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved)
        except ValueError:
            is_pub_ip = False
    if uid:
        return f"uid:{uid}", uid, ip if is_pub_ip else ""
    if is_pub_ip:
        return f"ip:{ip}", "", ip
    return vid, "", ""


def reconcile_inflated_visit_counts(
    visits: Dict[str, Any],
    visitor_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """
    Idempotent reconciliation for historical pageview & multi-tab/incognito inflation:
    collapses multi-page navigations and multi-tab visits from the same user or public IP
    into canonical visitor sessions per day and all-time.
    """
    if not isinstance(visits, dict) or visits.get("session_dedup_v2"):
        return False

    known_vkeys = list(dict.fromkeys(visits.get("known_visitor_keys") or visits.get("unique_visitor_ids") or []))
    known_users = list(dict.fromkeys(visits.get("known_user_ids") or []))
    known_ips = list(dict.fromkeys(visits.get("known_ips") or []))
    canonical_all = []
    seen_canon_all = set()

    for vid in list(visits.get("unique_visitor_ids") or []):
        canon, uid, ip = _canonical_identity_from_profile(vid, visitor_profiles)
        if vid not in known_vkeys:
            known_vkeys.append(vid)
        if uid and uid not in known_users:
            known_users.append(uid)
        if ip and ip not in known_ips:
            known_ips.append(ip)
        if canon not in seen_canon_all:
            seen_canon_all.add(canon)
            canonical_all.append(canon)

    daily = visits.setdefault("daily", {})
    sum_daily = 0
    for day_key, entry in daily.items():
        if not isinstance(entry, dict):
            continue
        day_canon = []
        seen_day_canon = set()
        seen_vkeys = list(dict.fromkeys(entry.get("seen_visitor_keys") or []))
        seen_uids = list(dict.fromkeys(entry.get("seen_user_ids") or []))
        seen_ips = list(dict.fromkeys(entry.get("seen_ips") or []))

        for vid in list(entry.get("unique_ids") or []):
            canon, uid, ip = _canonical_identity_from_profile(vid, visitor_profiles)
            if vid not in seen_vkeys:
                seen_vkeys.append(vid)
            if uid and uid not in seen_uids:
                seen_uids.append(uid)
            if ip and ip not in seen_ips:
                seen_ips.append(ip)
            if canon not in seen_day_canon:
                seen_day_canon.add(canon)
                day_canon.append(canon)
            if canon not in seen_canon_all:
                seen_canon_all.add(canon)
                canonical_all.append(canon)
            if uid and uid not in known_users:
                known_users.append(uid)
            if ip and ip not in known_ips:
                known_ips.append(ip)

        entry["unique_ids"] = day_canon
        entry["seen_visitor_keys"] = seen_vkeys
        entry["seen_user_ids"] = seen_uids
        entry["seen_ips"] = seen_ips
        entry["visits"] = len(day_canon)
        sum_daily += len(day_canon)

    visits["unique_visitor_ids"] = canonical_all
    visits["known_visitor_keys"] = known_vkeys
    visits["known_user_ids"] = known_users
    visits["known_ips"] = known_ips
    visits["total_visits"] = max(len(canonical_all), sum_daily)
    visits["session_dedup_v1"] = True
    visits["session_dedup_v2"] = True
    return True


def _default_cookie_config() -> Dict[str, Any]:
    return {
        "enabled": True,
        "title": "Cookie Preferences",
        "message": "We use essential cookies to keep Desi Jobs secure and analytics to improve US job matching.",
        "reject_label": "Reject",
        "accept_label": "Accept",
        "accept_all_label": "Accept All",
        "privacy_url": "/privacy-policy",
        "hide_pill_until_hover": True,
        "pill_label": "Cookies",
        "corner_hover_zone_px": 120,
    }


DEFAULT_SPY_AND_VPN_ISPS = [
    "facebook, inc.",
    "hosthatch",
    "coloup",
    "m247",
    "datacamp",
    "orion network",
    "digitalocean",
    "ovh",
    "hetzner",
    "vultr",
    "linode",
    "akamai connected",
    "choopa",
    "contabo",
    "leaseweb",
    "scaleway",
    "ionos",
    "clouvider",
    "stark industries",
    "tzulo",
    "quadranet",
    "psychz",
    "multacom",
    "frantech",
    "buyvm",
    "zenlayer",
    "nordvpn",
    "protonvpn",
    "mullvad",
    "surfshark",
    "expressvpn",
    "private internet access",
    "cyberghost",
    "ipvanish",
    "windscribe",
    "torguard",
    "brightdata",
    "luminati",
    "oxylabs",
    "smartproxy",
    "amazon technologies",
    "google cloud",
    "microsoft azure",
    "oracle cloud",
    "alibaba",
    "tencent",
]


def _default_security_policy() -> Dict[str, Any]:
    return {
        "geo_restriction_enabled": False,
        "allowed_countries": ["US"],
        "allowed_ips": [],
        "allowed_ip_meta": {},
        "allowed_emails": [],
        "allowed_email_meta": {},
        "block_message": "Access to Desi Jobs is currently restricted to authorized regions and approved IP addresses.",
        "proxy_block_message": "Access via Proxy, VPN, Tor, or anonymized datacenter network is blocked by Desi Jobs security policy.",
        "block_proxy_vpn": True,
        "block_datacenter_vpn": True,
        "auto_ban_vpn_ips": False,
        "auto_ban_non_us_ips": False,
        "auto_ban_scanners": False,
        "persistent_sessions_enabled": True,
        "session_idle_timeout_minutes": 0,
        "block_scraper_bots": True,
        "block_automation_tools": True,
        "ignore_bot_visits_in_analytics": True,
        "blocked_bot_agents": [
            "meta-externalagent",
            "meta-externalfetcher",
            "meta-webindexer",
            "facebookbot",
            "bytespider",
            "ahrefsbot",
            "semrushbot",
            "mj12bot",
            "dotbot",
            "petalbot",
            "blexbot",
            "dataforseobot",
            "ccbot",
            "sogou",
            "amazonbot",
        ],
        "blocked_bot_isps": list(DEFAULT_SPY_AND_VPN_ISPS),
        "updated_at": None,
        "updated_by": None,
    }


def _default_monetization_config() -> Dict[str, Any]:
    stripe_key = (settings.STRIPE_SECRET_KEY or "").strip()
    return {
        "portal_timezone": "America/New_York",
        "job_contact_free_visible": True,
        "wallet_enabled": True,
        "wallet_p2p_enabled": True,
        "wallet_topup_enabled": True,
        "wallet_pay_for_unlocks_enabled": True,
        "wallet_min_transfer_usd": 1.0,
        "wallet_max_transfer_usd": 500.0,
        "wallet_daily_transfer_limit_usd": 1000.0,
        "wallet_transfer_fee_pct": 0.0,
        "wallet_min_topup_usd": 5.0,
        "wallet_max_topup_usd": 500.0,
        "wallet_preset_amounts_usd": [10, 25, 50, 100],
        "wallet_welcome_bonus_usd": 0.0,
        "job_view_quota_enabled": True,
        "skill_based_free_jobs_enabled": True,
        "job_free_limit": settings.JOB_VIEW_BATCH_LIMIT,
        "category_free_preview_limit": 10,
        "job_unlock_price_usd": round(settings.STRIPE_PRICE_USD_CENTS / 100, 2),
        "job_cooldown_hours": settings.JOB_VIEW_COOLDOWN_HOURS,
        "job_cooldown_value": max(1, settings.JOB_VIEW_COOLDOWN_HOURS // 168) if settings.JOB_VIEW_COOLDOWN_HOURS >= 168 and settings.JOB_VIEW_COOLDOWN_HOURS % 168 == 0 else (max(1, settings.JOB_VIEW_COOLDOWN_HOURS // 24) if settings.JOB_VIEW_COOLDOWN_HOURS % 24 == 0 else settings.JOB_VIEW_COOLDOWN_HOURS),
        "job_cooldown_unit": "weeks" if settings.JOB_VIEW_COOLDOWN_HOURS >= 168 and settings.JOB_VIEW_COOLDOWN_HOURS % 168 == 0 else ("days" if settings.JOB_VIEW_COOLDOWN_HOURS > 0 and settings.JOB_VIEW_COOLDOWN_HOURS % 24 == 0 else "hours"),
        "job_free_refill_limit": settings.JOB_FREE_REFILL_LIMIT,
        "job_max_free_lifetime": settings.JOB_MAX_FREE_LIFETIME,
        "candidate_contact_free_visible": False,
        "candidate_free_contact_limit": 10,
        "candidate_unlock_price_usd": round(settings.STRIPE_PRICE_USD_CENTS / 100, 2),
        "candidate_cooldown_hours": 168,
        "candidate_cooldown_value": 1,
        "candidate_cooldown_unit": "weeks",
        "chat_partner_quota_enabled": True,
        "chat_free_partner_limit": settings.CHAT_FREE_PARTNER_LIMIT,
        "chat_unlock_price_usd": round(settings.STRIPE_PRICE_USD_CENTS / 100, 2),
        "chat_paid_unlock_enabled": True,
        "chat_cooldown_hours": 168,
        "chat_cooldown_value": 1,
        "chat_cooldown_unit": "weeks",
        "weekly_10_policy_applied": True,
        # Payment gateway runtime config (admin overrides env if set; secrets never leaked on read)
        "stripe_enabled": True,
        "stripe_mode": "live" if stripe_key.startswith("sk_live_") else "test",
        "stripe_publishable_key": "",
        "stripe_secret_key": "",
        "stripe_webhook_secret": "",
        # Job Apply, Role Popup & Anti-Spam Admin Policies
        "allow_job_apply_enabled": True,
        "allow_employer_apply_jobs": True,
        "allow_job_seeker_post_job": True,
        "allow_dual_role_mode": True,
        "force_role_popup_on_login": True,
        "force_role_popup_on_signup": True,
        "job_post_cooldown_minutes": 3,
        "job_description_min_words": 7,
        "job_description_min_chars": 50,
        "auto_approve_jobs": True,
        "email_notifications_enabled": True,
        "resend_from_email": settings.RESEND_FROM_EMAIL,
        "resend_api_key": "",
        # Enterprise Command Center Policies (LinkedIn / Naukri Admin Suite)
        "maintenance_mode_enabled": False,
        "maintenance_message": "HireADesi is undergoing brief scheduled maintenance. Browsing remains available.",
        "announcement_bar_enabled": False,
        "announcement_bar_text": "Verified US Desi Jobs — Instant Employer Chat & AI Photo Resume Live!",
        "announcement_bar_cta_label": "Browse Jobs",
        "announcement_bar_cta_href": "/jobs",
        "announcement_bar_bg": "#17324D",
        "ai_resume_ocr_enabled": True,
        "ai_job_match_scoring_enabled": True,
        "ai_duplicate_job_detector_enabled": True,
        "ai_spam_moderation_enabled": True,
        "employer_kyc_verification_required": False,
        "featured_jobs_enabled": True,
        "featured_job_price_usd": 29.0,
        "default_job_expiry_days": 0,
        "job_expiry_default_v1": True,
        "max_applications_per_job": 0,
        "early_applicant_threshold": 10,
        "updated_at": None,
        "updated_by": None,
    }


class InMemoryStore:
    def __init__(self):
        self.users: Dict[str, Dict[str, Any]] = {}
        self.categories: Dict[str, Dict[str, Any]] = {}
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.applications: Dict[str, Dict[str, Any]] = {}
        self.resumes: Dict[str, Dict[str, Any]] = {}
        self.notifications: Dict[str, Dict[str, Any]] = {}
        self.audit_logs: List[Dict[str, Any]] = []
        self.profile_access_events: List[Dict[str, Any]] = []
        self.visits: Dict[str, Any] = _default_visits()
        self.visitor_profiles: Dict[str, Dict[str, Any]] = {}
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.ip_geo_cache: Dict[str, Dict[str, Any]] = {}
        self.blocked_ips: Dict[str, Dict[str, Any]] = {}
        self.cookie_consents: List[Dict[str, Any]] = []
        self.cookie_config: Dict[str, Any] = _default_cookie_config()
        self.security_policy: Dict[str, Any] = _default_security_policy()
        self.monetization_config: Dict[str, Any] = _default_monetization_config()
        self.job_requests: List[Dict[str, Any]] = []
        self.conversations: Dict[str, Dict[str, Any]] = {}
        self.chat_messages: Dict[str, List[Dict[str, Any]]] = {}
        self.wallets: Dict[str, Dict[str, Any]] = {}
        self.wallet_transactions: List[Dict[str, Any]] = []
        self.initialized = False
        self._last_file_save_ts: float = 0.0
        self._core_dirty: bool = False
        self._telemetry_dirty: bool = False
        self._core_sync_task: Optional[asyncio.Task] = None
        self._telemetry_sync_task: Optional[asyncio.Task] = None
        self._core_write_lock = asyncio.Lock()
        self._file_write_lock = asyncio.Lock()
        self.pending_user_deletions: Dict[str, Dict[str, Any]] = {}
        self._closing: bool = False
        self.catalog_version: int = 1

    def export_core_state(self) -> Dict[str, Any]:
        return _serialize_value({
            "profile_access_events": self.profile_access_events,
            "users": self.users,
            "categories": self.categories,
            "jobs": self.jobs,
            "applications": self.applications,
            "resumes": self.resumes,
            "notifications": self.notifications,
            "blocked_ips": self.blocked_ips,
            "cookie_config": self.cookie_config,
            "security_policy": self.security_policy,
            "monetization_config": self.monetization_config,
            "job_requests": self.job_requests,
            "conversations": self.conversations,
            "chat_messages": self.chat_messages,
            "wallets": self.wallets,
            "wallet_transactions": self.wallet_transactions,
        })

    def _compact_telemetry_collections(self) -> bool:
        """Trim high-churn telemetry structures so MongoDB telemetry state stays small (<150 KB)."""
        changed = False
        # Remove Cloudflare internal Edge Worker IPv6 entries accidentally logged before SSR exemption
        for k in [k for k, v in self.visitor_profiles.items() if str(v.get("ip") or "").startswith("2a06:98c0:")]:
            self.visitor_profiles.pop(k, None)
            changed = True

        if len(self.visitor_profiles) > 120:
            ordered = sorted(
                self.visitor_profiles.items(),
                key=lambda kv: str(kv[1].get("last_seen_at") or ""),
            )
            for k, _ in ordered[:len(self.visitor_profiles) - 120]:
                self.visitor_profiles.pop(k, None)
            changed = True

        for prof in self.visitor_profiles.values():
            trail = prof.get("visited_pages")
            if isinstance(trail, list) and len(trail) > 5:
                prof["visited_pages"] = trail[-5:]
                changed = True

        if len(self.sessions) > 150:
            ordered_s = sorted(
                self.sessions.items(),
                key=lambda kv: str(kv[1].get("last_activity_at") or ""),
            )
            for k, _ in ordered_s[:len(self.sessions) - 150]:
                self.sessions.pop(k, None)
            changed = True

        if len(self.ip_geo_cache) > 200:
            for k in list(self.ip_geo_cache.keys())[:len(self.ip_geo_cache) - 200]:
                self.ip_geo_cache.pop(k, None)
            changed = True

        if len(self.audit_logs) > 200:
            self.audit_logs = self.audit_logs[-200:]
            changed = True

        if len(self.cookie_consents) > 120:
            self.cookie_consents = self.cookie_consents[-120:]
            changed = True

        if isinstance(self.visits, dict):
            recent = self.visits.get("recent")
            if isinstance(recent, list) and len(recent) > 40:
                self.visits["recent"] = recent[-40:]
                changed = True

            from app.core.timezone_utils import portal_day_key

            today_key = portal_day_key()
            daily = self.visits.get("daily")
            if isinstance(daily, dict):
                for day_key, entry in daily.items():
                    if day_key < today_key and isinstance(entry, dict):
                        for extra_key in ("seen_visitor_keys", "seen_user_ids", "seen_ips"):
                            if extra_key in entry:
                                entry.pop(extra_key, None)
                                changed = True

            for cap_key, max_len in (("known_visitor_keys", 1500), ("known_user_ids", 1000), ("known_ips", 1000)):
                arr = self.visits.get(cap_key)
                if isinstance(arr, list) and len(arr) > max_len:
                    self.visits[cap_key] = arr[-max_len:]
                    changed = True

        return changed

    def export_telemetry_state(self) -> Dict[str, Any]:
        self._compact_telemetry_collections()
        return _serialize_value({
            "audit_logs": self.audit_logs,
            "visits": self.visits,
            "visitor_profiles": self.visitor_profiles,
            "sessions": self.sessions,
            "ip_geo_cache": self.ip_geo_cache,
            "cookie_consents": self.cookie_consents,
        })

    def export_state(self) -> Dict[str, Any]:
        return {
            **self.export_core_state(),
            **self.export_telemetry_state(),
        }

    def import_state(self, raw: Dict[str, Any]) -> bool:
        if not isinstance(raw, dict) or not raw.get("users"):
            return False
        self.users = _deserialize_value(raw.get("users", {}))
        self.categories = _deserialize_value(raw.get("categories", {}))
        self.jobs = _deserialize_value(raw.get("jobs", {}))
        self.applications = _deserialize_value(raw.get("applications", {}))
        self.resumes = _deserialize_value(raw.get("resumes", {}))
        self.notifications = _deserialize_value(raw.get("notifications", {}))
        self.audit_logs = _deserialize_value(raw.get("audit_logs", []))
        self.profile_access_events = _deserialize_value(raw.get("profile_access_events", []))
        visits = raw.get("visits") or {}
        self.visitor_profiles = _deserialize_value(raw.get("visitor_profiles", {}))
        self.visits = {
            "total_visits": int(visits.get("total_visits", 0)),
            "unique_visitor_ids": list(visits.get("unique_visitor_ids", [])),
            "known_visitor_keys": list(visits.get("known_visitor_keys", [])),
            "known_user_ids": list(visits.get("known_user_ids", [])),
            "known_ips": list(visits.get("known_ips", [])),
            "daily": dict(visits.get("daily", {})),
            "recent": list(visits.get("recent", [])),
            "session_dedup_v1": bool(visits.get("session_dedup_v1", False)),
            "session_dedup_v2": bool(visits.get("session_dedup_v2", False)),
        }
        reconcile_inflated_visit_counts(self.visits, self.visitor_profiles)
        self.sessions = _deserialize_value(raw.get("sessions", {}))
        self.ip_geo_cache = _deserialize_value(raw.get("ip_geo_cache", {}))
        self.blocked_ips = _deserialize_value(raw.get("blocked_ips", {}))
        self.cookie_consents = _deserialize_value(raw.get("cookie_consents", []))
        self._compact_telemetry_collections()
        self.cookie_config = {
            **_default_cookie_config(),
            **(raw.get("cookie_config") or {}),
        }
        raw_sec = raw.get("security_policy") or {}
        if not raw_sec.get("geo_proxy_policy_v1"):
            raw_sec = {
                **raw_sec,
                "allowed_countries": raw_sec.get("allowed_countries") or ["US"],
                "block_proxy_vpn": True,
                "block_datacenter_vpn": True,
                "geo_proxy_policy_v1": True,
            }
        # Default geo-blocking to OFF unless an administrator explicitly enables it from Admin Console
        if not raw_sec.get("geo_admin_controlled_v2"):
            raw_sec = {
                **raw_sec,
                "geo_restriction_enabled": False,
                "geo_admin_controlled_v2": True,
            }
        if not raw_sec.get("email_allowlist_v1"):
            existing_emails = [
                str(e).strip().lower()
                for e in (raw_sec.get("allowed_emails") or [])
                if str(e).strip()
            ]
            if "senapatiarnab676@gmail.com" not in existing_emails:
                existing_emails.append("senapatiarnab676@gmail.com")
            meta_e = dict(raw_sec.get("allowed_email_meta") or {})
            meta_e.setdefault("senapatiarnab676@gmail.com", {
                "note": "Primary Developer Email (India Access Bypass)",
                "added_by": "system_migration",
                "added_at": datetime.now(timezone.utc).isoformat(),
            })
            raw_sec = {
                **raw_sec,
                "allowed_emails": existing_emails,
                "allowed_email_meta": meta_e,
                "email_allowlist_v1": True,
            }
        if not raw_sec.get("vpn_anti_spy_v3"):
            existing_isps = [
                str(s).strip().lower()
                for s in (raw_sec.get("blocked_bot_isps") or [])
                if str(s).strip()
            ]
            for isp_kw in DEFAULT_SPY_AND_VPN_ISPS:
                if isp_kw not in existing_isps:
                    existing_isps.append(isp_kw)
            raw_sec = {
                **raw_sec,
                "block_proxy_vpn": True,
                "block_datacenter_vpn": True,
                "auto_ban_vpn_ips": True,
                "auto_ban_scanners": True,
                "blocked_bot_isps": existing_isps,
                "vpn_anti_spy_v3": True,
            }
        if not raw_sec.get("usa_only_shield_v4"):
            raw_sec = {
                **raw_sec,
                "geo_restriction_enabled": False,
                "allowed_countries": raw_sec.get("allowed_countries") or ["US"],
                "block_proxy_vpn": True,
                "block_datacenter_vpn": True,
                "auto_ban_vpn_ips": False,
                "auto_ban_non_us_ips": False,
                "auto_ban_scanners": False,
                "usa_only_shield_v4": True,
            }
        if not raw_sec.get("admin_controlled_block_v5"):
            raw_sec = {
                **raw_sec,
                "geo_restriction_enabled": False,
                "auto_ban_vpn_ips": False,
                "auto_ban_non_us_ips": False,
                "auto_ban_scanners": False,
                "admin_controlled_block_v5": True,
            }
            for bip in [
                ip for ip, rec in list((self.blocked_ips or {}).items())
                if isinstance(rec, dict) and rec.get("blocked_by") == "auto_anti_spy_shield"
            ]:
                self.blocked_ips.pop(bip, None)
        merged_sec = {
            **_default_security_policy(),
            **raw_sec,
        }
        merged_sec["allowed_countries"] = [
            str(c).strip().upper()
            for c in (merged_sec.get("allowed_countries") or [])
            if str(c).strip()
        ] or ["US"]
        merged_sec["allowed_ips"] = [
            str(ip).strip()
            for ip in (merged_sec.get("allowed_ips") or [])
            if str(ip).strip()
        ]
        if not isinstance(merged_sec.get("allowed_ip_meta"), dict):
            merged_sec["allowed_ip_meta"] = {}
        merged_sec["allowed_emails"] = [
            str(em).strip().lower()
            for em in (merged_sec.get("allowed_emails") or [])
            if str(em).strip() and "@" in str(em)
        ]
        if not isinstance(merged_sec.get("allowed_email_meta"), dict):
            merged_sec["allowed_email_meta"] = {}
        merged_sec["persistent_sessions_enabled"] = bool(merged_sec.get("persistent_sessions_enabled", True))
        try:
            merged_sec["session_idle_timeout_minutes"] = max(0, int(merged_sec.get("session_idle_timeout_minutes") or 0))
        except (TypeError, ValueError):
            merged_sec["session_idle_timeout_minutes"] = 0
        merged_sec["blocked_bot_agents"] = [
            str(b).strip().lower()
            for b in (merged_sec.get("blocked_bot_agents") or [])
            if str(b).strip()
        ]
        merged_sec["blocked_bot_isps"] = [
            str(s).strip().lower()
            for s in (merged_sec.get("blocked_bot_isps") or [])
            if str(s).strip()
        ]
        self.security_policy = merged_sec
        raw_mon = raw.get("monetization_config") or {}
        if raw_mon.get("updated_at") is None and raw_mon.get("candidate_contact_free_visible") is True:
            raw_mon = {**raw_mon, "candidate_contact_free_visible": False}
        # One-time baseline transition to Weekly 10 (1 Week) across Jobs, Contacts, Chat & Applies;
        # preserves any future Admin overrides once weekly_10_policy_applied is stamped.
        if not raw_mon.get("weekly_10_policy_applied"):
            raw_mon = {
                **raw_mon,
                "job_contact_free_visible": True,
                "allow_job_apply_enabled": True,
                "job_free_limit": 10,
                "category_free_preview_limit": 10,
                "job_cooldown_hours": 168,
                "job_cooldown_value": 1,
                "job_cooldown_unit": "weeks",
                "job_free_refill_limit": -1,
                "candidate_free_contact_limit": 10,
                "candidate_cooldown_hours": 168,
                "candidate_cooldown_value": 1,
                "candidate_cooldown_unit": "weeks",
                "chat_free_partner_limit": 10,
                "chat_cooldown_hours": 168,
                "chat_cooldown_value": 1,
                "chat_cooldown_unit": "weeks",
                "weekly_10_policy_applied": True,
            }
        # One-time migration: disable legacy 30-day auto-hiding so active jobs remain listed until Admin expires or sets expiry > 0
        if not raw_mon.get("job_expiry_default_v1"):
            raw_mon = {
                **raw_mon,
                "default_job_expiry_days": 0,
                "job_expiry_default_v1": True,
            }
        self.monetization_config = {
            **_default_monetization_config(),
            **raw_mon,
        }
        self.job_requests = _deserialize_value(raw.get("job_requests", []))
        self.conversations = _deserialize_value(raw.get("conversations", {}))
        self.chat_messages = _deserialize_value(raw.get("chat_messages", {}))
        self.wallets = _deserialize_value(raw.get("wallets", {}))
        self.wallet_transactions = _deserialize_value(raw.get("wallet_transactions", []))
        self._startup_purged_orphans = self.purge_orphaned_chat_data()
        return True

    def purge_orphaned_chat_data(self) -> bool:
        """Remove conversations, chat messages & partner refs tied to deleted users."""
        changed = False
        valid_uids = set(self.users.keys())

        orphan_conv_ids = []
        for cid, conv in self.conversations.items():
            parts = [str(pid) for pid in (conv.get("participants") or []) if pid]
            messages = self.chat_messages.get(cid) or []
            has_deleted_sender = any(
                not m.get("is_admin") and m.get("sender_id")
                and str(m["sender_id"]) not in valid_uids
                for m in messages
            )
            if not parts or any(pid not in valid_uids for pid in parts) or has_deleted_sender:
                orphan_conv_ids.append(cid)

        for cid in orphan_conv_ids:
            self.conversations.pop(cid, None)
            self.chat_messages.pop(cid, None)
            changed = True

        for dcid in [k for k in list(self.chat_messages.keys()) if k not in self.conversations]:
            self.chat_messages.pop(dcid, None)
            changed = True

        for cid, msgs in list(self.chat_messages.items()):
            filtered = [
                m for m in (msgs or [])
                if m.get("is_admin") or str(m.get("sender_id") or "") in valid_uids
            ]
            if len(filtered) != len(msgs or []):
                self.chat_messages[cid] = filtered
                changed = True

        for u in self.users.values():
            chq = u.get("chat_quota")
            if isinstance(chq, dict) and isinstance(chq.get("unlocked_partner_ids"), list):
                cleaned_p = [pid for pid in chq["unlocked_partner_ids"] if str(pid) in valid_uids]
                if len(cleaned_p) != len(chq["unlocked_partner_ids"]):
                    chq["unlocked_partner_ids"] = cleaned_p
                    changed = True
            cq = u.get("candidate_quota")
            if isinstance(cq, dict) and isinstance(cq.get("unlocked_candidate_ids"), list):
                cleaned_c = [cid for cid in cq["unlocked_candidate_ids"] if str(cid) in valid_uids]
                if len(cleaned_c) != len(cq["unlocked_candidate_ids"]):
                    cq["unlocked_candidate_ids"] = cleaned_c
                    changed = True

        return changed

    def purge_user_cascade(self, user_id: str) -> Dict[str, int]:
        """Delete user plus all associated chat conversations, messages, resumes, applications, notifications & sessions."""
        uid = str(user_id)
        del self.users[uid]

        removed_convs = 0
        removed_msgs = 0
        for cid in set(self.conversations) | set(self.chat_messages):
            conv = self.conversations.get(cid) or {}
            parts = [str(p) for p in (conv.get("participants") or []) if p]
            msgs = self.chat_messages.get(cid) or []
            if (not parts or uid in parts or any(p not in self.users for p in parts)
                    or any(str(m.get("sender_id") or "") == uid for m in msgs)):
                self.conversations.pop(cid, None)
                removed_msgs += len(self.chat_messages.pop(cid, []) or [])
                if conv:
                    removed_convs += 1

        for other in self.users.values():
            endorsements = other.get("skill_endorsements")
            if isinstance(endorsements, dict):
                other["skill_endorsements"] = {skill: [id_ for id_ in ids if id_ != uid]
                                              for skill, ids in endorsements.items()}
            recs = other.get("profile_recommendations")
            if isinstance(recs, list):
                other["profile_recommendations"] = [r for r in recs if r.get("author_id") != uid]
            chq = other.get("chat_quota")
            if isinstance(chq, dict) and isinstance(chq.get("unlocked_partner_ids"), list) and uid in chq["unlocked_partner_ids"]:
                chq["unlocked_partner_ids"] = [p for p in chq["unlocked_partner_ids"] if p != uid]
            cq = other.get("candidate_quota")
            if isinstance(cq, dict) and isinstance(cq.get("unlocked_candidate_ids"), list) and uid in cq["unlocked_candidate_ids"]:
                cq["unlocked_candidate_ids"] = [c for c in cq["unlocked_candidate_ids"] if c != uid]

        removed_notifs = 0
        for nid in [nid for nid, n in self.notifications.items() if str(n.get("user_id") or "") == uid]:
            self.notifications.pop(nid, None)
            removed_notifs += 1

        removed_resumes = 0
        for rid in [rid for rid, r in self.resumes.items() if str(r.get("user_id") or "") == uid]:
            self.resumes.pop(rid, None)
            removed_resumes += 1

        removed_apps = 0
        for aid in [
            aid for aid, a in self.applications.items()
            if str(a.get("user_id") or a.get("applicant_id") or "") == uid
        ]:
            self.applications.pop(aid, None)
            removed_apps += 1

        self.wallets.pop(uid, None)

        now_iso = datetime.now(timezone.utc).isoformat()
        for sess in self.sessions.values():
            if str(sess.get("user_id") or "") == uid and sess.get("active"):
                sess["active"] = False
                sess["terminated_at"] = now_iso
                sess["terminated_reason"] = "account_deleted"

        return {
            "deleted_conversations": removed_convs,
            "deleted_messages": removed_msgs,
            "deleted_notifications": removed_notifs,
            "deleted_resumes": removed_resumes,
            "deleted_applications": removed_apps,
        }

    def _write_state_file(self, payload: Dict[str, Any], strict: bool = False) -> None:
        try:
            STORE_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STORE_FILE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(STORE_FILE_PATH)
        except Exception as e:
            logger.warning(f"Could not write {STORE_FILE_PATH}: {e}")
            if strict:
                raise

    async def _persist_state_file(self, strict: bool = False) -> None:
        async with self._file_write_lock:
            snapshot = self.export_state()
            await asyncio.to_thread(self._write_state_file, snapshot, strict)
            self._last_file_save_ts = time.monotonic()

    async def _coalesced_channel_sync(self, channel: str, delay_seconds: float = 0.0) -> None:
        dirty_attr = "_core_dirty" if channel == "core" else "_telemetry_dirty"
        task_attr = "_core_sync_task" if channel == "core" else "_telemetry_sync_task"
        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            while getattr(self, dirty_attr):
                setattr(self, dirty_attr, False)
                if (time.monotonic() - self._last_file_save_ts) >= 30.0 or channel == "core":
                    await self._persist_state_file()
                await self.save_to_mongo(scope=channel)
        finally:
            setattr(self, task_attr, None)
            if not self._closing and getattr(self, dirty_attr) and db_manager.is_connected and db_manager.db is not None:
                self._schedule_mongo_sync(channel, 5.0 if channel == "core" else 60.0)

    def _schedule_mongo_sync(self, channel: str, delay_seconds: float) -> None:
        if self._closing:
            return
        task_attr = "_core_sync_task" if channel == "core" else "_telemetry_sync_task"
        if getattr(self, task_attr) is not None:
            return
        try:
            loop = asyncio.get_running_loop()
            setattr(self, task_attr, loop.create_task(self._coalesced_channel_sync(channel, delay_seconds)))
        except RuntimeError:
            pass

    async def flush_pending_syncs(self) -> None:
        """Cancel background debounce timers and flush any dirty core/telemetry state before shutdown."""
        self._closing = True
        for attr in ("_core_sync_task", "_telemetry_sync_task"):
            task = getattr(self, attr)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            setattr(self, attr, None)

        flush_core = self._core_dirty
        flush_tel = self._telemetry_dirty
        self._core_dirty = False
        self._telemetry_dirty = False
        if flush_core or flush_tel:
            await self._persist_state_file()
            scope = "all" if (flush_core and flush_tel) else ("core" if flush_core else "telemetry")
            await self.save_to_mongo(scope=scope)

    def save_state(self, immediate: bool = False, bump_catalog: bool = False, scope: str = "core") -> None:
        """Persist current store state with coalesced non-blocking disk & MongoDB sync + cache invalidation."""
        from app.core.cache_gateway import gateway_cache

        if bump_catalog:
            self.catalog_version += 1
            gateway_cache.invalidate_prefixes("/api/v1/jobs", "/api/v1/categories", "/api/v1/content")
        elif scope in ("core", "all"):
            gateway_cache.invalidate_prefixes(
                "/api/v1/billing/monetization-config",
                "/api/v1/security/policy",
                "/api/v1/analytics/cookie-config",
                "/api/v1/categories",
            )

        sync_core = scope in ("core", "all")
        sync_telemetry = scope in ("telemetry", "all")
        now_mono = time.monotonic()

        has_running_loop = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            has_running_loop = False

        if not has_running_loop:
            if immediate or (now_mono - self._last_file_save_ts) >= 45.0:
                self._write_state_file(self.export_state())
                self._last_file_save_ts = now_mono
            return

        if sync_core:
            self._core_dirty = True
            self._schedule_mongo_sync("core", 0.35 if immediate else 2.5)
        if sync_telemetry:
            self._telemetry_dirty = True
            self._schedule_mongo_sync("telemetry", 1.5 if immediate else 120.0)

    def load_state_from_file(self) -> bool:
        if not STORE_FILE_PATH.exists():
            return False
        try:
            raw = json.loads(STORE_FILE_PATH.read_text(encoding="utf-8"))
            return self.import_state(raw)
        except Exception as e:
            logger.warning(f"Could not read {STORE_FILE_PATH}: {e}")
            return False

    async def save_to_mongo(
        self, payload: Optional[Dict[str, Any]] = None, scope: str = "all", strict: bool = False
    ) -> None:
        if not db_manager.is_connected or db_manager.db is None:
            if strict:
                raise RuntimeError("MongoDB is unavailable")
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            if scope in ("core", "all"):
                # Serialize writes and capture the snapshot after acquiring the lock.
                # A delayed background write must never restore a deleted chat.
                async with self._core_write_lock:
                    core_doc = payload if (payload is not None and scope == "core") else self.export_core_state()
                    await db_manager.db.app_state.replace_one(
                        {"_id": "primary"},
                        {"_id": "primary", "state": core_doc, "updated_at": now_iso},
                        upsert=True,
                    )
            if scope in ("telemetry", "all"):
                tel_doc = payload if (payload is not None and scope == "telemetry") else self.export_telemetry_state()
                await db_manager.db.app_state.replace_one(
                    {"_id": "telemetry"},
                    {"_id": "telemetry", "state": tel_doc, "updated_at": now_iso},
                    upsert=True,
                )
        except Exception as e:
            logger.warning(f"Failed saving store state ({scope}) to MongoDB: {e}")
            if strict:
                raise

    async def persist_user_deletion(self) -> None:
        """Confirm the primary database write and refresh the local recovery snapshot."""
        await self.save_to_mongo(scope="core", strict=True)
        await self._persist_state_file(strict=True)

    async def load_from_mongo(self) -> None:
        self._closing = False
        if not db_manager.is_connected or db_manager.db is None:
            return
        try:
            doc_primary = await db_manager.db.app_state.find_one({"_id": "primary"})
            doc_telemetry = await db_manager.db.app_state.find_one({"_id": "telemetry"})
            if doc_primary and isinstance(doc_primary.get("state"), dict):
                merged_state = dict(doc_primary["state"])
                telemetry_keys = ("visitor_profiles", "sessions", "ip_geo_cache", "visits", "cookie_consents", "audit_logs")
                had_legacy_telemetry_in_primary = any(k in merged_state for k in telemetry_keys)
                if doc_telemetry and isinstance(doc_telemetry.get("state"), dict):
                    merged_state.update(doc_telemetry["state"])
                had_migration = not bool((merged_state.get("visits") or {}).get("session_dedup_v2"))
                raw_vp_count = len(merged_state.get("visitor_profiles") or {})
                raw_has_edge = any(
                    str((v or {}).get("ip") or "").startswith("2a06:98c0:")
                    for v in (merged_state.get("visitor_profiles") or {}).values()
                )
                self.import_state(merged_state)
                logger.info("Restored store state from MongoDB.")
                if had_migration or doc_telemetry is None or had_legacy_telemetry_in_primary or getattr(self, "_startup_purged_orphans", False):
                    await self.save_to_mongo(scope="all")
                    logger.info("Migrated MongoDB state into split primary/telemetry documents.")
                elif raw_has_edge or raw_vp_count > 120:
                    await self.save_to_mongo(scope="telemetry")
                    logger.info("Compacted bloated telemetry document in MongoDB.")
            else:
                await self.save_to_mongo(scope="all")
        except Exception as e:
            logger.warning(f"Failed loading store state from MongoDB: {e}")

    def record_visit(
        self,
        path: str = "/",
        visitor_id: Optional[str] = None,
        referrer: Optional[str] = None,
    ) -> Dict[str, Any]:
        from app.core.timezone_utils import portal_day_key

        now = datetime.now(timezone.utc)
        today_key = portal_day_key(now)

        self.visits["total_visits"] = int(self.visits.get("total_visits", 0)) + 1
        uid = (visitor_id or "").strip()
        if uid and uid not in self.visits["unique_visitor_ids"]:
            self.visits["unique_visitor_ids"].append(uid)

        daily = self.visits.setdefault("daily", {})
        day_entry = daily.setdefault(today_key, {"visits": 0, "unique_ids": []})
        day_entry["visits"] = int(day_entry.get("visits", 0)) + 1
        if uid and uid not in day_entry["unique_ids"]:
            day_entry["unique_ids"].append(uid)

        recent = self.visits.setdefault("recent", [])
        recent.append({
            "path": (path or "/")[:200],
            "visitor_id": uid or "anonymous",
            "referrer": (referrer or "")[:200] or None,
            "timestamp": now.isoformat(),
        })
        if len(recent) > 200:
            self.visits["recent"] = recent[-200:]

        self.save_state()
        return {
            "total_visits": self.visits["total_visits"],
            "unique_visitors": len(self.visits["unique_visitor_ids"]),
            "visits_today": day_entry["visits"],
            "unique_visitors_today": len(day_entry["unique_ids"]),
        }

    def initialize_seed_data(self):
        if self.initialized:
            return

        if self.load_state_from_file():
            self.initialized = True
            return

        now = datetime.now(timezone.utc)
        
        # 1. Super Admin Account (Required for Admin Console login)
        admin_id = "user_admin_001"
        employer_id = admin_id
        self.users[admin_id] = {
            "id": admin_id,
            "name": settings.SUPER_ADMIN_NAME,
            "email": settings.SUPER_ADMIN_EMAIL,
            "phone": "+1 (555) 019-2834",
            "hashed_password": get_password_hash(settings.SUPER_ADMIN_DEFAULT_PASSWORD),
            "role": "admin",
            "avatar_url": "https://images.unsplash.com/photo-1534528741775-53994a69daeb?w=150",
            "location": "Global Headquarters",
            "headline": "Lead System Architect & Super Admin",
            "about": "Platform Administrator overseeing Desi Jobs recruitment pipelines, moderation, and infrastructure.",
            "skills": ["Management", "Platform Security", "Infrastructure"],
            "social_links": {},
            "is_active": True,
            "is_verified": True,
            "created_at": now - timedelta(days=30),
            "updated_at": now
        }

        # 4. Job Categories (Matching Reference Image 1 & Client Demand)
        categories_data = [
            {"name": "Hotel, Motel Front Desk Jobs", "slug": "hotel-motel-front-desk-jobs", "icon": "Hotel"},
            {"name": "Dunkin, Tropical Drive-Thru Jobs", "slug": "dunkin-tropical-drive-thru-jobs", "icon": "Coffee"},
            {"name": "Gas Station / Corner Store Jobs", "slug": "gas-station-corner-store-jobs", "icon": "Fuel"},
            {"name": "Indian Cook & Kitchen Staff", "slug": "indian-cook-kitchen-staff", "icon": "CookingPot"},
            {"name": "Warehouse & Packaging", "slug": "warehouse-packaging", "icon": "Truck"},
            {"name": "Restaurant Server & Busser", "slug": "restaurant-server-busser", "icon": "Utensils"},
            {"name": "Housekeeping & Hotel Cleaning", "slug": "housekeeping-hotel-cleaning", "icon": "Home"},
            {"name": "Delivery & Truck Driver", "slug": "delivery-truck-driver", "icon": "CarTaxiFront"},
            {"name": "Convenience Store Cashier", "slug": "convenience-store-cashier", "icon": "Store"},
            {"name": "Handyman & Maintenance", "slug": "handyman-maintenance", "icon": "Wrench"},
            {"name": "Automotive & Mechanic", "slug": "automotive-mechanic", "icon": "Car"},
            {"name": "Bakery & Sweet Maker", "slug": "bakery-sweet-maker", "icon": "UtensilsCrossed"},
            {"name": "Security Guard & Night Watch", "slug": "security-guard-night-watch", "icon": "ShieldCheck"},
            {"name": "Salon & Beauty Services", "slug": "salon-beauty-services", "icon": "Sparkles"},
            {"name": "Construction & General Labor", "slug": "construction-general-labor", "icon": "Hammer"},
            {"name": "Electrician & Wireman", "slug": "electrician-wireman", "icon": "Zap"},
            {"name": "Plumbing & Pipe Fitting", "slug": "plumbing-pipe-fitting", "icon": "Droplets"},
            {"name": "Moving & Packing Services", "slug": "moving-packing-services", "icon": "Truck"},
            {"name": "Laundry & Dry Cleaning", "slug": "laundry-dry-cleaning", "icon": "Shirt"},
            {"name": "Farm & Landscaping Worker", "slug": "farm-landscaping-worker", "icon": "Leaf"},
        ]
        
        for idx, cat in enumerate(categories_data):
            c_id = f"cat_{cat['slug']}"
            self.categories[c_id] = {
                "id": c_id,
                "name": cat["name"],
                "slug": cat["slug"],
                "icon": cat["icon"],
                "description": f"Verified open positions and providers in {cat['name']}",
                "is_active": True,
                "display_order": idx + 1,
                "created_at": now,
                "updated_at": now
            }

        # No fake resumes, applications, or candidate notifications seeded!
        self.audit_logs.append({
            "id": "log_001",
            "admin_email": settings.SUPER_ADMIN_EMAIL,
            "action": "SYSTEM_INITIALIZATION",
            "resource_type": "SYSTEM",
            "resource_id": "all",
            "details": "Platform initialized with live tracking enabled and zero dummy user/applicant data.",
            "timestamp": now
        })

        self.initialized = True
        self.save_state()

store = InMemoryStore()
store.initialize_seed_data()
