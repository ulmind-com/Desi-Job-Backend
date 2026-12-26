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


def _default_security_policy() -> Dict[str, Any]:
    return {
        "geo_restriction_enabled": False,
        "allowed_countries": ["US"],
        "allowed_ips": [],
        "allowed_ip_meta": {},
        "allowed_emails": [],
        "allowed_email_meta": {},
        "block_message": "Access to Desi Jobs is currently restricted to authorized regions and approved IP addresses.",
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
        "blocked_bot_isps": [
            "facebook, inc.",
        ],
        "updated_at": None,
        "updated_by": None,
    }


def _default_monetization_config() -> Dict[str, Any]:
    stripe_key = (settings.STRIPE_SECRET_KEY or "").strip()
    return {
        "job_contact_free_visible": True,
        "job_view_quota_enabled": True,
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
        "default_job_expiry_days": 30,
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
        self.initialized = False
        self._last_file_save_ts: float = 0.0
        self._core_dirty: bool = False
        self._telemetry_dirty: bool = False
        self._core_sync_task: Optional[asyncio.Task] = None
        self._telemetry_sync_task: Optional[asyncio.Task] = None
        self._closing: bool = False
        self.catalog_version: int = 1

    def export_core_state(self) -> Dict[str, Any]:
        return _serialize_value({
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

            today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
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
        self.monetization_config = {
            **_default_monetization_config(),
            **raw_mon,
        }
        self.job_requests = _deserialize_value(raw.get("job_requests", []))
        self.conversations = _deserialize_value(raw.get("conversations", {}))
        self.chat_messages = _deserialize_value(raw.get("chat_messages", {}))
        return True

    def _write_state_file(self, payload: Dict[str, Any]) -> None:
        try:
            STORE_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STORE_FILE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(STORE_FILE_PATH)
        except Exception as e:
            logger.warning(f"Could not write {STORE_FILE_PATH}: {e}")

    async def _coalesced_channel_sync(self, channel: str, delay_seconds: float = 0.0) -> None:
        dirty_attr = "_core_dirty" if channel == "core" else "_telemetry_dirty"
        task_attr = "_core_sync_task" if channel == "core" else "_telemetry_sync_task"
        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            while getattr(self, dirty_attr):
                setattr(self, dirty_attr, False)
                if (time.monotonic() - self._last_file_save_ts) >= 30.0 or channel == "core":
                    self._write_state_file(self.export_state())
                    self._last_file_save_ts = time.monotonic()
                await self.save_to_mongo(scope=channel)
        finally:
            setattr(self, task_attr, None)
            if not self._closing and getattr(self, dirty_attr) and db_manager.is_connected and db_manager.db is not None:
                self._schedule_mongo_sync(channel, 5.0 if channel == "core" else 30.0)

    def _schedule_mongo_sync(self, channel: str, delay_seconds: float) -> None:
        if self._closing or not db_manager.is_connected or db_manager.db is None:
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
            self._write_state_file(self.export_state())
            scope = "all" if (flush_core and flush_tel) else ("core" if flush_core else "telemetry")
            await self.save_to_mongo(scope=scope)

    def save_state(self, immediate: bool = True, bump_catalog: bool = False, scope: str = "all") -> None:
        """Persist current store state to JSON file and schedule coalesced MongoDB sync by scope."""
        if bump_catalog:
            self.catalog_version += 1

        sync_core = scope in ("core", "all")
        sync_telemetry = scope in ("telemetry", "all")
        now_mono = time.monotonic()

        if immediate:
            self._write_state_file(self.export_state())
            self._last_file_save_ts = now_mono
        elif (now_mono - self._last_file_save_ts) >= 45.0:
            self._write_state_file(self.export_state())
            self._last_file_save_ts = now_mono

        if sync_core:
            self._core_dirty = True
            self._schedule_mongo_sync("core", 0.5 if immediate else 15.0)
        if sync_telemetry:
            self._telemetry_dirty = True
            self._schedule_mongo_sync("telemetry", 2.0 if immediate else 300.0)

    def load_state_from_file(self) -> bool:
        if not STORE_FILE_PATH.exists():
            return False
        try:
            raw = json.loads(STORE_FILE_PATH.read_text(encoding="utf-8"))
            return self.import_state(raw)
        except Exception as e:
            logger.warning(f"Could not read {STORE_FILE_PATH}: {e}")
            return False

    async def save_to_mongo(self, payload: Optional[Dict[str, Any]] = None, scope: str = "all") -> None:
        if not db_manager.is_connected or db_manager.db is None:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            if scope in ("core", "all"):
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
                if had_migration or doc_telemetry is None or had_legacy_telemetry_in_primary:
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
        now = datetime.now(timezone.utc)
        today_key = now.strftime("%Y-%m-%d")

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
            {"name": "Hotel, Motel Front Desk Jobs", "slug": "hotel-motel-front-desk-jobs", "icon": "Hotel", "count": 28},
            {"name": "Dunkin, Tropical Drive-Thru Jobs", "slug": "dunkin-tropical-drive-thru-jobs", "icon": "Coffee", "count": 34},
            {"name": "Gas Station / Corner Store Jobs", "slug": "gas-station-corner-store-jobs", "icon": "Fuel", "count": 42},
            {"name": "Indian Cook & Kitchen Staff", "slug": "indian-cook-kitchen-staff", "icon": "CookingPot", "count": 25},
            {"name": "Warehouse & Packaging", "slug": "warehouse-packaging", "icon": "Truck", "count": 29},
            {"name": "Restaurant Server & Busser", "slug": "restaurant-server-busser", "icon": "Utensils", "count": 22},
            {"name": "Housekeeping & Hotel Cleaning", "slug": "housekeeping-hotel-cleaning", "icon": "Home", "count": 18},
            {"name": "Delivery & Truck Driver", "slug": "delivery-truck-driver", "icon": "CarTaxiFront", "count": 36},
            {"name": "Convenience Store Cashier", "slug": "convenience-store-cashier", "icon": "Store", "count": 31},
            {"name": "Handyman & Maintenance", "slug": "handyman-maintenance", "icon": "Wrench", "count": 15},
            {"name": "Automotive & Mechanic", "slug": "automotive-mechanic", "icon": "Car", "count": 14},
            {"name": "Bakery & Sweet Maker", "slug": "bakery-sweet-maker", "icon": "UtensilsCrossed", "count": 11},
            {"name": "Security Guard & Night Watch", "slug": "security-guard-night-watch", "icon": "ShieldCheck", "count": 16},
            {"name": "Salon & Beauty Services", "slug": "salon-beauty-services", "icon": "Sparkles", "count": 12},
            {"name": "Construction & General Labor", "slug": "construction-general-labor", "icon": "Hammer", "count": 20},
            {"name": "Electrician & Wireman", "slug": "electrician-wireman", "icon": "Zap", "count": 9},
            {"name": "Plumbing & Pipe Fitting", "slug": "plumbing-pipe-fitting", "icon": "Droplets", "count": 8},
            {"name": "Moving & Packing Services", "slug": "moving-packing-services", "icon": "Truck", "count": 13},
            {"name": "Laundry & Dry Cleaning", "slug": "laundry-dry-cleaning", "icon": "Shirt", "count": 10},
            {"name": "Farm & Landscaping Worker", "slug": "farm-landscaping-worker", "icon": "Leaf", "count": 9},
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
                "jobs_count": 0,
                "created_at": now,
                "updated_at": now
            }

        # 5. Sample Jobs (Focused exclusively on blue-collar, hospitality, retail & cook roles)
        sample_jobs = [
            {
                "id": "job_001",
                "title": "Front Desk & Night Auditor",
                "company": "Comfort Inn & Suites",
                "company_logo": "https://images.unsplash.com/photo-1566073771259-6a8506099945?w=100",
                "category": "Hotel, Motel Front Desk Jobs",
                "category_id": "cat_hotel-motel-front-desk-jobs",
                "description": "Seeking a responsible and polite Front Desk Associate / Night Auditor for guest check-ins, reservations management, and audit reporting.",
                "responsibilities": ["Guest check-in & check-out", "Handle phone reservations", "Perform nightly audit reconciliation"],
                "requirements": ["Basic computer knowledge", "Polite communication in English", "Night shift availability"],
                "benefits": ["Free Parking", "Overtime Pay", "Employee Room Discounts"],
                "skills": ["Front Desk", "Hotel Management", "Customer Service", "Audit"],
                "location": "Dallas, TX",
                "country": "USA",
                "city": "Dallas",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 18,
                "max_salary": 24,
                "currency": "$",
                "salary_period": "Hour",
                "openings": 2,
                "experience_level": "Entry-level",
                "min_experience_years": 1,
                "max_experience_years": 3,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 18,
                "views_count": 420,
                "created_at": now - timedelta(days=1),
                "updated_at": now
            },
            {
                "id": "job_002",
                "title": "Drive-Thru Server & Beverage Crew",
                "company": "Dunkin & Tropical Blend",
                "company_logo": "https://images.unsplash.com/photo-1501339847302-ac426a4a7cbb?w=100",
                "category": "Dunkin, Tropical Drive-Thru Jobs",
                "category_id": "cat_dunkin-tropical-drive-thru-jobs",
                "description": "Fast-paced drive-thru crew position preparing coffees, smoothies, and breakfast items with accuracy and high energy.",
                "responsibilities": ["Take drive-thru headset orders accurately", "Prepare beverages and hot breakfast items", "Maintain cleanliness at drive-thru window"],
                "requirements": ["Punctual and energetic", "Ability to work morning or afternoon shifts"],
                "benefits": ["Weekly Pay", "Free Meals on Shift", "Flexible Schedule"],
                "skills": ["Drive-Thru", "Cash Handling", "Customer Service", "Food Prep"],
                "location": "Orlando, FL",
                "country": "USA",
                "city": "Orlando",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 16,
                "max_salary": 21,
                "currency": "$",
                "salary_period": "Hour",
                "openings": 5,
                "experience_level": "Entry-level",
                "min_experience_years": 0,
                "max_experience_years": 2,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 32,
                "views_count": 510,
                "created_at": now - timedelta(days=2),
                "updated_at": now
            },
            {
                "id": "job_003",
                "title": "Gas Station Cashier & Store Associate",
                "company": "Express Mart & Fuel",
                "company_logo": "https://images.unsplash.com/photo-1527018601619-a508a2be00cd?w=100",
                "category": "Gas Station / Corner Store Jobs",
                "category_id": "cat_gas-station-corner-store-jobs",
                "description": "Looking for a trustworthy Cashier & Convenience Store Associate to oversee register sales, restock merchandise, and assist fuel customers.",
                "responsibilities": ["Operate POS register and lottery machine", "Restock drinks and snacks shelves", "Keep store premises clean and organized"],
                "requirements": ["Honest and dependable", "Basic math and register skills"],
                "benefits": ["Overtime Bonus", "Paid Break Time"],
                "skills": ["POS Register", "Inventory Restock", "Customer Care"],
                "location": "Atlanta, GA",
                "country": "USA",
                "city": "Atlanta",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 17,
                "max_salary": 22,
                "currency": "$",
                "salary_period": "Hour",
                "openings": 3,
                "experience_level": "Entry-level",
                "min_experience_years": 1,
                "max_experience_years": 3,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 21,
                "views_count": 390,
                "created_at": now - timedelta(days=2),
                "updated_at": now
            },
            {
                "id": "job_004",
                "title": "Head Indian Curry & Tandoor Cook",
                "company": "Royal Spice Indian Restaurant",
                "company_logo": "https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?w=100",
                "category": "Indian Cook & Kitchen Staff",
                "category_id": "cat_indian-cook-kitchen-staff",
                "description": "Authentic Indian dining establishment looking for an experienced Curry and Tandoor Cook to prepare North/South Indian gravies, biryanis, and naan breads.",
                "responsibilities": ["Prepare signature Indian curries, gravies, and tandoori breads", "Maintain strict kitchen hygiene and quality standards", "Manage pantry stock and spice proportions"],
                "requirements": ["3+ years experience with authentic Indian cooking", "Knowledge of tandoor operation and spice blending"],
                "benefits": ["Accommodation Provided", "Free Daily Meals", "Yearly Bonus"],
                "skills": ["Indian Cuisine", "Tandoor", "Curry Preparation", "Kitchen Hygiene"],
                "location": "Chicago, IL",
                "country": "USA",
                "city": "Chicago",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 3800,
                "max_salary": 5200,
                "currency": "$",
                "salary_period": "Month",
                "openings": 2,
                "experience_level": "Mid-level",
                "min_experience_years": 3,
                "max_experience_years": 7,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 25,
                "views_count": 540,
                "created_at": now - timedelta(days=3),
                "updated_at": now
            },
            {
                "id": "job_005",
                "title": "Motel Front Desk & Operations Associate",
                "company": "Budget Lodge & Inn",
                "company_logo": "https://images.unsplash.com/photo-1566073771259-6a8506099945?w=100",
                "category": "Hotel, Motel Front Desk Jobs",
                "category_id": "cat_hotel-motel-front-desk-jobs",
                "description": "Family-managed motel seeking a polite front desk attendant. Day and evening shifts available. Friendly working environment.",
                "responsibilities": ["Welcome walk-in guests", "Manage key cards and payments", "Coordinate with housekeeping"],
                "requirements": ["Good spoken English (Hindi/Gujarati/Punjabi an asset)", "Reliable attendance"],
                "benefits": ["Housing Accommodation Available", "Weekly Paycheck"],
                "skills": ["Front Desk", "Hospitality", "Cashier"],
                "location": "Houston, TX",
                "country": "USA",
                "city": "Houston",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 19,
                "max_salary": 25,
                "currency": "$",
                "salary_period": "Hour",
                "openings": 2,
                "experience_level": "Entry-level",
                "min_experience_years": 1,
                "max_experience_years": 3,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 14,
                "views_count": 290,
                "created_at": now - timedelta(days=3),
                "updated_at": now
            },
            {
                "id": "job_006",
                "title": "Tropical Drive-Thru Cashier & Smoothie Maker",
                "company": "Tropical Smoothie & Cafe",
                "company_logo": "https://images.unsplash.com/photo-1501339847302-ac426a4a7cbb?w=100",
                "category": "Dunkin, Tropical Drive-Thru Jobs",
                "category_id": "cat_dunkin-tropical-drive-thru-jobs",
                "description": "Join our friendly drive-thru team making tropical fruit smoothies, wraps, and sandwiches with fast drive-thru window service.",
                "responsibilities": ["Blend smoothies according to recipes", "Handle drive-thru cash and card payments", "Keep prep stations sanitized"],
                "requirements": ["Friendly demeanor", "Quick on feet and good team player"],
                "benefits": ["Employee Discounts", "Flexible Shifts", "Tip Sharing"],
                "skills": ["Drive-Thru", "Smoothie Prep", "Customer Service"],
                "location": "Tampa, FL",
                "country": "USA",
                "city": "Tampa",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 16,
                "max_salary": 20,
                "currency": "$",
                "salary_period": "Hour",
                "openings": 4,
                "experience_level": "Entry-level",
                "min_experience_years": 0,
                "max_experience_years": 2,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 16,
                "views_count": 310,
                "created_at": now - timedelta(days=4),
                "updated_at": now
            },
            {
                "id": "job_007",
                "title": "Corner Store Shift Supervisor",
                "company": "Seven Star Corner Store",
                "company_logo": "https://images.unsplash.com/photo-1527018601619-a508a2be00cd?w=100",
                "category": "Gas Station / Corner Store Jobs",
                "category_id": "cat_gas-station-corner-store-jobs",
                "description": "Convenience store supervisor needed to oversee daily inventory deliveries, checkout registers, and customer satisfaction.",
                "responsibilities": ["Open or close the store", "Supervise cashier shifts", "Manage inventory receiving"],
                "requirements": ["2+ years retail or store experience", "Honest and dependable"],
                "benefits": ["Paid Sick Days", "Yearly Bonus", "Health Benefit Option"],
                "skills": ["Retail Supervision", "POS Registers", "Inventory Control"],
                "location": "Edison, NJ",
                "country": "USA",
                "city": "Edison",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 20,
                "max_salary": 26,
                "currency": "$",
                "salary_period": "Hour",
                "openings": 2,
                "experience_level": "Mid-level",
                "min_experience_years": 2,
                "max_experience_years": 5,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 19,
                "views_count": 400,
                "created_at": now - timedelta(days=5),
                "updated_at": now
            },
            {
                "id": "job_008",
                "title": "Indian Restaurant Assistant Cook & Naan Maker",
                "company": "Taj Curry Palace",
                "company_logo": "https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?w=100",
                "category": "Indian Cook & Kitchen Staff",
                "category_id": "cat_indian-cook-kitchen-staff",
                "description": "Busy Indian restaurant hiring an assistant cook to assist chef with tandoor breads, samosas, appetizers, and daily curry gravies.",
                "responsibilities": ["Make fresh tandoori naan and rotis", "Prep vegetables, chicken, and meats", "Assist head cook during peak dinner hours"],
                "requirements": ["1+ year experience in Indian commercial kitchen", "Hardworking and hygienic"],
                "benefits": ["Accommodation Available", "Free Meals on Shift", "Overtime Tips"],
                "skills": ["Naan Making", "Tandoor", "Food Preparation"],
                "location": "New York, NY",
                "country": "USA",
                "city": "New York",
                "work_mode": "On-site",
                "employment_type": "Full-time",
                "min_salary": 3500,
                "max_salary": 4800,
                "currency": "$",
                "salary_period": "Month",
                "openings": 3,
                "experience_level": "Entry-level",
                "min_experience_years": 1,
                "max_experience_years": 4,
                "employer_id": employer_id,
                "employer_name": "Sarah Jenkins",
                "status": "active",
                "moderation_status": "approved",
                "applications_count": 27,
                "views_count": 490,
                "created_at": now - timedelta(days=5),
                "updated_at": now
            }
        ]

        for job in sample_jobs:
            job["employer_id"] = admin_id
            job["employer_name"] = job.get("company", "Desi Jobs Official")
            job["applications_count"] = 0
            job["views_count"] = 0
            self.jobs[job["id"]] = job

        # Update category jobs_count strictly from actual jobs
        for cat_id, cat in self.categories.items():
            cat_name = cat["name"]
            cat["jobs_count"] = sum(
                1 for j in self.jobs.values()
                if (j.get("category") == cat_name or j.get("category_id") == cat_id) and j.get("status") == "active"
            )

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
