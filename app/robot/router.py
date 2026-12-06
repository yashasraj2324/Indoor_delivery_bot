"""Rover console API — the endpoints the 3D operator console needs.

The console is the dashboard that the ESP32 serves on its own hotspot,
rewired to talk to this backend instead of the ESP32.  The backend is the only
component that speaks the firmware API, so the console never talks to the
rover directly.

Everything here fails soft: a rover that is switched off produces a clean
503, never a crashed request.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_admin
from app.core.config import settings
from app.db.models import EventSeverity, Robot, User
from app.db.session import get_db
from app.events.service import log_event
from app.robot.aruco import detect_ids
from app.robot.capabilities import rover_capabilities
from app.robot.client import Esp32Client, RobotCommandError, RobotUnavailable
from app.robot.routes import build_route_payload

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/robot", tags=["Rover Console"])

_require_admin = Depends(require_admin())


class DriveRequest(BaseModel):
    direction: str = Field(
        ...,
        description="F forward, B backward, L left, R right, S stop",
        pattern="^[FBLRS]$",
    )


class SpeedRequest(BaseModel):
    value: int = Field(..., ge=100, le=255)


# The route controls of the rover console. Deliberately NOT here: estop / reset (they have their own
# safety endpoints), delivery (the delivery lifecycle owns it) and confirm (it completes a delivery and
# may only follow the recipient's verification).
ROUTE_ACTIONS = frozenset(
    {"record", "save", "replay", "pause", "resume", "cancel", "return", "select", "delete"}
)
_NEEDS_SLOT = frozenset({"select", "delete"})


class RouteActionRequest(BaseModel):
    i: int | None = Field(default=None, ge=0, le=4, description="route slot 0-4 (select, delete)")
    dest: str | None = Field(
        default=None,
        max_length=14,
        pattern=r"^[A-Za-z0-9 _-]*$",       # the firmware's own cleanName() rule
        description="name for save",
    )


def _client_for(robot: Robot) -> Esp32Client:
    return Esp32Client(
        base_url=robot.base_url or settings.ROBOT_BASE_URL,
        api_user=robot.api_user,
        api_password=robot.api_password,
    )


async def _first_robot(db: AsyncSession) -> Robot | None:
    result = await db.execute(
        select(Robot).order_by(Robot.created_at.asc()).limit(1)
    )
    return result.scalars().first()


@router.get("/telemetry")
async def get_rover_telemetry(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, Any]:
    """The raw report the rover sent last, exactly as the firmware sent it.

    The console draws its 3D scene from this payload, so it must stay the
    firmware's own JSON and not a re-interpretation of it.
    """
    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "ROBOT_NOT_FOUND"},
        )

    payload = robot.telemetry_json if isinstance(robot.telemetry_json, dict) else {}
    client = _client_for(robot)
    try:
        live = await client.status()
        payload = live or payload
    except RobotUnavailable as exc:
        # The stored report is still useful; the console marks it as stale.
        logger.info("Rover unreachable for the console: %s", exc)

    return {
        "robot_id": str(robot.id),
        "name": robot.name,
        "connection_state": "ONLINE" if payload else "UNKNOWN",
        "reported_at": robot.last_seen.isoformat() if robot.last_seen else None,
        "status": payload,
    }


@router.get("/routes")
async def get_rover_routes(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, Any]:
    """Saved routes with their polylines, used to draw the floor plan."""
    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "ROBOT_NOT_FOUND"},
        )
    client = _client_for(robot)
    try:
        return await build_route_payload(robot, client)
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc


@router.post("/drive")
async def drive_rover(
    body: DriveRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, Any]:
    """Manual drive, the same command the rover's own dashboard sends."""
    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "ROBOT_NOT_FOUND"},
        )
    client = _client_for(robot)
    try:
        result = await client.drive(body.direction)
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    return {"ok": True, "direction": body.direction, "result": result}


