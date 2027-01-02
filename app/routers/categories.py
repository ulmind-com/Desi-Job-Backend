import hashlib
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Depends, Query, Request, Response
from app.schemas.category import CategoryCreate, CategoryUpdate
from app.services.job_visuals import style_choices
from app.core.cache_gateway import gateway_cache
from app.core.timezone_utils import parse_dt_utc
from app.services.quota_service import get_monetization_config
from app.core.pagination import paginate_items
from app.core.security import require_admin
from app.routers.content import DEFAULTS, _ensure_loaded, _merged, _persist, cache
from app.services.seed_service import store

router = APIRouter(prefix="/categories", tags=["Job Categories"])


def _default_photo_by_name() -> dict[str, str]:
    cat_defaults = DEFAULTS.get("categories", {})
    overrides = cache.sections.get("categories") or {}
    aliases_raw = {**(cat_defaults.get("photo_aliases") or {}), **(overrides.get("photo_aliases") or {})}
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


def _normalize_slug(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned


def ordered_categories() -> list[dict]:
    rows = [{**cat, "id": cid} for cid, cat in store.categories.items()]
    rows.sort(key=lambda cat: (int(cat.get("display_order") or 0), cat["name"].casefold(), cat["id"]))
    for position, row in enumerate(rows, 1):
        row["display_order"] = position
    return rows


def category_index() -> dict[str, str]:
    """Prefer IDs and current names, then explicit aliases and unambiguous legacy names."""
    index = {}
    photos = _default_photo_by_name()
    by_photo = defaultdict(list)
    for cid, cat in store.categories.items():
        name = cat["name"].strip().casefold()
        index[cid.casefold()] = cid
        index[name] = cid
        if cat.get("slug"):
            index[cat["slug"].casefold()] = cid
        photo = cat.get("photo") or photos.get(name)
        if photo:
            by_photo[photo].append(cid)
    for cid, cat in store.categories.items():
        for alias in cat.get("aliases") or []:
            index.setdefault(alias.strip().casefold(), cid)
        index.setdefault(_normalize_slug(cat["name"]), cid)
    # Older listings used the names in the CMS photo alias table. Never guess
    # between categories sharing an asset, or override a manually set alias list.
    for name, photo in photos.items():
        candidates = by_photo.get(photo, [])
        if len(candidates) == 1 and "aliases" not in store.categories[candidates[0]]:
            index.setdefault(name, candidates[0])
    return index


def resolve_category(value: str, index: dict[str, str] | None = None) -> str | None:
    key = value.strip().casefold()
    if not key:
        return None
    lookup = category_index() if index is None else index
    return lookup.get(key) or lookup.get(_normalize_slug(key))


def job_category_id(job: dict, index: dict[str, str] | None = None) -> str | None:
    cid = job.get("category_id")
    if isinstance(cid, str) and cid in store.categories:
        return cid
    return resolve_category(str(job.get("category") or ""), index)


def move_category(category_id: str, position: int) -> None:
    rows = [row for row in ordered_categories() if row["id"] != category_id]
    rows.insert(max(0, position - 1), {"id": category_id})
    for order, row in enumerate(rows, 1):
        store.categories[row["id"]]["display_order"] = order


def bind_job_category(fields: dict) -> None:
    """Keep the stored display name and ID together on both admin and employer writes."""
    if "category" not in fields and "category_id" not in fields:
        return
    value = str(fields.get("category") or "")
    cid = resolve_category(value) if value else resolve_category(str(fields.get("category_id") or ""))
    if not cid or not store.categories[cid].get("is_active", True):
        raise HTTPException(status_code=422, detail="Select an active category from the current list.")
    fields["category_id"] = cid
    fields["category"] = store.categories[cid]["name"]


def public_jobs():
    days = max(0, int(get_monetization_config().get("default_job_expiry_days") or 0))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    for job in store.jobs.values():
        if job.get("status") != "active" or job.get("moderation_status") != "approved":
            continue
        created = parse_dt_utc(job.get("created_at"))
        if cutoff and created and not job.get("is_featured") and created < cutoff:
            continue
        yield job


def category_job_counts() -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    index = category_index()
    for job in public_jobs():
        cid = job_category_id(job, index)
        if cid:
            counts[cid] += 1
    return counts


def validate_category(name: str, slug: str, current_id: str | None = None) -> None:
    if not name.strip():
        raise HTTPException(status_code=422, detail="Category name is required.")
    if not slug:
        raise HTTPException(status_code=422, detail="Provide a URL slug with letters or numbers.")
    for value in (name, slug):
        existing = resolve_category(value)
        if existing and existing != current_id:
            raise HTTPException(status_code=409, detail="A category already uses this name or slug.")


def category_content(current_cats: dict) -> dict:
    """Project the live catalog over CMS presentation settings, ignoring saved counts."""

    default_photos = _default_photo_by_name()
    counts = category_job_counts()

    existing_meta: dict[str, dict] = {}
    for g in ("items", "more_items"):
        for item in current_cats.get(g) or []:
            if isinstance(item, dict) and item.get("name"):
                existing_meta[str(item.get("id") or item["name"]).strip().lower()] = item

    active_cats = [cat for cat in ordered_categories() if cat.get("is_active", True)]
    try:
        limit = max(1, int(current_cats.get("home_category_limit")))
    except (TypeError, ValueError, OverflowError):
        limit = DEFAULTS["categories"]["home_category_limit"]
    current_cats["home_category_limit"] = limit

    items_list = []
    more_list = []
    for idx, c in enumerate(active_cats):
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        nl = name.lower()
        cid = str(c.get("id") or "")
        prev = existing_meta.get(cid.lower(), existing_meta.get(nl, {}))
        live_count = counts.get(cid, 0)
        photo = (
            str(c.get("photo") or "").strip()
            or str(prev.get("photo") or "").strip()
            or default_photos.get(nl, "")
        )
        entry = {
            "id": cid,
            "name": name,
            "slug": _normalize_slug(str(c.get("slug") or name)),
            "icon": c.get("icon") or prev.get("icon") or "Briefcase",
            "photo": photo,
            "jobs_count": live_count,
            "display_order": c.get("display_order"),
            "count": live_count,
        }
        if idx < limit:
            items_list.append(entry)
        else:
            more_list.append(entry)

    current_cats["items"] = items_list
    current_cats["more_items"] = more_list
    return current_cats


async def sync_store_categories_to_cms() -> dict[str, int]:
    await _ensure_loaded()
    current_cats = _merged("categories")
    items_list = current_cats["items"]
    more_list = current_cats["more_items"]
    # Store only presentation metadata, never a snapshot of opening counts.
    for entry in items_list + more_list:
        entry.pop("jobs_count", None)
        entry.pop("count", None)
    cache.sections["categories"] = current_cats
    await _persist("categories")
    gateway_cache.invalidate_prefixes("/api/v1/categories", "/api/v1/content", "/api/v1/jobs")
    return {
        "total_synced": len(items_list) + len(more_list),
        "items": len(items_list),
        "more_items": len(more_list),
    }


@router.get("/visual-styles")
async def get_visual_styles():
    return style_choices()


def validate_visual_style(value):
    if value and value not in {s["key"] for s in style_choices()}:
        raise HTTPException(status_code=422, detail="Unknown visual style.")


@router.get("")
async def list_categories(
    request: Request,
    response: Response,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    active_only: bool = False,
):
    etag_seed = f"cats:{store.catalog_version}:{len(store.categories)}:{page}:{limit}:{active_only}"
    etag = f'W/"{hashlib.sha1(etag_seed.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag

    counts = category_job_counts()

    default_photos = _default_photo_by_name()
    cats = []
    index = category_index()
    for cat in ordered_categories():
        cat_id = cat["id"]
        if active_only and not cat.get("is_active", True):
            continue
        c_copy = cat
        name_lower = str(cat.get("name") or "").strip().lower()
        if "photo" not in c_copy or not c_copy.get("photo"):
            c_copy["photo"] = default_photos.get(name_lower, "")
        c_copy["jobs_count"] = counts.get(cat_id, 0)
        if active_only:
            c_copy.pop("aliases", None)
        else:
            c_copy["aliases"] = cat.get("aliases", [
                alias for alias, target in index.items()
                if target == cat_id and alias in default_photos and alias != name_lower
            ])
        cats.append(c_copy)

    paged, meta = paginate_items(cats, page, limit)
    return {"items": paged, **meta}

@router.post("")
async def create_category(req: CategoryCreate, admin: dict = Depends(require_admin)):
    validate_visual_style(req.visual_style_key)
    clean_slug = _normalize_slug(req.slug or req.name)
    validate_category(req.name, clean_slug)
    cat_id = f"cat_{clean_slug}"
    if cat_id in store.categories:
        raise HTTPException(status_code=409, detail="Category with this slug already exists")
        
    now = datetime.now(timezone.utc)
    new_cat = {
        "id": cat_id,
        "name": req.name.strip(),
        "slug": clean_slug,
        "icon": req.icon or "Briefcase",
        "visual_style_key": req.visual_style_key,
        "photo": req.photo or "",
        "description": req.description,
        "is_active": req.is_active,
        "display_order": req.display_order,
        "created_at": now,
        "updated_at": now
    }
    store.categories[cat_id] = new_cat
    move_category(cat_id, req.display_order or len(store.categories))
    store.save_state(immediate=True, bump_catalog=True)
    await sync_store_categories_to_cms()
    return {**new_cat, "jobs_count": category_job_counts().get(cat_id, 0)}

@router.patch("/{category_id}")
async def update_category(category_id: str, req: CategoryUpdate, admin: dict = Depends(require_admin)):
    cat = store.categories.get(category_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")

    old_name = str(cat.get("name") or "").strip()
    data = req.model_dump(exclude_unset=True, exclude_none=True)
    validate_visual_style(data.get("visual_style_key"))
    name = data.get("name", old_name).strip()
    slug = _normalize_slug(data.get("slug") or cat.get("slug") or name)
    validate_category(name, slug, category_id)
    position = data.pop("display_order", None)
    if position is not None and not 1 <= position <= len(store.categories):
        raise HTTPException(status_code=422, detail="Display position is outside the category list.")
    if "aliases" in data:
        aliases = list(dict.fromkeys(alias.strip() for alias in data["aliases"] if alias.strip()))
        index = category_index()
        for alias in aliases:
            existing = resolve_category(alias, index)
            if existing and existing != category_id:
                raise HTTPException(status_code=409, detail=f"Already assigned to another category: {alias}")
        data["aliases"] = aliases
    if name != old_name or slug != cat.get("slug"):
        index = category_index()
        for job in store.jobs.values():
            linked_id = job_category_id(job, index)
            if linked_id == category_id:
                job.update(category=name, category_id=category_id)
    cat.update(data, name=name, slug=slug)
    if position is not None:
        move_category(category_id, position)
    cat["updated_at"] = datetime.now(timezone.utc)
    store.save_state(immediate=True, bump_catalog=True)
    await sync_store_categories_to_cms()
    return {**cat, "jobs_count": category_job_counts().get(category_id, 0)}

@router.delete("/{category_id}")
async def delete_category(category_id: str, admin: dict = Depends(require_admin)):
    if category_id not in store.categories:
        raise HTTPException(status_code=404, detail="Category not found")
    index = category_index()
    if any(job_category_id(job, index) == category_id for job in store.jobs.values()):
        raise HTTPException(status_code=409, detail="This category has linked jobs. Deactivate it or reassign the jobs first.")
    del store.categories[category_id]
    for row in ordered_categories():
        store.categories[row["id"]]["display_order"] = row["display_order"]
    store.save_state(immediate=True, bump_catalog=True)
    await sync_store_categories_to_cms()
    return {"message": "Category deleted successfully"}
