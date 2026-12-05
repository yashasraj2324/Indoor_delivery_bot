"""Admin robot provisioning, connection settings, route sync and groups.

The Android operator app treats the backend as the source of truth for the
rover fleet: it creates robots here, stores the gateway address here, and
reads live routes from here.  Every handler fails soft so a rover that is
powered off never breaks the API.

Endpoints
---------
POST   /admin/robots                        create a robot (key returned once)
GET    /admin/robots                        list robots
PATCH  /admin/robots/{robot_id}             rename / retarget
DELETE /admin/robots/{robot_id}             remove a robot
POST   /admin/robots/{robot_id}/rotate-key  issue a new gateway key
POST   /admin/robots/{robot_id}/sync-routes pull saved routes into destinations
GET    /admin/robots/{robot_id}/routes      live route list straight from rover
GET    /admin/robot-connection              legacy single-robot connection view
POST   /admin/robot-connection              legacy single-robot connection set

Groups let an administrator grant one robot to many users at once.
"""

from __future__ import annotations

import ipaddress
import secrets
from datetime import datetime, timezone
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import require_role
from app.auth.service import hash_password
from app.core.config import settings
from app.db.models import (
    Destination,
    EventSeverity,
    Group,
    GroupMembership,
    GroupRobotAccess,
    Robot,
    RobotStatus,
    User,
    UserRole,
)
from app.db.session import get_db
from app.events.service import log_event
from app.robot.client import Esp32Client, RobotUnavailable
from app.robot.mapping import route_list
from app.robot.routes import build_route_payload, fetch_route_maps, sync_routes_with_stops

router = APIRouter(prefix="/admin", tags=["admin"])

_require_admin = Depends(require_role(UserRole.ADMIN))


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class CreateRobotRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str | None = None
    platform: str = settings.DEFAULT_ROBOT_PLATFORM
    api_user: str | None = None
    api_password: str | None = None


class UpdateRobotRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    base_url: str | None = None
    platform: str | None = None
    api_user: str | None = None
    api_password: str | None = None


class ProvisionedRobot(BaseModel):
    id: str
    name: str
    status: str
    created_at: str
    # Extra fields are ignored by the current Android DTO but make the
    # provisioning response usable from curl / the docs.
    platform: str = "ESP32"
    base_url: str | None = None
    api_key: str | None = None
    connection_state: str = "UNKNOWN"


class RobotConnectionRequest(BaseModel):
    robot_ip: str
    port: int = Field(default=80, ge=1, le=65535)


class RobotConnectionResponse(BaseModel):
    enabled: bool
    state: str
    robot_ip: str | None = None
    port: int | None = None


class GroupCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = None


class GroupResponse(BaseModel):
    id: str
    name: str
    description: str | None = None
    member_count: int = 0
    robot_count: int = 0
    created_at: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _connection_state(robot: Robot) -> str:
    if robot.last_seen is None:
        return "UNKNOWN"
    seen = robot.last_seen
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - seen).total_seconds()
    if age <= settings.HEARTBEAT_TIMEOUT_S:
        return "CONNECTED"
    return "DISCONNECTED"


def _split_base_url(base_url: str | None) -> tuple[str | None, int | None]:
    if not base_url:
        return None, None
    parsed = urlparse(base_url if "://" in base_url else f"http://{base_url}")
    return parsed.hostname, parsed.port or 80


def _validate_base_url(raw: str) -> str:
    candidate = raw.strip()
    if not candidate:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_ROBOT_URL"},
        )
    parsed = urlparse(candidate if "://" in candidate else f"http://{candidate}")
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_ROBOT_URL", "message": "scheme must be http or https"},
        )
    if not parsed.hostname:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_ROBOT_URL", "message": "missing host"},
        )
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme}://{parsed.hostname}:{port}"


def _provisioned(robot: Robot, api_key: str | None = None) -> ProvisionedRobot:
    return ProvisionedRobot(
        id=str(robot.id),
        name=robot.name,
        status=robot.status.value,
        created_at=robot.created_at.isoformat() if robot.created_at else "",
        platform=robot.platform or "ESP32",
        base_url=robot.base_url,
        api_key=api_key,
        connection_state=_connection_state(robot),
    )


async def _first_robot(db: AsyncSession) -> Robot | None:
    result = await db.execute(select(Robot).order_by(Robot.created_at).limit(1))
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# Robot provisioning
# ---------------------------------------------------------------------------


