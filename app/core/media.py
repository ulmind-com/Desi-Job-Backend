from typing import Any, Dict, Optional


def slim_media_ref(val: Any, max_data_len: int = 2048) -> Optional[str]:
    """Return normal URLs unchanged while stripping oversized inline data: URIs from list payloads."""
    if not isinstance(val, str) or not val:
        return None
    if val.startswith("data:") and len(val) > max_data_len:
        return None
    return val


def slim_resume_snapshot(snap: Any, max_data_len: int = 2048) -> Any:
    """Return a shallow copy of resume dict without oversized base64 photo_url blobs."""
    if not isinstance(snap, dict):
        return snap
    photo = snap.get("photo_url")
    if isinstance(photo, str) and photo.startswith("data:") and len(photo) > max_data_len:
        copied: Dict[str, Any] = snap.copy()
        copied["photo_url"] = None
        return copied
    return snap
