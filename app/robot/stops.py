"""Stops: the marker rooms along one recorded route, each a destination of that route's map.

How a route becomes stops
-------------------------
While a route is recorded, every marker the rover's camera reads is stored as a checkpoint step, so one
recording can pass several rooms. ``GET /api/map?i=<slot>`` lists them: ``cps: [{x, y, room, step}]``.

* The route's own destination row (one per saved slot, named after the route) becomes the route's FINAL stop.
* Every earlier checkpoint room becomes a further stop of the same route (same ``route_slot``).
* A stop created in advance (``create_stop``: name + room, nothing recorded yet) is adopted by its room number.

Only the final stop can be delivered to with the current firmware (see docs/FIRMWARE_MULTI_STOP_SPEC.md).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Delivery, Destination, EventSeverity, Robot, RouteMap
from app.events.service import log_event
from app.robot.markers import MAX_ROOM, MIN_ROOM

logger = logging.getLogger(__name__)
CM_PER_M = 100.0


class RoomInUseError(ValueError):
    pass


class NoFreeRoomError(ValueError):
    pass


@dataclass
class StopSyncResult:
    route_maps: int = 0
    stops: int = 0
    created: int = 0
    retired: int = 0
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------------------- parsing
def normalize_checkpoints(raw: Any) -> list[dict[str, Any]]:
    """Checkpoints as plain dicts, ordered by step; the dock (room 0), repeats and junk are dropped."""
    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for cp in raw if isinstance(raw, list) else []:
        try:
            room = int(cp["room"])
            step = int(cp.get("step", len(out)))
            x, y = float(cp.get("x", 0.0)), float(cp.get("y", 0.0))
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
        if not MIN_ROOM <= room <= MAX_ROOM or room in seen:
            continue
        seen.add(room)
        out.append({"room": room, "step": step, "x": x, "y": y})
    out.sort(key=lambda c: c["step"])
    return out


def normalize_path(raw: Any) -> list[list[float]]:
    out: list[list[float]] = []
    for point in raw if isinstance(raw, list) else []:
        try:
            out.append([float(point[0]), float(point[1])])
        except (TypeError, ValueError, IndexError):
            continue
    return out[:500]                           # a route has at most 80-120 steps; this only bounds bad input


# ---------------------------------------------------------------------------------------------------
async def _has_deliveries(db: AsyncSession, destination_id: str) -> bool:
    count = await db.scalar(
        select(func.count()).select_from(Delivery).where(
            or_(
                Delivery.destination_id == destination_id,
                Delivery.source_id == destination_id,
                Delivery.source_destination_id == destination_id,
            )
        )
    )
    return bool(count)


async def _unattached_stop(db: AsyncSession, robot: Robot, room: int) -> Destination | None:
    """A stop created in advance for this room that no recorded route has claimed yet."""
    result = await db.execute(
        select(Destination).where(
            Destination.robot_id == str(robot.id),
            Destination.stop_room == room,
            Destination.route_map_id.is_(None),
            Destination.route_slot.is_(None),
        )
    )
    return result.scalars().first()


async def _drop_or_detach(db: AsyncSession, row: Destination, result: StopSyncResult, *, keep_room: bool) -> None:
    """Delete a stop nobody used; a stop with delivery history is kept but taken off the route."""
    if not await _has_deliveries(db, str(row.id)):
        await db.delete(row)
    else:
        row.route_map_id = None
        row.route_slot = None
        row.stop_order = None
        if not keep_room:
            row.stop_room = None
            row.marker_id = None
        result.notes.append(f"'{row.name}' has deliveries, so it was kept but is no longer on a route")
    result.retired += 1


async def apply_route_map(
    db: AsyncSession,
    robot: Robot,
    slot: int,
    end_row: Destination,
    map_payload: dict[str, Any],
    result: StopSyncResult,
) -> None:
    """Store the route's polyline and turn its checkpoints into stops. ``end_row`` is the route's own row."""
    cps = normalize_checkpoints(map_payload.get("cps"))
    path = normalize_path(map_payload.get("path"))
    now = datetime.now(timezone.utc)

    route_map = (
        await db.execute(
            select(RouteMap).where(RouteMap.robot_id == str(robot.id), RouteMap.route_slot == slot)
        )
    ).scalar_one_or_none()
    if route_map is None:
        route_map = RouteMap(robot_id=str(robot.id), route_slot=slot, name=end_row.name)
        db.add(route_map)
    route_map.name = end_row.name
    route_map.steps = int(map_payload.get("steps") or end_row.route_steps or 0)
    route_map.path_json = path
    route_map.checkpoints_json = cps
    route_map.synced_at = now
    await db.flush()
    result.route_maps += 1

    rows = list(
        (
            await db.execute(
                select(Destination).where(
                    Destination.robot_id == str(robot.id), Destination.route_slot == slot
                )
            )
        ).scalars()
    )
    others = {d.stop_room: d for d in rows if d.id != end_row.id and d.stop_room is not None}
    wanted = {c["room"] for c in cps}

    # stops that are no longer on this route (it was re-recorded)
    for room, row in list(others.items()):
        if room not in wanted:
            await _drop_or_detach(db, row, result, keep_room=True)
            del others[room]
    await db.flush()

    if not cps:                                              # a route without markers: just the route itself
        end_row.route_map_id = route_map.id
        end_row.stop_room = end_row.stop_order = end_row.marker_id = None
        return

    last, earlier = cps[-1], cps[:-1]

    # the route end takes over the name of a stop created in advance for the same room
    pre = await _unattached_stop(db, robot, last["room"])
    if pre is not None and pre.id != end_row.id:
        end_row.name = pre.name
        route_map.name = pre.name
        await _drop_or_detach(db, pre, result, keep_room=True)
    clash = others.pop(last["room"], None)                   # an old intermediate stop became the end
    if clash is not None:
        end_row.name = clash.name if clash.name != f"Room {last['room']}" else end_row.name
        await _drop_or_detach(db, clash, result, keep_room=False)
    await db.flush()

    common = dict(
        route_map_id=route_map.id,
        route_slot=slot,
        route_steps=end_row.route_steps,
        route_checkpoints=len(cps),
        route_room=last["room"],
    )
    end_row.stop_room, end_row.stop_order, end_row.marker_id = last["room"], len(cps) - 1, last["room"]
    end_row.x, end_row.y = last["x"] / CM_PER_M, last["y"] / CM_PER_M
    for key, value in common.items():
        setattr(end_row, key, value)
    result.stops += 1

    for order, cp in enumerate(earlier):
        row = others.get(cp["room"]) or await _unattached_stop(db, robot, cp["room"])
        if row is None:
            row = Destination(name=f"Room {cp['room']}", robot_id=str(robot.id), is_home=False)
            db.add(row)
            result.created += 1
        row.stop_room, row.stop_order, row.marker_id = cp["room"], order, cp["room"]
        row.x, row.y = cp["x"] / CM_PER_M, cp["y"] / CM_PER_M
        for key, value in common.items():
            setattr(row, key, value)
        result.stops += 1
    await db.flush()


# ------------------------------------------------------------------------- stops created in advance
async def used_rooms(db: AsyncSession, robot_id: str) -> set[int]:
    rows = await db.execute(
        select(Destination.stop_room, Destination.route_room).where(Destination.robot_id == robot_id)
    )
    used: set[int] = set()
    for stop_room, route_room in rows.all():
        for room in (stop_room, route_room):
            if room is not None:
                used.add(int(room))
    return used


async def create_stop(
    db: AsyncSession, robot: Robot, name: str, room: int | None = None, user_id: str | None = None
) -> Destination:
    """Plan-first: define a stop (name + marker room) before anything is recorded.

    The stop cannot be delivered to yet (no route). When a recorded route passes the same room, the
    route adopts it; print and place its markers first so the rover reads them while recording.
    """
    name = (name or "").strip()
    if not 1 <= len(name) <= 100:
        raise ValueError("name must be 1-100 characters")
    used = await used_rooms(db, str(robot.id))
    if room is None:
        free = next((n for n in range(MIN_ROOM, MAX_ROOM + 1) if n not in used), None)
        if free is None:
            raise NoFreeRoomError("all marker rooms (1-999) are in use on this robot")
        room = free
    else:
        if not MIN_ROOM <= room <= MAX_ROOM:
            raise ValueError(f"room must be {MIN_ROOM}-{MAX_ROOM}")
        if room in used:
            raise RoomInUseError(f"room {room} is already used on this robot")

    stop = Destination(name=name, robot_id=str(robot.id), stop_room=room, marker_id=room, is_home=False)
    db.add(stop)
    await db.flush()
    await log_event(
        db,
        type="destination.stop_created",
        severity=EventSeverity.INFO,
        user_id=user_id,
        robot_id=str(robot.id),
        payload={"destination_id": str(stop.id), "name": name, "room": room},
    )
    return stop


# ------------------------------------------------------------------------------------- derived info
def stop_state(dest: Destination, route_end_order: int | None) -> str | None:
    """'unrecorded' (defined, no route yet), 'route_end', 'intermediate', or None for non-stop rows."""
    if dest.stop_room is None:
        return None
    if dest.route_map_id is None or dest.route_slot is None:
        return "unrecorded"
    if dest.stop_order is not None and route_end_order is not None and dest.stop_order < route_end_order:
        return "intermediate"
    return "route_end"


async def route_end_orders(db: AsyncSession, robot_id: str | None = None) -> dict[str, int]:
    """route_map_id -> the highest stop_order on that route (the route end)."""
    query = select(Destination.route_map_id, func.max(Destination.stop_order)).where(
        Destination.route_map_id.is_not(None)
    ).group_by(Destination.route_map_id)
    if robot_id:
        query = query.where(Destination.robot_id == robot_id)
    return {str(rid): int(order) for rid, order in (await db.execute(query)).all() if order is not None}
