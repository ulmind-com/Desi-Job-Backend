"""Member follows, connection invitations and network discovery."""
import asyncio
import re
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Literal

from app.core.security import get_current_user_payload
from app.services.seed_service import store

router = APIRouter(prefix="/network", tags=["Network"])
_lock = asyncio.Lock()


class FollowInput(BaseModel):
    following: bool


class DismissInput(BaseModel):
    dismissed: bool


class DiscoveryInput(BaseModel):
    enabled: bool


class ResponseInput(BaseModel):
    action: Literal["accept", "decline"]


def active(uid):
    return uid in store.users and store.users[uid].get("is_active", True)


def discoverable(uid):
    return (active(uid) and uid != "user_admin_001"
            and store.users[uid].get("role") not in ("admin", "super_admin")
            and store.users[uid].get("network_discovery_enabled", True) is not False)


def member(uid):
    if not active(uid):
        raise HTTPException(404, "Member not found")
    u = store.users[uid]
    return {"id": uid, "name": u.get("name") or "Member", "role": u.get("role") or "", "avatar_url": u.get("avatar_url") or "",
            "headline": u.get("headline") or "", "location": u.get("location") or u.get("preferred_location") or "",
            "banner_url": u.get("banner_url") or "", "is_verified": bool(u.get("is_verified")),
            "company": u.get("current_company") or ""}


def viewer_id(payload):
    uid = str(payload.get("sub") or "")
    if not active(uid):
        raise HTTPException(401, "Account unavailable")
    return uid


def following_ids(uid):
    return {i for i in store.users[uid].get("network_following") or [] if active(i) and i != uid}


class NetworkGraph:
    def __init__(self):
        self.active_ids = {uid for uid in store.users if active(uid)}
        self.following = {uid: following_ids(uid) for uid in self.active_ids}
        self.followers = {uid: set() for uid in self.active_ids}
        self.connections = {uid: set() for uid in self.active_ids}
        self.incoming = {uid: set() for uid in self.active_ids}
        self.outgoing = {uid: set() for uid in self.active_ids}
        for uid, targets in self.following.items():
            for target in targets:
                self.followers[target].add(uid)
        for sender in self.active_ids:
            for recipient, request in (store.users[sender].get("network_requests") or {}).items():
                if recipient not in self.active_ids or sender == recipient:
                    continue
                if request.get("status") == "accepted":
                    self.connections[sender].add(recipient)
                    self.connections[recipient].add(sender)
                elif request.get("status") == "pending":
                    self.outgoing[sender].add(recipient)
                    self.incoming[recipient].add(sender)


def relation(viewer, target, graph=None):
    summary = member(target)
    graph = graph or NetworkGraph()
    return {"member": summary, "following": target in graph.following[viewer],
            "connected": viewer in graph.connections[target],
            "outgoing": target in graph.outgoing[viewer], "incoming": target in graph.incoming[viewer],
            "counts": {"connections": len(graph.connections[target]), "following": len(graph.following[target]),
                       "followers": len(graph.followers[target])}}


def notify(recipient, actor, title, message):
    nid = "notif_" + uuid4().hex
    store.notifications[nid] = {"id": nid, "user_id": recipient, "actor_id": actor, "title": title,
        "message": message, "type": "network", "link": "/network?tab=invitations" if title == "Connection invitation" else "/profile/" + actor,
        "is_read": False, "created_at": datetime.now(timezone.utc)}


async def persist(snapshots, notifications):
    added_notifications = set(store.notifications) - set(notifications)
    try:
        await store.save_to_mongo(scope="core", strict=True)
    except Exception:
        for uid, snapshot in snapshots.items():
            for field in ("network_following", "network_requests", "network_dismissed", "network_discovery_enabled"):
                if field in snapshot:
                    store.users[uid][field] = snapshot[field]
                else:
                    store.users[uid].pop(field, None)
        for nid in added_notifications:
            store.notifications.pop(nid, None)
        raise HTTPException(503, "Could not save network changes. Please try again.")
    store.save_state()


def snapshot(*ids):
    return ({uid: {k: deepcopy(store.users[uid][k]) for k in ("network_following", "network_requests", "network_dismissed", "network_discovery_enabled")
                   if k in store.users[uid]} for uid in ids}, dict(store.notifications))


def check_target(viewer, target):
    member(target)
    if viewer == target:
        raise HTTPException(400, "You cannot perform this action on your own account")


def network_groups(uid, graph):
    return {"connections": graph.connections[uid], "following": graph.following[uid],
            "followers": graph.followers[uid], "incoming": graph.incoming[uid], "outgoing": graph.outgoing[uid]}


