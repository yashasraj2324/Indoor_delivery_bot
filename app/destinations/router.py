"""
Destination Management API — Module 3.

All endpoints are ADMIN-only (Requirements 4.1–4.8).
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, is_admin_role, require_role
from app.db.models import (
    Destination,
    GroupMembership,
    GroupRobotAccess,
    MappingSession,
    Robot,
    User,
    UserRole,
    UserRobotAccess,
)
from app.db.session import get_db
from app.robot import stops as stop_logic
from app.robot.markers import aruco_png, qr_png, sheet_png
from app.destinations.service import (
    ActiveDeliveryError,
    DestinationNotFoundError,
    HomeProtectedError,
    InvalidCoordinatesError,
    MapNotFoundError,
    RobotNotFoundError,
    RouteSlotConflictError,
    create_destination,
    delete_destination,
    get_destination,
    list_destinations,
    update_destination,
)

router = APIRouter(prefix="/destinations", tags=["destinations"])

_admin = Depends(require_role(UserRole.ADMIN))


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class DestinationResponse(BaseModel):
    """Requirement 4.8 — all fields returned."""

    id: str
    name: str
    x: float
    y: float
    theta: float
    map_id: str | None = None
    robot_id: str | None = None
    route_slot: int | None = None
    route_steps: int | None = None
    route_checkpoints: int | None = None
    route_room: int | None = None
    # stops: a recorded route can pass several marker rooms, each one a destination of its route map
    route_map_id: str | None = None
    stop_room: int | None = None
    stop_order: int | None = None
    marker_id: int | None = None
    stop_state: str | None = None       # route_end | intermediate | unrecorded (None: not a stop)
    is_home: bool
    created_at: str
    updated_at: str

    model_config = {"from_attributes": True}

    @classmethod
    def from_orm(cls, obj: Destination, route_end_order: int | None = None) -> "DestinationResponse":
        return cls(
            id=str(obj.id),
            name=obj.name,
            x=obj.x,
            y=obj.y,
            theta=obj.theta,
            map_id=str(obj.map_id) if obj.map_id else None,
            robot_id=str(obj.robot_id) if obj.robot_id else None,
            route_slot=obj.route_slot,
            route_steps=obj.route_steps,
            route_checkpoints=obj.route_checkpoints,
            route_room=obj.route_room,
            route_map_id=str(obj.route_map_id) if obj.route_map_id else None,
            stop_room=obj.stop_room,
            stop_order=obj.stop_order,
            marker_id=obj.marker_id,
            stop_state=stop_logic.stop_state(obj, route_end_order),
            is_home=obj.is_home,
            created_at=obj.created_at.isoformat(),
            updated_at=obj.updated_at.isoformat(),
        )


class CreateDestinationRequest(BaseModel):
    name: str
    map_id: str | None = None
    robot_id: str | None = None
    route_slot: int | None = Field(default=None, ge=0, le=4)
    x: float = 0.0
    y: float = 0.0
    theta: float = 0.0
    is_home: bool = False


class UpdateDestinationRequest(BaseModel):
    name: str | None = None
    x: float | None = None
    y: float | None = None
    theta: float | None = None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post(
    "",
    response_model=DestinationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create(
    body: CreateDestinationRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = _admin,
) -> DestinationResponse:
    """
    Create a named destination linked to a finished map (Requirements 4.1, 4.2).
    """
    try:
        destination = await create_destination(
            db,
            name=body.name,
            map_id=body.map_id,
            robot_id=body.robot_id,
            route_slot=body.route_slot,
            x=body.x,
            y=body.y,
            theta=body.theta,
            is_home=body.is_home,
            user_id=str(current_user.id),
        )
    except MapNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "MAP_NOT_FOUND", "message": str(exc)},
        )
    except RobotNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "ROBOT_NOT_FOUND", "message": str(exc)},
        )
    except RouteSlotConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "ROUTE_SLOT_IN_USE", "message": str(exc)},
        )
    except InvalidCoordinatesError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_COORDINATES", "message": str(exc)},
        )
    return DestinationResponse.from_orm(destination)


@router.get("", response_model=list[DestinationResponse])
async def list_all(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    map_id: str | None = Query(default=None),
    robot_id: str | None = Query(default=None),
) -> list[DestinationResponse]:
    """List destinations available to this user, optionally filtered."""
    robot_ids: list[str] | None = None
    if not is_admin_role(current_user.role):
        robot_ids = []
        direct = await db.execute(
            select(UserRobotAccess.robot_id).where(
                UserRobotAccess.user_id == str(current_user.id)
            )
        )
        robot_ids.extend(str(value) for value in direct.scalars().all())
        grouped = await db.execute(
            select(GroupRobotAccess.robot_id)
            .join(GroupMembership, GroupMembership.group_id == GroupRobotAccess.group_id)
            .where(GroupMembership.user_id == str(current_user.id))
        )
        robot_ids.extend(str(value) for value in grouped.scalars().all())
        robot_ids = list(dict.fromkeys(robot_ids))

    destinations = await list_destinations(
        db, map_id=map_id, robot_id=robot_id, robot_ids=robot_ids
    )
    map_ids = {d.map_id for d in destinations if d.map_id}
    if map_ids:
        maps = (
            await db.execute(select(MappingSession).where(MappingSession.id.in_(map_ids)))
        ).scalars().all()
        robot_by_map = {str(item.id): str(item.robot_id) for item in maps}
    else:
        robot_by_map = {}

    ends = await stop_logic.route_end_orders(db)
    return [
        DestinationResponse.from_orm(destination, ends.get(str(destination.route_map_id))).model_copy(
            update={
                "robot_id": str(destination.robot_id)
                if destination.robot_id
                else robot_by_map.get(str(destination.map_id))
            }
        )
        for destination in destinations
    ]


@router.get("/{destination_id}", response_model=DestinationResponse)
async def get_one(
    destination_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = _admin,
) -> DestinationResponse:
    """Get a single destination by ID (Requirement 4.8)."""
    try:
        destination = await get_destination(db, destination_id)
    except DestinationNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "DESTINATION_NOT_FOUND"},
        )
    return DestinationResponse.from_orm(destination)


@router.patch("/{destination_id}", response_model=DestinationResponse)
async def update(
    destination_id: str,
    body: UpdateDestinationRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = _admin,
) -> DestinationResponse:
    """
    Update destination fields; re-validates coordinates if x or y change (Requirement 4.6).
    """
    try:
        destination = await update_destination(
            db,
            destination_id,
            name=body.name,
            x=body.x,
            y=body.y,
            theta=body.theta,
            user_id=str(current_user.id),
        )
    except DestinationNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "DESTINATION_NOT_FOUND"},
        )
    except MapNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "MAP_NOT_FOUND", "message": str(exc)},
        )
    except InvalidCoordinatesError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_COORDINATES", "message": str(exc)},
        )
    return DestinationResponse.from_orm(destination)


@router.delete(
    "/{destination_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete(
    destination_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = _admin,
) -> None:
    """
    Delete a destination.

    - HTTP 400 if it is the Home destination (Requirement 4.3).
    - HTTP 409 if referenced by an active delivery (Requirement 4.7).
    """
    try:
        await delete_destination(db, destination_id, user_id=str(current_user.id))
    except DestinationNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "DESTINATION_NOT_FOUND"},
        )
    except HomeProtectedError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": "HOME_PROTECTED", "message": str(exc)},
        )
    except ActiveDeliveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "ACTIVE_DELIVERY", "message": str(exc)},
        )



# ---------------------------------------------------------------------------
# Stops and their printable markers
# ---------------------------------------------------------------------------


class CreateStopRequest(BaseModel):
    robot_id: str
    name: str = Field(min_length=1, max_length=100)
    room: int | None = Field(default=None, ge=1, le=999, description="marker room; left out = the lowest free one")


@router.post("/stops", response_model=DestinationResponse, status_code=status.HTTP_201_CREATED)
async def create_stop(
    body: CreateStopRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: User = _admin,
) -> DestinationResponse:
    """Define a stop before recording: a name and a marker room. Print its markers, place them, then record.

    The stop cannot be booked yet (nothing is recorded). When a recorded route passes the same room, the
    route adopts the stop (see app/robot/stops.py).
    """
    robot = await db.get(Robot, body.robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})
    try:
        stop = await stop_logic.create_stop(db, robot, body.name, body.room, user_id=str(current_user.id))
    except stop_logic.RoomInUseError as exc:
        raise HTTPException(status_code=409, detail={"error": "ROOM_IN_USE", "message": str(exc)}) from exc
    except stop_logic.NoFreeRoomError as exc:
        raise HTTPException(status_code=409, detail={"error": "NO_FREE_ROOM", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"error": "INVALID_STOP", "message": str(exc)}) from exc
    await db.commit()                      # visible to the very next request, not after the response is sent
    return DestinationResponse.from_orm(stop, None)


@router.get("/{destination_id}/marker.png")
async def stop_marker(
    destination_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    kind: Literal["aruco", "qr", "sheet"] = Query(default="sheet", description="aruco, qr, or a printable A4 sheet with both"),
    px: int = Query(default=400, ge=60, le=2000),
    _user: User = _admin,
) -> Response:
    """The printable marker of a stop. ArUco and QR carry the same room number."""
    dest = await db.get(Destination, destination_id)
    if dest is None:
        raise HTTPException(status_code=404, detail={"error": "DESTINATION_NOT_FOUND"})
    if dest.stop_room is None:
        raise HTTPException(
            status_code=409,
            detail={"error": "NOT_A_STOP", "message": "This destination has no marker room. Create a stop for it."},
        )
    marker = dest.marker_id or dest.stop_room
    if kind == "aruco":
        body = aruco_png(marker, px)
    elif kind == "qr":
        body = qr_png(dest.stop_room, px)
    else:
        body = sheet_png(dest.name, dest.stop_room, marker)
    return Response(body, media_type="image/png", headers={"Cache-Control": "private, max-age=600"})
