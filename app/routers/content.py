"""
Site content CMS.

Every section of the public website (hero, categories, steps, footer, blog, ...)
and every admin dashboard dataset is stored as one JSON document per section.
The public site reads it, the admin panel edits it.

Persistence: MongoDB (`site_content` collection) when connected, plus a JSON file
under `<backend>/data/site_content.json` so edits survive restarts in local/dev.
Sections missing from storage fall back to `app/data/default_site_content.json`.
"""
import copy
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, UploadFile, File
from fastapi.responses import JSONResponse
from app.core.database import db_manager
from app.core.security import require_admin
from app.core.cache_gateway import gateway_cache
from app.core.config import settings
from app.services.seed_service import store
from app.services.cloudinary_service import upload_image

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULTS_PATH = BACKEND_ROOT / "app" / "data" / "default_site_content.json"
STORE_PATH = BACKEND_ROOT / "data" / "site_content.json"
MAX_SECTION_BYTES = 256 * 1024
ADMIN_PREFIX = "admin_"

router = APIRouter(tags=["Site Content CMS"])


def _load_defaults() -> Dict[str, Any]:
    with DEFAULTS_PATH.open(encoding="utf-8") as f:
        return json.load(f)


DEFAULTS: Dict[str, Any] = _load_defaults()


class _ContentCache:
    """In-process cache of stored overrides (section -> data) with an update stamp."""

    def __init__(self) -> None:
        self.sections: Dict[str, Any] = {}
        self.updated_at: str = datetime.now(timezone.utc).isoformat()
        self.loaded = False

    def load_file(self) -> None:
        if STORE_PATH.exists():
            try:
                raw = json.loads(STORE_PATH.read_text(encoding="utf-8"))
                self.sections = raw.get("sections", {})
                self.updated_at = raw.get("updated_at", self.updated_at)
            except Exception as e:  # corrupted file should not take the site down
                logger.error(f"Could not read {STORE_PATH}: {e}")
        self.loaded = True

    def write_file(self) -> None:
        STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORE_PATH.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"updated_at": self.updated_at, "sections": self.sections}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(STORE_PATH)


cache = _ContentCache()


async def _ensure_loaded() -> None:
    if cache.loaded:
        return
    cache.load_file()
    if db_manager.is_connected and db_manager.db is not None:
        try:
            async for doc in db_manager.db.site_content.find({}):
                cache.sections[doc["_id"]] = doc.get("data")
        except Exception as e:
            logger.warning(f"Could not read site_content from MongoDB: {e}")

    # One-time idempotent migration: ensure logout redirects to /login and protects /profile routes
    auth_ov = cache.sections.get("auth_signup")
    if isinstance(auth_ov, dict) and not auth_ov.get("logout_redirect_default_v1"):
        if not str(auth_ov.get("logout_redirect_path") or "").strip():
            auth_ov["logout_redirect_path"] = "/login"
        if isinstance(auth_ov.get("protected_routes_on_logout"), list):
            for pr in ("/profile", "/resume-builder"):
                if pr not in auth_ov["protected_routes_on_logout"]:
                    auth_ov["protected_routes_on_logout"].append(pr)
        if "require_auth_for_public_profile" not in auth_ov:
            auth_ov["require_auth_for_public_profile"] = True
        auth_ov["logout_redirect_default_v1"] = True
        cache.sections["auth_signup"] = auth_ov
        await _persist("auth_signup")

    # Adopt the compact jobs layout for installations still using the original
    # full-width defaults. Preserve individually customized values.
    jobs_ov = cache.sections.get("jobs_search")
    if isinstance(jobs_ov, dict) and not jobs_ov.get("compact_layout_migrated_v1"):
        if jobs_ov.get("max_container_px", 0) == 0:
            legacy = {
                "max_container_px": 0,
                "side_gutter_px": 4,
                "left_pane_width_pct": 32,
                "show_list_thumbnails": False,
                "job_title_size_px": 24,
                "job_heading_size_px": 17,
                "job_body_size_px": 15,
                "job_body_line_height": 1.65,
                "job_body_font_family": "poppins",
            }
            for key, old_value in legacy.items():
                if key in jobs_ov and jobs_ov[key] == old_value:
                    jobs_ov[key] = DEFAULTS["jobs_search"][key]
            jobs_ov["compact_layout_migrated_v1"] = True
            await _persist("jobs_search")


