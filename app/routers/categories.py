import hashlib
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Depends, Query, Request, Response
from app.schemas.category import CategoryCreate, CategoryUpdate
from app.core.pagination import paginate_items
from app.core.security import require_admin
from app.services.seed_service import store

router = APIRouter(prefix="/categories", tags=["Job Categories"])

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

    cats = []
    for cat_id, cat in store.categories.items():
        c_copy = cat.copy()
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
        "description": req.description,
        "is_active": req.is_active,
        "display_order": req.display_order,
        "jobs_count": 0,
        "created_at": now,
        "updated_at": now
    }
    store.categories[cat_id] = new_cat
    store.save_state(bump_catalog=True)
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
    return cat

@router.delete("/{category_id}")
async def delete_category(category_id: str, admin: dict = Depends(require_admin)):
    if category_id not in store.categories:
        raise HTTPException(status_code=404, detail="Category not found")
    del store.categories[category_id]
    store.save_state(bump_catalog=True)
    return {"message": "Category deleted successfully"}
