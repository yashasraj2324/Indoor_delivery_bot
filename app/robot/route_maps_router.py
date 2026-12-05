"""Route maps: every recorded route with its polyline and its stops, for the app's floor plan."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, is_admin_role
from app.db.models import Destination, RouteMap, User
from app.db.session import get_db
from app.robot.stops import stop_state

router = APIRouter(prefix="/route-maps", tags=["Route maps"])


class StopOut(BaseModel):
    destination_id: str
    name: str
    room: int
    order: int | None
    marker_id: int | None
    x: float                       # metres from the route's start, dead reckoned (not a map-frame position)
    y: float
    state: str | None              # route_end | intermediate | unrecorded
    is_route_end: bool


class RouteMapOut(BaseModel):
    id: str
    robot_id: str
    route_slot: int
    name: str
    steps: int
    path: list[list[float]]        # centimetres from the route's start
    stops: list[StopOut]
    synced_at: str


@router.get("", response_model=list[RouteMapOut])
async def list_route_maps(
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    robot_id: str | None = Query(default=None),
) -> list[RouteMapOut]:
    """Route maps of the robots this user may use (all robots for an administrator)."""
    from app.delivery.router import _user_can_use_robot

    query = select(RouteMap).order_by(RouteMap.robot_id, RouteMap.route_slot)
    if robot_id:
        query = query.where(RouteMap.robot_id == robot_id)
    maps = list((await db.execute(query)).scalars().all())
    if not is_admin_role(user.role):
        allowed: dict[str, bool] = {}
        visible = []
        for item in maps:
            rid = str(item.robot_id)
            if rid not in allowed:
                allowed[rid] = await _user_can_use_robot(db, user, rid)
            if allowed[rid]:
                visible.append(item)
        maps = visible
    if not maps:
        return []

    destinations = (
        await db.execute(
            select(Destination)
            .where(Destination.route_map_id.in_([str(item.id) for item in maps]))
            .order_by(Destination.stop_order)
        )
    ).scalars().all()
    by_map: dict[str, list[Destination]] = {}
    for dest in destinations:
        by_map.setdefault(str(dest.route_map_id), []).append(dest)

    out: list[RouteMapOut] = []
    for item in maps:
        rows = by_map.get(str(item.id), [])
        end_order = max((d.stop_order for d in rows if d.stop_order is not None), default=None)
        out.append(
            RouteMapOut(
                id=str(item.id),
                robot_id=str(item.robot_id),
                route_slot=item.route_slot,
                name=item.name,
                steps=item.steps,
                path=item.path_json or [],
                stops=[
                    StopOut(
                        destination_id=str(d.id),
                        name=d.name,
                        room=d.stop_room,
                        order=d.stop_order,
                        marker_id=d.marker_id,
                        x=d.x,
                        y=d.y,
                        state=stop_state(d, end_order),
                        is_route_end=d.stop_order is not None and d.stop_order == end_order,
                    )
                    for d in rows
                    if d.stop_room is not None
                ],
                synced_at=item.synced_at.isoformat(),
            )
        )
    return out
