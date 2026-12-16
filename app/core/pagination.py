from typing import Any, Dict, List, Tuple


def paginate_items(items: List[Any], page: int = 1, limit: int = 20) -> Tuple[List[Any], Dict[str, Any]]:
    """Slice a sorted list into a page and return standard pagination metadata."""
    safe_limit = max(1, min(int(limit or 20), 200))
    safe_page = max(1, int(page or 1))
    total = len(items)
    total_pages = max(1, (total + safe_limit - 1) // safe_limit)
    if safe_page > total_pages:
        safe_page = total_pages
    start = (safe_page - 1) * safe_limit
    sliced = items[start : start + safe_limit]
    meta = {
        "total": total,
        "page": safe_page,
        "limit": safe_limit,
        "total_pages": total_pages,
        "has_next": safe_page < total_pages,
        "has_prev": safe_page > 1,
    }
    return sliced, meta