@router.post(
    "/robots",
    response_model=ProvisionedRobot,
    status_code=status.HTTP_201_CREATED,
)
async def create_robot(
    body: CreateRobotRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    admin: User = _require_admin,
) -> ProvisionedRobot:
    """Register a rover and return its gateway key exactly once."""
    api_key = secrets.token_urlsafe(24)
    base_url = _validate_base_url(body.base_url) if body.base_url else settings.ROBOT_BASE_URL
    robot = Robot(
        name=body.name.strip(),
        api_key_hash=hash_password(api_key),
        platform=(body.platform or settings.DEFAULT_ROBOT_PLATFORM).upper(),
        base_url=base_url,
        api_user=body.api_user,
        api_password=body.api_password,
        status=RobotStatus.OFFLINE,
    )
    db.add(robot)
    await db.flush()

    await log_event(
        db,
        type="admin.robot_created",
        severity=EventSeverity.INFO,
        robot_id=str(robot.id),
        user_id=str(admin.id),
        payload={"name": robot.name, "base_url": robot.base_url},
    )

    return _provisioned(robot, api_key=api_key)


@router.get("/robots", response_model=list[ProvisionedRobot])
async def list_robots(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> list[ProvisionedRobot]:
    result = await db.execute(select(Robot).order_by(Robot.created_at))
    return [_provisioned(r) for r in result.scalars().all()]


@router.patch("/robots/{robot_id}", response_model=ProvisionedRobot)
async def update_robot(
    robot_id: str,
    body: UpdateRobotRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    admin: User = _require_admin,
) -> ProvisionedRobot:
    robot = await db.get(Robot, robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})

    if body.name is not None:
        robot.name = body.name.strip()
    if body.base_url is not None:
        robot.base_url = _validate_base_url(body.base_url)
    if body.platform is not None:
        robot.platform = body.platform.upper()
    if body.api_user is not None:
        robot.api_user = body.api_user
    if body.api_password is not None:
        robot.api_password = body.api_password

    await db.flush()
    await log_event(
        db,
        type="admin.robot_updated",
        severity=EventSeverity.INFO,
        robot_id=str(robot.id),
        user_id=str(admin.id),
        payload={"name": robot.name, "base_url": robot.base_url},
    )
    return _provisioned(robot)


@router.delete(
    "/robots/{robot_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_robot(
    robot_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> None:
    robot = await db.get(Robot, robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})
    await db.delete(robot)
    await db.flush()


@router.post("/robots/{robot_id}/rotate-key", response_model=ProvisionedRobot)
async def rotate_robot_key(
    robot_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> ProvisionedRobot:
    robot = await db.get(Robot, robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})
    api_key = secrets.token_urlsafe(24)
    robot.api_key_hash = hash_password(api_key)
    await db.flush()
    return _provisioned(robot, api_key=api_key)


# ---------------------------------------------------------------------------
# Route sync
# ---------------------------------------------------------------------------


@router.post("/robots/{robot_id}/sync-routes")
async def sync_robot_routes(
    robot_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, Any]:
    """Read the saved route slots from the rover and upsert destinations."""
    robot = await db.get(Robot, robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})

    client = Esp32Client(
        base_url=robot.base_url or settings.ROBOT_BASE_URL,
        api_user=robot.api_user,
        api_password=robot.api_password,
    )
    try:
        info = await client.info()
        status_payload = await client.status()
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc

    routes = route_list(info) or route_list(status_payload)
    maps = await fetch_route_maps(client, routes)
    destinations, stop_result = await sync_routes_with_stops(
        db, robot, info=info, status=status_payload, maps=maps
    )
    return {
        "robot_id": str(robot.id),
        "routes": len(destinations),
        "destinations": [
            {"id": str(d.id), "name": d.name, "route_slot": d.route_slot}
            for d in destinations
        ],
        "route_maps": stop_result.route_maps,
        "stops": stop_result.stops,
        "created_stops": stop_result.created,
        "retired_stops": stop_result.retired,
        "notes": stop_result.notes,
    }


@router.get("/robots/{robot_id}/routes")
async def get_robot_routes(
    robot_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, Any]:
    robot = await db.get(Robot, robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})

    client = Esp32Client(
        base_url=robot.base_url or settings.ROBOT_BASE_URL,
        api_user=robot.api_user,
        api_password=robot.api_password,
    )
    try:
        payload = await build_route_payload(robot, client)
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    return payload


# ---------------------------------------------------------------------------
# Legacy robot-connection contract (Android settings screen)
# ---------------------------------------------------------------------------