def ordered_relations(uid, ids, graph, offset, limit):
    ordered = sorted(ids, key=lambda i: (member(i)["name"].casefold(), i))
    end = offset + limit
    return [relation(uid, i, graph) for i in ordered[offset:end]], end if end < len(ordered) else None


@router.get("/me")
async def my_network(summary: bool = False, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    graph = NetworkGraph()
    groups = network_groups(uid, graph)
    pages = {} if summary else {k: ordered_relations(uid, v, graph, 0, 30) for k, v in groups.items()}
    return {"discovery_enabled": store.users[uid].get("network_discovery_enabled", True) is not False,
            "counts": {k: len(v) for k, v in groups.items()},
            "groups": {k: pages[k][0] if k in pages else [] for k in groups},
            "next_offsets": {k: pages[k][1] if k in pages else None for k in groups}}


@router.put("/me/discovery")
async def update_discovery(req: DiscoveryInput, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    async with _lock:
        before = snapshot(uid)
        store.users[uid]["network_discovery_enabled"] = req.enabled
        await persist(*before)
    return {"discovery_enabled": req.enabled}


GroupName = Literal["connections", "following", "followers", "incoming", "outgoing"]


@router.get("/me/groups/{group}")
async def network_group(group: GroupName, offset: int = Query(0, ge=0),
                        payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    graph = NetworkGraph()
    items, next_offset = ordered_relations(uid, network_groups(uid, graph)[group], graph, offset, 30)
    return {"members": items, "next_offset": next_offset}


@router.get("/members")
async def discover(q: str = Query("", max_length=100), offset: int = Query(0, ge=0),
                   payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    query = q.strip().casefold()
    graph = NetworkGraph()
    ids = [i for i in store.users if (discoverable(i) or i in graph.connections[uid]) and i != uid and
           (not query or query in " ".join(str(member(i)[k]) for k in ("name", "headline", "location")).casefold())]
    items, next_offset = ordered_relations(uid, ids, graph, offset, 30)
    return {"members": items, "next_offset": next_offset}


def city_key(value):
    return tuple(re.sub(r"\s+", " ", part.strip().casefold()) for part in str(value or "").split(",") if part.strip())


def suggestions_for(uid, graph):
    viewer = store.users[uid]
    city = city_key(viewer.get("location") or viewer.get("preferred_location"))
    skills = {str(s).strip().casefold() for s in viewer.get("skills") or [] if isinstance(s, str)}
    excluded = {uid} | graph.connections[uid] | graph.incoming[uid] | graph.outgoing[uid] | set(viewer.get("network_dismissed") or [])
    ranked = []
    for target in graph.active_ids - excluded:
        if not discoverable(target):
            continue
        u = store.users[target]
        mutual = graph.connections[uid] & graph.connections[target]
        local = bool(city and city == city_key(u.get("location") or u.get("preferred_location")))
        overlap = skills & {str(s).strip().casefold() for s in u.get("skills") or [] if isinstance(s, str)}
        same_role = bool(viewer.get("role") and viewer.get("role") == u.get("role"))
        score = (len(mutual), len(overlap), int(local), int(same_role), bool(u.get("headline")))
        ranked.append((score, target, local, mutual, bool(overlap)))
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return ranked, str(viewer.get("location") or viewer.get("preferred_location") or "").split(",")[0].strip()


@router.get("/suggestions")
async def suggestions(kind: Literal["recommended", "local"] = "recommended",
                      offset: int = Query(0, ge=0), limit: int = Query(8, ge=1, le=50),
                      payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    graph = NetworkGraph()
    ranked, city = suggestions_for(uid, graph)
    # Reserve local members for their own section when there are enough to show.
    local_rows = [row for row in ranked if row[2]]
    other_rows = [row for row in ranked if not row[2]]
    if len(local_rows) > 1 and other_rows:
        eligible_local = {row[1] for row in local_rows[:max(1, len(local_rows) - 8)]}
        featured_rows = [row for row in ranked if not row[2] or row[1] in eligible_local][:8]
        featured_ids = {row[1] for row in featured_rows}
        ranked = featured_rows + [row for row in ranked if row[1] not in featured_ids]
    featured = {row[1] for row in ranked[:8]}
    if kind == "local":
        ranked = [row for row in ranked if row[2] and row[1] not in featured]
    page = ranked[offset:offset + limit]
    items = []
    for _, target, local, mutual, shared_skills in page:
        first = min(mutual, key=lambda i: member(i)["name"].casefold()) if mutual else None
        items.append({**relation(uid, target, graph), "suggestion": {
            "mutual_count": len(mutual), "mutual_member": member(first) if first else None,
            "same_city": local, "shared_skills": shared_skills}})
    end = offset + limit
    return {"members": items, "city": city, "next_offset": end if end < len(ranked) else None}


@router.put("/{target}/dismiss")
async def dismiss_suggestion(target: str, req: DismissInput, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    async with _lock:
        check_target(uid, target)
        dismissed = set(store.users[uid].get("network_dismissed") or [])
        before = snapshot(uid)
        if req.dismissed:
            dismissed.add(target)
        else:
            dismissed.discard(target)
        store.users[uid]["network_dismissed"] = sorted(dismissed)
        await persist(*before)
        return {"dismissed": req.dismissed}


@router.get("/activity")
async def network_activity(payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    items = [n for n in store.notifications.values() if n.get("user_id") == uid and n.get("type") == "network"
             and active(n.get("actor_id"))]
    items.sort(key=lambda n: str(n.get("created_at") or ""), reverse=True)
    return {"items": [{"id": n["id"], "title": n.get("title"), "message": n.get("message"),
                       "created_at": n.get("created_at"), "member": member(n["actor_id"])} for n in items[:30]]}


@router.get("/{target}")
async def get_relation(target: str, payload: dict = Depends(get_current_user_payload)):
    return relation(viewer_id(payload), target)


@router.put("/{target}/follow")
async def follow(target: str, req: FollowInput, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    async with _lock:
        check_target(uid, target)
        ids = following_ids(uid)
        if (target in ids) == req.following:
            return relation(uid, target)
        before = snapshot(uid)
        if req.following:
            ids.add(target)
            notify(target, uid, "New follower", member(uid)["name"] + " followed you.")
        else:
            ids.discard(target)
        store.users[uid]["network_following"] = sorted(ids)
        await persist(*before)
        return relation(uid, target)


@router.post("/{target}/request")
async def request_connection(target: str, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    async with _lock:
        check_target(uid, target)
        r = relation(uid, target)
        if r["connected"] or r["outgoing"]:
            return r
        if r["incoming"]:
            raise HTTPException(409, "This member already invited you. Accept their invitation.")
        before = snapshot(uid)
        requests = deepcopy(store.users[uid].get("network_requests") or {})
        requests[target] = {"status": "pending", "updated_at": datetime.now(timezone.utc).isoformat()}
        store.users[uid]["network_requests"] = requests
        notify(target, uid, "Connection invitation", member(uid)["name"] + " invited you to connect.")
        await persist(*before)
        return relation(uid, target)


@router.delete("/{target}/request")
async def withdraw(target: str, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    async with _lock:
        check_target(uid, target)
        requests = deepcopy(store.users[uid].get("network_requests") or {})
        if requests.get(target, {}).get("status") != "pending":
            raise HTTPException(404, "Pending invitation not found")
        before = snapshot(uid)
        requests.pop(target)
        store.users[uid]["network_requests"] = requests
        await persist(*before)
        return relation(uid, target)


@router.post("/{target}/respond")
async def respond(target: str, req: ResponseInput, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    async with _lock:
        check_target(uid, target)
        requests = deepcopy(store.users[target].get("network_requests") or {})
        if requests.get(uid, {}).get("status") != "pending":
            raise HTTPException(404, "Pending invitation not found")
        before = snapshot(uid, target)
        if req.action == "accept":
            requests[uid] = {"status": "accepted", "updated_at": datetime.now(timezone.utc).isoformat()}
            store.users[uid]["network_following"] = sorted(following_ids(uid) | {target})
            store.users[target]["network_following"] = sorted(following_ids(target) | {uid})
            notify(target, uid, "Connection accepted", member(uid)["name"] + " accepted your invitation.")
        else:
            requests.pop(uid)
        store.users[target]["network_requests"] = requests
        await persist(*before)
        return relation(uid, target)


@router.delete("/{target}/connection")
async def remove_connection(target: str, payload: dict = Depends(get_current_user_payload)):
    uid = viewer_id(payload)
    async with _lock:
        check_target(uid, target)
        for sender, recipient in ((uid, target), (target, uid)):
            requests = deepcopy(store.users[sender].get("network_requests") or {})
            if requests.get(recipient, {}).get("status") == "accepted":
                before = snapshot(sender)
                requests.pop(recipient)
                store.users[sender]["network_requests"] = requests
                await persist(*before)
                return relation(uid, target)
        raise HTTPException(404, "Connection not found")