async def get_cms_section(section: str) -> Dict[str, Any]:
    """Load merged CMS section (MongoDB overrides on top of default_site_content.json)."""
    await _ensure_loaded()
    if section not in DEFAULTS:
        val = cache.sections.get(section)
        return val if isinstance(val, dict) else {}
    val = _merged(section)
    return val if isinstance(val, dict) else {}


def get_cms_section_sync(section: str) -> Dict[str, Any]:
    """Synchronous CMS read from in-memory cache/DEFAULTS for middleware and policy helpers."""
    if not cache.loaded:
        cache.load_file()
    if section not in DEFAULTS:
        val = cache.sections.get(section)
        return val if isinstance(val, dict) else {}
    val = _merged(section)
    return val if isinstance(val, dict) else {}


async def _persist(section: str) -> None:
    cache.updated_at = datetime.now(timezone.utc).isoformat()
    cache.write_file()
    if db_manager.is_connected and db_manager.db is not None:
        try:
            if section in cache.sections:
                await db_manager.db.site_content.replace_one(
                    {"_id": section}, {"_id": section, "data": cache.sections[section]}, upsert=True
                )
            else:
                await db_manager.db.site_content.delete_one({"_id": section})
        except Exception as e:
            logger.warning(f"Could not write site_content to MongoDB: {e}")


NON_US_LEGACY_CITIES = {"kolkata", "mumbai", "delhi", "bengaluru", "london"}


