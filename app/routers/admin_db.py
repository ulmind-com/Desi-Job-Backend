from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ValidationError

from app.core.cache_gateway import gateway_cache
from app.core.config import settings
from app.core.database import db_manager
from app.core.pagination import paginate_items
from app.core.security import require_admin
from app.routers.categories import (
    bind_job_category, category_job_counts, delete_category, ordered_categories, sync_store_categories_to_cms, update_category,
)
from app.schemas.category import CategoryUpdate
from app.routers.content import cache as cms_cache, _ensure_loaded, _persist
from app.services.seed_service import store

router = APIRouter(prefix="/admin/db", tags=["Admin Database Explorer"])

REDACT_KEYS = {"password_hash", "password", "secret", "firebase_uid", "otp_code", "otp_hash"}


def _mask_mongo_uri(raw_uri: str) -> Dict[str, Any]:
    uri = (raw_uri or "").strip()
    if not uri:
        return {"masked_uri": "", "cluster_host": "", "db_user": "", "scheme": ""}
    try:
        parsed = urlsplit(uri)
        scheme = parsed.scheme or "mongodb"
        user = parsed.username or ""
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        netloc = f"{user}:****@{host}" if user else host
        masked = urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))
        return {
            "masked_uri": masked,
            "cluster_host": host,
            "db_user": user,
            "scheme": scheme,
        }
    except Exception:
        return {"masked_uri": "mongodb+srv://****", "cluster_host": "", "db_user": "", "scheme": ""}


