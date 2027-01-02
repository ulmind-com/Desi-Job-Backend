"""Member follows, connection invitations and network discovery."""
import asyncio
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


class ResponseInput(BaseModel):
    action: Literal["accept", "decline"]


def active(uid):
    return uid in store.users and store.users[uid].get("is_active", True)


def member(uid):
    if not active(uid):
        raise HTTPException(404, "Member not found")
    u = store.users[uid]
    return {"id": uid, "name": u.get("name") or "Member", "avatar_url": u.get("avatar_url") or "",
            "headline": u.get("headline") or "", "location": u.get("location") or u.get("preferred_location") or ""}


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
            for field in ("network_following", "network_requests"):
                if field in snapshot:
                    store.users[uid][field] = snapshot[field]
                else:
                    store.users[uid].pop(field, None)
        for nid in added_notifications:
            store.notifications.pop(nid, None)
        raise HTTPException(503, "Could not save network changes. Please try again.")
    store.save_state()


def snapshot(*ids):
    return ({uid: {k: deepcopy(store.users[uid][k]) for k in ("network_following", "network_requests")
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
    return {"counts": {k: len(v) for k, v in groups.items()},
            "groups": {k: pages[k][0] if k in pages else [] for k in groups},
            "next_offsets": {k: pages[k][1] if k in pages else None for k in groups}}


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
    ids = [i for i in store.users if active(i) and i != uid and
           (not query or query in " ".join(str(member(i)[k]) for k in ("name", "headline", "location")).casefold())]
    graph = NetworkGraph()
    items, next_offset = ordered_relations(uid, ids, graph, offset, 30)
    return {"members": items, "next_offset": next_offset}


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
