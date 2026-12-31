import hashlib
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Depends, Query, Request, Response
from app.schemas.category import CategoryCreate, CategoryUpdate
from app.core.cache_gateway import gateway_cache
from app.core.pagination import paginate_items
from app.core.security import require_admin
from app.routers.content import DEFAULTS, _ensure_loaded, _merged, _persist, cache
from app.services.seed_service import store

router = APIRouter(prefix="/categories", tags=["Job Categories"])


def _default_photo_by_name() -> dict[str, str]:
    cat_defaults = DEFAULTS.get("categories", {})
    aliases_raw = cat_defaults.get("photo_aliases") or {}
    photos: dict[str, str] = {
        str(k).strip().lower(): str(v)
        for k, v in aliases_raw.items()
        if str(k).strip() and str(v).strip()
    }
    for group_key in ("items", "more_items"):
        for item in cat_defaults.get(group_key, []):
            if isinstance(item, dict) and item.get("name") and item.get("photo"):
                photos[str(item["name"]).strip().lower()] = str(item["photo"])
    return photos


async def _sync_store_categories_to_cms() -> None:
    """Keep public CMS `categories` synchronized with Admin Category CRUD mutations."""
    await _ensure_loaded()
    current_cats = _merged("categories")
    default_photos = _default_photo_by_name()
    active_cats = [
        c for c in store.categories.values()
        if c.get("is_active", True)
    ]
    active_cats.sort(key=lambda x: x.get("display_order", 0))

    items_list = []
    more_list = []
    for idx, c in enumerate(active_cats):
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        photo = str(c.get("photo") or "").strip() or default_photos.get(name.lower(), "")
        entry = {
            "name": name,
            "slug": c.get("slug") or name.lower().replace(" ", "-"),
            "icon": c.get("icon") or "Briefcase",
            "photo": photo,
            "count": int(c.get("jobs_count") or 0),
        }
        if idx < 8:
            items_list.append(entry)
        else:
            more_list.append(entry)

    current_cats["items"] = items_list
    current_cats["more_items"] = more_list
    cache.sections["categories"] = current_cats
    await _persist("categories")
    gateway_cache.invalidate_prefixes("/api/v1/categories", "/api/v1/content", "/api/v1/jobs")


async def _sync_category_photo_to_cms(cat_name: str, photo_url: str) -> None:
    if not cat_name:
        return
    await _ensure_loaded()
    current_cats = _merged("categories")
    needle = cat_name.strip().lower()
    changed = False
    for group_key in ("items", "more_items"):
        group_list = current_cats.get(group_key)
        if isinstance(group_list, list):
            for entry in group_list:
                if isinstance(entry, dict) and str(entry.get("name") or "").strip().lower() == needle:
                    entry["photo"] = photo_url
                    changed = True
    if changed:
        cache.sections["categories"] = current_cats
        await _persist("categories")

@router.get("")
async def list_categories(
    request: Request,
    response: Response,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
):
    etag_seed = f"cats:{store.catalog_version}:{len(store.categories)}:{page}:{limit}"
    etag = f'W/"{hashlib.sha1(etag_seed.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag

    by_cat_name = defaultdict(int)
    by_cat_id = defaultdict(int)
    for j in store.jobs.values():
        if j.get("status") == "active":
            if j.get("category"):
                by_cat_name[j["category"]] += 1
            if j.get("category_id"):
                by_cat_id[j["category_id"]] += 1

    default_photos = _default_photo_by_name()
    cats = []
    for cat_id, cat in store.categories.items():
        c_copy = cat.copy()
        if "photo" not in c_copy or not c_copy.get("photo"):
            c_copy["photo"] = default_photos.get(str(cat.get("name") or "").strip().lower(), "")
        c_copy["jobs_count"] = max(by_cat_name.get(cat["name"], 0), by_cat_id.get(cat_id, 0))
        cats.append(c_copy)

    cats.sort(key=lambda x: x.get("display_order", 0))
    paged, meta = paginate_items(cats, page, limit)
    return {"items": paged, **meta}

@router.post("")
async def create_category(req: CategoryCreate, admin: dict = Depends(require_admin)):
    cat_id = f"cat_{req.slug}"
    if cat_id in store.categories:
        raise HTTPException(status_code=400, detail="Category with this slug already exists")
        
    now = datetime.now(timezone.utc)
    new_cat = {
        "id": cat_id,
        "name": req.name,
        "slug": req.slug,
        "icon": req.icon or "Briefcase",
        "photo": req.photo or "",
        "description": req.description,
        "is_active": req.is_active,
        "display_order": req.display_order,
        "jobs_count": 0,
        "created_at": now,
        "updated_at": now
    }
    store.categories[cat_id] = new_cat
    store.save_state(bump_catalog=True)
    if req.photo is not None:
        await _sync_category_photo_to_cms(req.name, req.photo)
    await _sync_store_categories_to_cms()
    return new_cat

@router.patch("/{category_id}")
async def update_category(category_id: str, req: CategoryUpdate, admin: dict = Depends(require_admin)):
    cat = store.categories.get(category_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")
        
    data = req.model_dump(exclude_unset=True)
    for k, v in data.items():
        if v is not None:
            cat[k] = v
    cat["updated_at"] = datetime.now(timezone.utc)
    store.save_state(bump_catalog=True)
    if "photo" in data and data["photo"] is not None:
        await _sync_category_photo_to_cms(cat.get("name", ""), str(data["photo"]))
    await _sync_store_categories_to_cms()
    return cat

@router.delete("/{category_id}")
async def delete_category(category_id: str, admin: dict = Depends(require_admin)):
    if category_id not in store.categories:
        raise HTTPException(status_code=404, detail="Category not found")
    del store.categories[category_id]
    store.save_state(bump_catalog=True)
    await _sync_store_categories_to_cms()
    return {"message": "Category deleted successfully"}