def _sanitize_doc(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in REDACT_KEYS:
                continue
            out[k] = _sanitize_doc(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_doc(x) for x in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


def _get_collection_Meta() -> List[Dict[str, Any]]:
    return [
        {"name": "categories", "label": "Job Categories", "kind": "dict"},
        {"name": "jobs", "label": "Job Listings", "kind": "dict"},
        {"name": "users", "label": "Users & Employers", "kind": "dict"},
        {"name": "applications", "label": "Job Applications", "kind": "dict"},
        {"name": "resumes", "label": "Resumes", "kind": "dict"},
        {"name": "job_requests", "label": "Contact Inquiries", "kind": "list"},
        {"name": "wallets", "label": "Wallets", "kind": "dict"},
        {"name": "wallet_transactions", "label": "Wallet Ledger", "kind": "list"},
        {"name": "payments", "label": "Stripe Unlock Payments", "kind": "dict"},
        {"name": "site_content", "label": "Website CMS Sections", "kind": "cms"},
        {"name": "monetization_config", "label": "Monetization & Portal Config", "kind": "singleton"},
        {"name": "security_policy", "label": "Security & IP Policy", "kind": "singleton"},
        {"name": "cookie_config", "label": "Cookie Banner Config", "kind": "singleton"},
        {"name": "blocked_ips", "label": "Blocked IPs", "kind": "dict"},
    ]


def _read_collection_records(name: str) -> List[Dict[str, Any]]:
    if name == "categories":
        counts = category_job_counts()
        return [_sanitize_doc({**cat, "jobs_count": counts.get(cat["id"], 0)}) for cat in ordered_categories()]
    if name in ("jobs", "users", "applications", "resumes", "wallets", "payments", "blocked_ips"):
        bucket = getattr(store, name, {}) or {}
        if isinstance(bucket, dict):
            rows = []
            for k, v in bucket.items():
                if isinstance(v, dict):
                    row = dict(v)
                    row.setdefault("id", str(k))
                    rows.append(_sanitize_doc(row))
                else:
                    rows.append({"id": str(k), "value": _sanitize_doc(v)})
            return rows
    if name in ("job_requests", "wallet_transactions"):
        bucket = getattr(store, name, []) or []
        return [
            _sanitize_doc({"id": str(item.get("id") or i), **item} if isinstance(item, dict) else {"id": str(i), "value": item})
            for i, item in enumerate(bucket)
        ]
    if name == "site_content":
        return [
            {"id": sec, "section": sec, "data": _sanitize_doc(val)}
            for sec, val in (cms_cache.sections or {}).items()
        ]
    if name in ("monetization_config", "security_policy", "cookie_config"):
        val = getattr(store, name, {}) or {}
        return [{"id": name, **(_sanitize_doc(val) if isinstance(val, dict) else {"value": _sanitize_doc(val)})}]
    raise HTTPException(status_code=404, detail=f"Unknown collection: {name}")


@router.get("/overview")
async def get_db_overview(request: Request, admin: dict = Depends(require_admin)):
    """Return live MongoDB connection summary, sanitized DB links, backend API links, and CMS sync health."""
    await _ensure_loaded()
    uri_info = _mask_mongo_uri(settings.MONGODB_URI)
    public_origin = (settings.API_PUBLIC_URL or "").strip().rstrip("/")
    req_origin = str(request.base_url).rstrip("/")
    api_root = public_origin or req_origin
    api_v1 = f"{api_root}{settings.API_V1_STR}"

    cms_cats = cms_cache.sections.get("categories") or {}
    cms_items = (cms_cats.get("items") or []) + (cms_cats.get("more_items") or [])
    cms_names = {str(x.get("name") or "").strip().lower() for x in cms_items if isinstance(x, dict)}
    active_cats = [c for c in store.categories.values() if c.get("is_active", True)]
    missing_in_cms = [c.get("name") for c in active_cats if str(c.get("name") or "").strip().lower() not in cms_names]

    mongo_collections: List[Dict[str, Any]] = []
    if db_manager.is_connected and db_manager.db is not None:
        try:
            col_names = await db_manager.db.list_collection_names()
            for col in sorted(col_names):
                try:
                    cnt = await db_manager.db[col].estimated_document_count()
                except Exception:
                    cnt = 0
                mongo_collections.append({"name": col, "documents": cnt})
        except Exception:
            mongo_collections = []

    collections_summary = []
    for meta in _get_collection_Meta():
        try:
            recs = _read_collection_records(meta["name"])
            collections_summary.append({**meta, "count": len(recs)})
        except Exception:
            collections_summary.append({**meta, "count": 0})

    return {
        "database": {
            "connected": bool(db_manager.is_connected),
            "database_name": settings.DATABASE_NAME,
            "environment": settings.ENVIRONMENT,
            **uri_info,
            "compass_uri_template": (
                f"{uri_info['masked_uri'].rstrip('/')}/{settings.DATABASE_NAME}"
                if uri_info["masked_uri"]
                else ""
            ),
            "atlas_console_url": "https://cloud.mongodb.com/",
            "mongo_collections": mongo_collections,
            "credential_note": "Passwords in connection strings are masked for Admin UI security; full MONGODB_URI is stored in server .env.",
        },
        "api_links": [
            {"label": "Health Check", "url": f"{api_root}/health", "method": "GET"},
            {"label": "Public Categories (All)", "url": f"{api_v1}/categories?limit=100", "method": "GET"},
            {"label": "CMS Categories (Homepage / Grid)", "url": f"{api_v1}/content/categories", "method": "GET"},
            {"label": "CMS Post-Job Options & Defaults", "url": f"{api_v1}/content/post_job", "method": "GET"},
            {"label": "All Public CMS Sections", "url": f"{api_v1}/content", "method": "GET"},
            {"label": "Public Jobs Listing", "url": f"{api_v1}/jobs?page=1&limit=20", "method": "GET"},
            {"label": "Job Filter Facets", "url": f"{api_v1}/jobs/filters", "method": "GET"},
            {"label": "Monetization & Portal Config", "url": f"{api_v1}/billing/monetization-config", "method": "GET"},
            {"label": "Security Policy (Public)", "url": f"{api_v1}/security/policy", "method": "GET"},
        ],
        "sync_status": {
            "store_categories_count": len(active_cats),
            "cms_categories_count": len(cms_items),
            "missing_in_cms": missing_in_cms,
            "catalog_version": int(getattr(store, "catalog_version", 1)),
            "gateway_cache_entries": len(getattr(gateway_cache, "_store", {})),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        },
        "collections": collections_summary,
    }


@router.post("/sync-all")
async def sync_db_to_cms_and_clear_cache(admin: dict = Depends(require_admin)):
    """Force full sync from DB categories & store -> Website CMS, MongoDB primary state, and Edge/Gateway caches."""
    sync_res = await sync_store_categories_to_cms()
    store.save_state(bump_catalog=True)
    gateway_cache.invalidate_prefixes("/api/v1")
    return {
        "ok": True,
        "synced_categories": sync_res,
        "catalog_version": int(getattr(store, "catalog_version", 1)),
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/collections/{collection_name}")
async def list_db_collection_records(
    collection_name: str,
    q: Optional[str] = Query(None),
    record_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    admin: dict = Depends(require_admin),
):
    await _ensure_loaded()
    records = _read_collection_records(collection_name)
    if record_id:
        records = [r for r in records if str(r.get("id")) == record_id]
    if q and q.strip():
        needle = q.strip().lower()
        records = [r for r in records if needle in str(r).lower()]
    paged, meta = paginate_items(records, page, limit)
    return {"collection": collection_name, "items": paged, **meta}


class AdminDbRecordPatch(BaseModel):
    updates: Dict[str, Any]


@router.patch("/collections/{collection_name}/{item_id}")
async def patch_db_collection_record(
    collection_name: str,
    item_id: str,
    req: AdminDbRecordPatch,
    admin: dict = Depends(require_admin),
):
    await _ensure_loaded()
    updates = req.updates or {}
    if not isinstance(updates, dict):
        raise HTTPException(status_code=400, detail="updates must be a JSON object")

    for forbidden in REDACT_KEYS:
        updates.pop(forbidden, None)

    if collection_name == "categories":
        if "id" in updates and updates["id"] != item_id:
            raise HTTPException(status_code=422, detail="Category ID cannot be changed.")
        try:
            patch = CategoryUpdate.model_validate(updates)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="Invalid category fields.") from exc
        item = await update_category(item_id, patch, admin)
        return {"ok": True, "item": _sanitize_doc(item)}

    if collection_name in ("jobs", "users", "applications", "resumes", "wallets", "blocked_ips"):
        bucket = getattr(store, collection_name, {})
        if item_id not in bucket or not isinstance(bucket[item_id], dict):
            raise HTTPException(status_code=404, detail="Record not found")
        if collection_name == "jobs":
            bind_job_category(updates)
        bucket[item_id].update(updates)
        if "updated_at" in bucket[item_id] or collection_name == "jobs":
            bucket[item_id]["updated_at"] = datetime.now(timezone.utc)
        store.save_state(bump_catalog=True)
        if collection_name == "jobs":
            await sync_store_categories_to_cms()
        gateway_cache.invalidate_prefixes("/api/v1")
        return {"ok": True, "item": _sanitize_doc(bucket[item_id])}

    if collection_name == "site_content":
        if item_id not in cms_cache.sections:
            raise HTTPException(status_code=404, detail="CMS section not found")
        target = updates.get("data") if isinstance(updates.get("data"), dict) else updates
        if item_id == "categories":
            target = {key: value for key, value in target.items() if key not in ("items", "more_items")}
            store.catalog_version += 1
        cms_cache.sections[item_id] = {**(cms_cache.sections.get(item_id) or {}), **target}
        await _persist(item_id)
        gateway_cache.invalidate_prefixes("/api/v1")
        return {"ok": True, "item": {"id": item_id, "section": item_id, "data": _sanitize_doc(cms_cache.sections[item_id])}}

    if collection_name in ("monetization_config", "security_policy", "cookie_config"):
        cfg = getattr(store, collection_name, {})
        if not isinstance(cfg, dict):
            raise HTTPException(status_code=400, detail="Config store invalid")
        cfg.update(updates)
        cfg["updated_at"] = datetime.now(timezone.utc).isoformat()
        cfg["updated_by"] = admin.get("email")
        store.save_state(bump_catalog=True)
        gateway_cache.invalidate_prefixes("/api/v1")
        return {"ok": True, "item": _sanitize_doc(cfg)}

    raise HTTPException(status_code=400, detail=f"Inline patch not enabled for {collection_name}")


@router.delete("/collections/{collection_name}/{item_id}")
async def delete_db_collection_record(
    collection_name: str,
    item_id: str,
    admin: dict = Depends(require_admin),
):
    if collection_name not in ("categories", "jobs", "applications", "resumes", "blocked_ips", "job_requests"):
        raise HTTPException(status_code=400, detail=f"Delete not supported for {collection_name}")

    if collection_name == "categories":
        await delete_category(item_id, admin)
        return {"ok": True, "deleted_id": item_id}
    if collection_name == "job_requests":
        idx = next((i for i, r in enumerate(store.job_requests) if str(r.get("id") or i) == item_id), None)
        if idx is None:
            raise HTTPException(status_code=404, detail="Record not found")
        store.job_requests.pop(idx)
    else:
        bucket = getattr(store, collection_name, {})
        if item_id not in bucket:
            raise HTTPException(status_code=404, detail="Record not found")
        del bucket[item_id]

    store.save_state(bump_catalog=True)
    if collection_name == "jobs":
        await sync_store_categories_to_cms()
    gateway_cache.invalidate_prefixes("/api/v1")
    return {"ok": True, "deleted_id": item_id}