def _merged(section: str) -> Any:
    default_val = copy.deepcopy(DEFAULTS[section])
    if section in cache.sections:
        override = copy.deepcopy(cache.sections[section])
        if isinstance(default_val, dict) and isinstance(override, dict):
            data = {**default_val, **override}
        else:
            data = override
    else:
        data = default_val
    if section == "contact" and isinstance(data, dict):
        # Existing CMS overrides may still contain the old India-only label.
        if data.get("phone_label") == "Indian mobile number":
            data["phone_label"] = default_val["phone_label"]
    if section == "profile_page" and isinstance(data, dict):
        from urllib.parse import urlsplit

        origin = str(data.get("public_profile_origin") or settings.FRONTEND_URL).strip()
        try:
            parsed = urlsplit(origin)
            if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username:
                raise ValueError
            data["public_profile_origin"] = f"{parsed.scheme}://{parsed.netloc}"
        except ValueError:
            data["public_profile_origin"] = settings.FRONTEND_URL.rstrip("/")
        for key, minimum, maximum in (
            ("layout_width_px", 1000, 2000),
            ("rail_width_px", 240, 400),
            ("rail_gap_px", 8, 40),
            ("profile_about_limit", 60, 3000),
            ("profile_skills_limit", 1, 100),
        ):
            try:
                data[key] = max(minimum, min(maximum, int(data[key])))
            except (ValueError, TypeError, OverflowError):
                data[key] = default_val[key]
        for key in ("left_rail", "right_rail"):
            if not isinstance(data[key], list):
                data[key] = default_val[key]
            data[key] = [card for card in data[key] if isinstance(card, str)]
    elif section == "hero" and isinstance(data, dict):
        cities = data.get("cities")
        if not isinstance(cities, list) or any(str(c).strip().lower() in NON_US_LEGACY_CITIES for c in cities):
            data["cities"] = copy.deepcopy(DEFAULTS["hero"]["cities"])
        data["countries"] = ["USA"]
    elif section == "categories" and isinstance(data, dict):
        from app.routers.categories import category_content

        data = category_content(data)
    elif section == "site" and isinstance(data, dict) and isinstance(data.get("nav"), list):
        default_vis_by_href: Dict[str, str] = {}
        for nav_item in DEFAULTS.get("site", {}).get("nav", []):
            if nav_item.get("href") and nav_item.get("visibility"):
                default_vis_by_href[str(nav_item["href"])] = str(nav_item["visibility"])
            for child in nav_item.get("children") or []:
                if child.get("href") and child.get("visibility"):
                    default_vis_by_href[str(child["href"])] = str(child["visibility"])

        for nav_item in data["nav"]:
            if not isinstance(nav_item, dict):
                continue
            if not nav_item.get("visibility") and nav_item.get("href") in default_vis_by_href:
                nav_item["visibility"] = default_vis_by_href[str(nav_item["href"])]
            children = nav_item.get("children")
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict) and not child.get("visibility") and child.get("href") in default_vis_by_href:
                        child["visibility"] = default_vis_by_href[str(child["href"])]
    elif section == "jobs_search" and isinstance(data, dict):
        for key, low, high in (
            ("job_title_size_px", 18, 32),
            ("job_heading_size_px", 15, 22),
            ("job_body_size_px", 14, 19),
            ("job_body_line_height", 1.4, 2.0),
            ("max_container_px", 0, 2000),
            ("side_gutter_px", 0, 40),
            ("left_pane_width_pct", 24, 50),
            ("job_result_padding_y_px", 6, 28),
            ("job_result_padding_x_px", 8, 32),
            ("job_detail_padding_px", 12, 40),
            ("job_match_padding_px", 8, 32),
        ):
            try:
                data[key] = min(high, max(low, float(data[key])))
            except (ValueError, TypeError, OverflowError):
                data[key] = default_val[key]
        for key in ("normalize_job_text", "remove_repeated_job_title"):
            if not isinstance(data[key], bool):
                data[key] = default_val[key]
        for key in ("job_font_family", "job_body_font_family"):
            if data[key] not in ("jakarta", "poppins", "system"):
                data[key] = default_val[key]
        if not isinstance(data["job_list_link_color"], str) or not re.fullmatch(
            r"#[0-9a-fA-F]{6}", data["job_list_link_color"]
        ):
            data["job_list_link_color"] = default_val["job_list_link_color"]
    elif section == "post_job" and isinstance(data, dict):
        mon = getattr(store, "monetization_config", None) or {}
        if mon.get("job_post_cooldown_minutes") is not None:
            try:
                mins = max(0, int(mon["job_post_cooldown_minutes"]))
                data["job_post_cooldown_minutes"] = mins
                data["post_cooldown_seconds"] = mins * 60
            except (TypeError, ValueError):
                pass
        if mon.get("job_description_min_words") is not None:
            try:
                w = max(1, int(mon["job_description_min_words"]))
                data["job_description_min_words"] = w
                data["min_description_words"] = w
            except (TypeError, ValueError):
                pass
        if mon.get("job_description_min_chars") is not None:
            try:
                c = max(1, int(mon["job_description_min_chars"]))
                data["job_description_min_chars"] = c
                data["min_description_length"] = c
            except (TypeError, ValueError):
                pass
    return data


def _require_known(section: str) -> None:
    if section not in DEFAULTS:
        raise HTTPException(status_code=404, detail=f"Unknown content section '{section}'")


def _audit(admin: dict, action: str, section: str) -> None:
    store.audit_logs.append({
        "id": f"log_{uuid.uuid4().hex[:8]}",
        "admin_email": admin.get("email", "admin"),
        "action": action,
        "resource_type": "CONTENT",
        "resource_id": section,
        "details": f"{action.replace('_', ' ').title()} for section '{section}'",
        "timestamp": datetime.now(timezone.utc),
    })


@router.post("/content/upload-image")
@router.post("/admin/content/upload-image")
async def upload_cms_image(
    file: UploadFile = File(...)
):
    """
    Upload an image (photo, banner, logo, avatar) for CMS content.
    Uploads directly to Cloudinary CDN, or falls back to local storage.
    Returns the public image URL.
    """
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Uploaded file must be a valid image (PNG, JPG, WEBP, GIF, SVG)")
    
    file_bytes = await file.read()
    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(file_bytes) > max_bytes:
        raise HTTPException(status_code=413, detail=f"Image size exceeds limit of {settings.MAX_UPLOAD_SIZE_MB}MB")

    # 1. Try Cloudinary CDN first
    cloudinary_result = upload_image(file_bytes, folder="desijobs/cms")
    if cloudinary_result and cloudinary_result.get("url"):
        return {
            "success": True,
            "url": cloudinary_result["url"],
            "storage": "cloudinary",
            "format": cloudinary_result.get("format")
        }

    # 2. Fallback to persistent local uploads directory
    cms_dir = Path(settings.UPLOAD_DIR) / "cms"
    cms_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(file.filename or "image.jpg").suffix.lower() or ".jpg"
    filename = f"cms_{uuid.uuid4().hex[:12]}{ext}"
    target_path = cms_dir / filename
    target_path.write_bytes(file_bytes)
    
    return {
        "success": True,
        "url": f"/uploads/cms/{filename}",
        "storage": "local"
    }