@router.post("/speed")
async def set_rover_speed(
    body: SpeedRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, Any]:
    """Set the rover's motor speed (100-255)."""
    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "ROBOT_NOT_FOUND"},
        )
    client = _client_for(robot)
    try:
        result = await client.speed(body.value)
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    return {"ok": True, "speed": body.value, "result": result}


@router.post("/actions/{name}")
async def route_action(
    name: str,
    body: RouteActionRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    admin: User = _require_admin,
) -> dict[str, Any]:
    """Record, save, replay, pause, resume, stop, return home, select or delete a route.

    The same commands the rover's own dashboard sends, but through the backend so each one is
    audited. A refusal from the rover (for example "Stop current operation first") comes back as
    409 with the rover's own message.
    """
    if name not in ROUTE_ACTIONS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error": "UNKNOWN_ACTION"})
    params: dict[str, Any] = {}
    if name in _NEEDS_SLOT:
        if body.i is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail={"error": "SLOT_REQUIRED"}
            )
        params["i"] = body.i
    if name == "save" and body.dest:
        params["dest"] = body.dest.strip()

    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error": "ROBOT_NOT_FOUND"})
    client = _client_for(robot)
    try:
        result = await client.action(name, **params)
    except RobotCommandError as exc:
        await _audit_action(db, robot, admin, name, params, ok=False, note=str(exc))
        # The rover's own status code is kept where it means something: 423 is
        # "locked by the emergency stop", 409 is "the rover refused".
        raise HTTPException(
            status_code=exc.status_code if exc.status_code == 423 else status.HTTP_409_CONFLICT,
            detail={"error": "ROVER_REFUSED", "message": str(exc)},
        ) from exc
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    await _audit_action(db, robot, admin, name, params, ok=True)
    return {"ok": True, "action": name, "result": result}


async def _audit_action(
    db: AsyncSession, robot: Robot, admin: User, name: str, params: dict[str, Any], *, ok: bool, note: str | None = None
) -> None:
    payload: dict[str, Any] = {"params": params, "ok": ok}
    if note:
        payload["note"] = note
    await log_event(
        db,
        type=f"robot.{name}",
        severity=EventSeverity.INFO if ok else EventSeverity.WARN,
        robot_id=str(robot.id),
        user_id=str(admin.id),
        payload=payload,
    )
    # A refusal raises an HTTP error right after this, and get_db rolls back when a request errors,
    # so commit now or the audit row for the refused command would be lost.
    await db.commit()


@router.get("/camera/frame.jpg")
async def camera_frame(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> Response:
    """The newest JPEG from the phone mounted on the rover (about 3 frames a second at best)."""
    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error": "ROBOT_NOT_FOUND"})
    try:
        frame = await _client_for(robot).phone_frame()
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    if frame is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error": "NO_CAMERA_FRAME"})
    return Response(frame, media_type="image/jpeg", headers={"Cache-Control": "no-store"})



@router.get("/capabilities")
async def capabilities(
    db: Annotated[AsyncSession, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    """What the rover's firmware supports. `multi_stop` is false for firmware 2.1: a recorded route can only
    be delivered to its end. Any signed-in user may read this (the app needs it to grey out stops)."""
    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error": "ROBOT_NOT_FOUND"})
    return await rover_capabilities(robot, _client_for(robot))


@router.get("/camera/markers")
async def camera_markers(
    db: Annotated[AsyncSession, Depends(get_db)],
    _admin: User = _require_admin,
) -> dict[str, Any]:
    """ArUco marker ids in the newest camera frame: a quick way to check a marker is placed where the camera sees it."""
    robot = await _first_robot(db)
    if robot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error": "ROBOT_NOT_FOUND"})
    try:
        frame = await _client_for(robot).phone_frame()
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    if frame is None:
        return {"frame": False, "ids": []}
    return {"frame": True, "ids": detect_ids(frame)}
