"""Member endorsements and recommendations on profile skills."""
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from app.services.seed_service import store


def member_summary(user_id):
    user = store.users.get(user_id) or {}
    return {"id": user_id, "name": user.get("name") or "Member", "avatar_url": user.get("avatar_url") or ""}


def community_view(target, viewer_id):
    target_id = target["id"]
    endorsements = target.get("skill_endorsements") or {}
    skills = target.get("skills") or []
    skill_data = []
    for skill in skills:
        ids = [uid for uid in endorsements.get(skill, []) if uid in store.users and store.users[uid].get("is_active", True)]
        skill_data.append({"skill": skill, "count": len(ids), "endorsed": viewer_id in ids})
    recs = []
    for rec in target.get("profile_recommendations") or []:
        author_id = rec["author_id"]
        if rec.get("status") != "visible" and viewer_id not in (target_id, author_id):
            continue
        if author_id not in store.users:
            continue
        recs.append({**rec, "author": member_summary(author_id)})
    return {"skills": skill_data, "recommendations": recs}


async def persist_change(target, field, value):
    previous = target.get(field)
    target[field] = value
    try:
        await store.save_to_mongo(scope="core", strict=True)
    except Exception:
        if previous is None:
            target.pop(field, None)
        else:
            target[field] = previous
        raise HTTPException(status_code=503, detail="Could not save changes. Please try again.")
    store.save_state()


def new_recommendation(author_id, text):
    return {"id": str(uuid4()), "author_id": author_id, "text": text, "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat()}


def notify_recommendation(recipient_id, author_id):
    notification_id = f"notif_{uuid4().hex}"
    author = member_summary(author_id)
    store.notifications[notification_id] = {
        "id": notification_id, "user_id": recipient_id, "actor_id": author_id,
        "title": "Profile recommendation",
        "message": f"{author['name']} sent you a profile recommendation for review.",
        "type": "profile_recommendation", "link": "/dashboard?tab=profile",
        "is_read": False, "created_at": datetime.now(timezone.utc),
    }
    store.save_state()