# ---------------------------------------------------------------- public

def _etag_for(tag: str) -> str:
    digest = hashlib.sha1(tag.encode("utf-8")).hexdigest()[:16]
    return f'W/"{digest}"'


@router.get("/content")
async def get_public_content(request: Request, response: Response):
    """All public website sections (admin_* dashboards are excluded)."""
    await _ensure_loaded()
    etag = _etag_for(f"pub:{cache.updated_at}:{store.catalog_version}")
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return {
        "updated_at": cache.updated_at,
        "sections": {k: _merged(k) for k in DEFAULTS if not k.startswith(ADMIN_PREFIX)},
    }


@router.get("/content/{section}")
async def get_public_section(section: str, request: Request, response: Response):
    _require_known(section)
    if section.startswith(ADMIN_PREFIX):
        raise HTTPException(status_code=404, detail=f"Unknown content section '{section}'")
    await _ensure_loaded()
    etag = _etag_for(f"pub:{section}:{cache.updated_at}:{store.catalog_version}")
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return _merged(section)


# ---------------------------------------------------------------- admin

@router.get("/admin/content")
async def get_all_content(request: Request, response: Response, admin: dict = Depends(require_admin)):
    await _ensure_loaded()
    etag = _etag_for(f"adm:{cache.updated_at}")
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return {
        "updated_at": cache.updated_at,
        "sections": {k: _merged(k) for k in DEFAULTS},
        "customized": sorted(cache.sections.keys()),
    }


@router.get("/admin/content/{section}")
async def get_admin_section(section: str, admin: dict = Depends(require_admin)):
    _require_known(section)
    await _ensure_loaded()
    return _merged(section)


@router.put("/admin/content/{section}")
async def update_section(section: str, data: Any = Body(...), admin: dict = Depends(require_admin)):
    _require_known(section)
    if type(data) is not type(DEFAULTS[section]):
        raise HTTPException(status_code=422, detail=f"Section '{section}' must be a JSON {type(DEFAULTS[section]).__name__}")
    if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > MAX_SECTION_BYTES:
        raise HTTPException(status_code=413, detail="Section content is too large")
    await _ensure_loaded()
    if section == "categories":
        # The catalog owns membership, order and counts. CMS controls presentation.
        previous = cache.sections.get(section) or {}
        data = {**previous, **{k: v for k, v in data.items() if k not in ("items", "more_items")}}
        store.catalog_version += 1
        gateway_cache.invalidate_prefixes("/api/v1/jobs")
    cache.sections[section] = data
    await _persist(section)
    if section == "jobs_search":
        store.catalog_version += 1
        gateway_cache.invalidate_prefixes("/api/v1/jobs")
    gateway_cache.invalidate_prefixes("/api/v1/content", "/api/v1/categories")
    _audit(admin, "CONTENT_UPDATED", section)
    saved = _merged(section) if section in ("categories", "jobs_search") else data
    return {"section": section, "data": saved, "updated_at": cache.updated_at}


@router.post("/admin/content/{section}/reset")
async def reset_section(section: str, admin: dict = Depends(require_admin)):
    _require_known(section)
    await _ensure_loaded()
    cache.sections.pop(section, None)
    if section == "categories":
        store.catalog_version += 1
        gateway_cache.invalidate_prefixes("/api/v1/jobs")
    await _persist(section)
    if section == "jobs_search":
        store.catalog_version += 1
        gateway_cache.invalidate_prefixes("/api/v1/jobs")
    gateway_cache.invalidate_prefixes("/api/v1/content", "/api/v1/categories")
    _audit(admin, "CONTENT_RESET", section)
    return {"section": section, "data": _merged(section), "updated_at": cache.updated_at}