@router.get("/robot-connection", response_model=RobotConnectionResponse)
async def get_robot_connection(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> RobotConnectionResponse:
    robot = await _first_robot(db)
    if robot is None:
        return RobotConnectionResponse(enabled=False, state="DISCONNECTED")
    ip, port = _split_base_url(robot.base_url)
    return RobotConnectionResponse(
        enabled=True,
        state=_connection_state(robot),
        robot_ip=ip,
        port=port,
    )


@router.post("/robot-connection", response_model=RobotConnectionResponse)
async def set_robot_connection(
    body: RobotConnectionRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    admin: User = _require_admin,
) -> RobotConnectionResponse:
    # The rover is always on a private LAN. Reject public targets so the
    # backend can never be pointed at an arbitrary internet host.
    try:
        address = ipaddress.ip_address(body.robot_ip)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_IP"},
        ) from exc
    if not address.is_private and not address.is_loopback:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "PRIVATE_IP_REQUIRED"},
        )

    robot = await _first_robot(db)
    if robot is None:
        if not settings.AUTO_PROVISION_ROBOT:
            raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})
        robot = Robot(
            name=settings.AUTO_ROBOT_NAME,
            api_key_hash=hash_password(settings.ROBOT_API_KEY),
            platform=settings.DEFAULT_ROBOT_PLATFORM,
            base_url=f"http://{address}:{body.port}",
            status=RobotStatus.OFFLINE,
        )
        db.add(robot)
        await db.flush()

    robot.base_url = f"http://{address}:{body.port}"
    await db.flush()

    await log_event(
        db,
        type="admin.robot_connection_updated",
        severity=EventSeverity.INFO,
        robot_id=str(robot.id),
        user_id=str(admin.id),
        payload={"base_url": robot.base_url},
    )

    # Best-effort probe: a powered-off rover is not an error.
    client = Esp32Client(base_url=robot.base_url, timeout=1.5)
    try:
        payload = await client.status()
        state = "CONNECTED" if payload else "DISCONNECTED"
    except Exception:
        state = "DISCONNECTED"

    return RobotConnectionResponse(
        enabled=True,
        state=state,
        robot_ip=str(address),
        port=body.port,
    )


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------


async def _group_response(db: AsyncSession, group: Group) -> GroupResponse:
    members = await db.execute(
        select(GroupMembership).where(GroupMembership.group_id == str(group.id))
    )
    robots = await db.execute(
        select(GroupRobotAccess).where(GroupRobotAccess.group_id == str(group.id))
    )
    return GroupResponse(
        id=str(group.id),
        name=group.name,
        description=group.description,
        member_count=len(members.scalars().all()),
        robot_count=len(robots.scalars().all()),
        created_at=group.created_at.isoformat() if group.created_at else None,
    )


@router.post(
    "/groups",
    response_model=GroupResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_group(
    body: GroupCreateRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    admin: User = _require_admin,
) -> GroupResponse:
    existing = await db.execute(select(Group).where(Group.name == body.name.strip()))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail={"error": "GROUP_EXISTS"})
    group = Group(
        name=body.name.strip(),
        description=body.description,
        created_by=str(admin.id),
    )
    db.add(group)
    await db.flush()
    return await _group_response(db, group)


@router.get("/groups", response_model=list[GroupResponse])
async def list_groups(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> list[GroupResponse]:
    result = await db.execute(select(Group).order_by(Group.created_at))
    return [await _group_response(db, g) for g in result.scalars().all()]


@router.delete(
    "/groups/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_group(
    group_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> None:
    group = await db.get(Group, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail={"error": "GROUP_NOT_FOUND"})
    await db.delete(group)
    await db.flush()


@router.post(
    "/groups/{group_id}/members/{user_id}",
    status_code=status.HTTP_201_CREATED,
)
async def add_group_member(
    group_id: str,
    user_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, str]:
    if await db.get(Group, group_id) is None:
        raise HTTPException(status_code=404, detail={"error": "GROUP_NOT_FOUND"})
    if await db.get(User, user_id) is None:
        raise HTTPException(status_code=404, detail={"error": "USER_NOT_FOUND"})

    existing = await db.get(GroupMembership, (group_id, user_id))
    if existing is None:
        db.add(GroupMembership(group_id=group_id, user_id=user_id))
        await db.flush()
    return {"group_id": group_id, "user_id": user_id}


@router.delete(
    "/groups/{group_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def remove_group_member(
    group_id: str,
    user_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> None:
    membership = await db.get(GroupMembership, (group_id, user_id))
    if membership is None:
        raise HTTPException(status_code=404, detail={"error": "MEMBERSHIP_NOT_FOUND"})
    await db.delete(membership)
    await db.flush()


@router.post(
    "/groups/{group_id}/robots/{robot_id}",
    status_code=status.HTTP_201_CREATED,
)
async def add_group_robot(
    group_id: str,
    robot_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    admin: User = _require_admin,
) -> dict[str, str]:
    if await db.get(Group, group_id) is None:
        raise HTTPException(status_code=404, detail={"error": "GROUP_NOT_FOUND"})
    if await db.get(Robot, robot_id) is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})

    existing = await db.get(GroupRobotAccess, (group_id, robot_id))
    if existing is None:
        db.add(
            GroupRobotAccess(
                group_id=group_id,
                robot_id=robot_id,
                granted_by=str(admin.id),
            )
        )
        await db.flush()
    return {"group_id": group_id, "robot_id": robot_id}


@router.delete(
    "/groups/{group_id}/robots/{robot_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def remove_group_robot(
    group_id: str,
    robot_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> None:
    access = await db.get(GroupRobotAccess, (group_id, robot_id))
    if access is None:
        raise HTTPException(status_code=404, detail={"error": "GROUP_ACCESS_NOT_FOUND"})
    await db.delete(access)
    await db.flush()
