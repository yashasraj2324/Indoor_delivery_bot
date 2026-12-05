"""
Delivery Router — Module 4.2 API endpoints.

REST API for managing deliveries.
Requirements: 5.1, 5.10, 5.11, 5.12

The response shape matches the Android operator app's ``Delivery`` DTO so the
app never has to guess at missing fields.
"""

from __future__ import annotations

from functools import wraps
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.auth.dependencies import get_current_user, is_admin_role, require_admin
from app.core.config import settings
from app.db.models import (
    ControlMode,
    Delivery,
    DeliveryStatus,
    Destination,
    EventSeverity,
    GroupMembership,
    GroupRobotAccess,
    MappingSession,
    MappingSessionStatus,
    Robot,
    RobotStatus,
    SafetyState,
    User,
    UserRobotAccess,
)
from app.db.session import AsyncSessionLocal, get_db
from app.delivery.state_machine import DeliveryStateMachine, InvalidTransitionError
from app.events.service import log_event
from app.robot.bridge import Esp32RouteBridge
from app.robot.delivery_state_machine import Esp32DeliveryStateMachine
from app.robot.capabilities import rover_capabilities
from app.robot.client import Esp32Client, RobotUnavailable
from app.robot.stops import route_end_orders

router = APIRouter(prefix="/deliveries", tags=["Deliveries"])
delivery_state_machine: DeliveryStateMachine | None = None

_IDEMPOTENT_PICKUP_STATES = {
    DeliveryStatus.DELIVERED,
    DeliveryStatus.RETURN_HOME,
    DeliveryStatus.HOME,
    DeliveryStatus.IDLE,
}


def _with_db(handler):
    """Use FastAPI's session in requests and a local session for direct calls."""
    @wraps(handler)
    async def wrapped(*args, **kwargs):
        db = kwargs.get("db")
        if db is not None and hasattr(db, "execute"):
            return await handler(*args, **kwargs)
        async with AsyncSessionLocal() as session:
            kwargs["db"] = session
            result = await handler(*args, **kwargs)
            await session.commit()
            return result
    return wrapped


async def _validate_destination_map(map_id: str, robot_id: str) -> None:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(MappingSession).where(
                MappingSession.id == map_id,
                MappingSession.robot_id == robot_id,
                MappingSession.status == MappingSessionStatus.FINISHED,
            )
        )
        if result.scalar_one_or_none() is None:
            raise HTTPException(status_code=409, detail={"error": "DESTINATION_MAP_NOT_READY"})


def _source_id(delivery: Delivery) -> str | None:
    source_id = delivery.source_destination_id or delivery.source_id
    return str(source_id) if source_id else None


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class CreateDeliveryRequest(BaseModel):
    destination_id: str
    robot_id: str
    source_id: str | None = None
    recipient_id: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_esp32(robot: Robot) -> bool:
    return (robot.platform or "ESP32").upper() == "ESP32"


def _bridge_for(robot: Robot) -> Esp32RouteBridge:
    if not _is_esp32(robot):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "NAVIGATION_UNAVAILABLE"},
        )
    return Esp32RouteBridge(
        client_factory=lambda: Esp32Client(
            base_url=robot.base_url or settings.ROBOT_BASE_URL,
            api_user=robot.api_user,
            api_password=robot.api_password,
        ),
        robot_id=str(robot.id),
    )


def _require_navigation() -> DeliveryStateMachine:
    if delivery_state_machine is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "NAVIGATION_UNAVAILABLE", "message": "No authorized navigation transport is configured"},
        )
    return delivery_state_machine


def _client_for(robot: Robot) -> Esp32Client:
    return Esp32Client(
        base_url=robot.base_url or settings.ROBOT_BASE_URL,
        api_user=robot.api_user,
        api_password=robot.api_password,
    )


def _validate_robot_for_dispatch(robot: Robot) -> None:
    if robot.status != RobotStatus.ONLINE:
        raise HTTPException(status_code=409, detail={"error": "ROBOT_OFFLINE"})
    if robot.safety_state != SafetyState.SAFE:
        raise HTTPException(
            status_code=409, detail={"error": "ROBOT_SAFETY_STATE_BLOCKS_DISPATCH"}
        )
    if not _is_esp32(robot) and robot.control_mode != ControlMode.AUTONOMOUS:
        raise HTTPException(status_code=409, detail={"error": "ROBOT_NOT_AUTONOMOUS"})


async def _user_can_use_robot(db: Any, user: User, robot_id: str) -> bool:
    if is_admin_role(user.role):
        return True

    direct = await db.execute(
        select(UserRobotAccess).where(
            UserRobotAccess.user_id == str(user.id),
            UserRobotAccess.robot_id == robot_id,
        )
    )
    if direct.scalar_one_or_none() is not None:
        return True

    via_group = await db.execute(
        select(GroupRobotAccess)
        .join(GroupMembership, GroupMembership.group_id == GroupRobotAccess.group_id)
        .where(
            GroupMembership.user_id == str(user.id),
            GroupRobotAccess.robot_id == robot_id,
        )
        .limit(1)
    )
    return via_group.scalar_one_or_none() is not None


def _serialize(delivery: Delivery) -> dict[str, Any]:
    destination = delivery.destination
    source = delivery.source_destination
    return {
        "id": str(delivery.id),
        "status": delivery.status.value,
        "history": delivery.state_history_json or [],
        "robot_id": str(delivery.robot_id),
        "source_id": _source_id(delivery),
        "source_name": source.name if source else None,
        "destination_id": str(delivery.destination_id),
        "destination_name": destination.name if destination else None,
        "created_at": delivery.created_at.isoformat() if delivery.created_at else None,
        "started_at": delivery.started_at.isoformat() if delivery.started_at else None,
        "completed_at": delivery.completed_at.isoformat()
        if delivery.completed_at
        else None,
        "delivered_at": delivery.delivered_at.isoformat()
        if delivery.delivered_at
        else None,
        "priority": None,
        "physical_execution_confirmed": False,
        "cancellation_requested": bool(delivery.cancellation_requested),
        "verification_method": delivery.verification_method,
        "loading_confirmed_at": delivery.loading_confirmed_at.isoformat()
        if delivery.loading_confirmed_at
        else None,
        # advisory ArUco check of the camera at arrival: VERIFIED, NOT_SEEN, SKIPPED, or null (not run yet)
        "marker_check": delivery.marker_check,
        "marker_checked_at": delivery.marker_checked_at.isoformat()
        if delivery.marker_checked_at
        else None,
    }


async def _load(db: Any, delivery_id: str) -> Delivery:
    result = await db.execute(
        select(Delivery)
        .options(
            selectinload(Delivery.destination),
            selectinload(Delivery.source_destination),
        )
        .where(Delivery.id == delivery_id)
        .execution_options(populate_existing=True)
    )
    delivery = result.scalar_one_or_none()
    if delivery is None:
        raise HTTPException(status_code=404, detail={"error": "DELIVERY_NOT_FOUND"})
    return delivery


async def _reload(db: Any, delivery_id: str) -> Delivery:
    """Re-read a delivery after another session committed a transition.

    The state machine writes in its own session. MySQL serves the request
    session from a REPEATABLE READ snapshot, so the new status is only
    visible in a fresh transaction.
    """
    await db.commit()
    return await _load(db, delivery_id)


async def _assert_visible(db: Any, user: User, delivery: Delivery) -> None:
    if is_admin_role(user.role):
        return
    if str(delivery.requester_id) == str(user.id):
        return
    if delivery.recipient_id and str(delivery.recipient_id) == str(user.id):
        return
    raise HTTPException(status_code=403, detail={"error": "FORBIDDEN"})


async def _run_dispatch(
    delivery: Delivery, robot: Robot, actor_id: str
) -> Delivery | None:
    if _is_esp32(robot):
        machine = Esp32DeliveryStateMachine(_bridge_for(robot))
        await machine.dispatch(str(delivery.id), two_phase=True)
        return None
    return await _require_navigation().dispatch(str(delivery.id), actor_id)


# ---------------------------------------------------------------------------
# Create / read
# ---------------------------------------------------------------------------


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Robot not available or busy"}},
)
@_with_db
async def create_delivery(
    request: CreateDeliveryRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Any = Depends(get_db),
) -> Any:
    """
    Book a delivery (USER or ADMIN).
    Requirement 5.1, 5.12
    """
    robot = await db.get(Robot, request.robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})

    if not await _user_can_use_robot(db, current_user, request.robot_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error": "ROBOT_ACCESS_DENIED"},
        )

    dest = await db.get(Destination, request.destination_id)
    if dest is None:
        raise HTTPException(status_code=404, detail={"error": "DESTINATION_NOT_FOUND"})
    if dest.robot_id is not None and str(dest.robot_id) != str(robot.id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "DESTINATION_NOT_ON_THIS_ROBOT"},
        )

    source = None
    if request.source_id:
        if request.source_id == request.destination_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"error": "SOURCE_EQUALS_DESTINATION"},
            )
        source = await db.get(Destination, request.source_id)
        if source is None:
            raise HTTPException(status_code=404, detail={"error": "SOURCE_NOT_FOUND"})
        if source.robot_id is not None and str(source.robot_id) != str(robot.id):
            raise HTTPException(status_code=422, detail={"error": "SOURCE_NOT_ON_THIS_ROBOT"})
        if dest.route_slot is None and source.map_id != dest.map_id:
            raise HTTPException(status_code=409, detail={"error": "LOCATIONS_DIFFERENT_MAPS"})

    if dest.stop_room is not None and dest.route_slot is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "STOP_NOT_RECORDED",
                "message": "This stop has no recorded route yet. Record a route past its marker first.",
            },
        )
    if dest.route_slot is not None:
        if not 0 <= dest.route_slot <= 4:
            raise HTTPException(status_code=422, detail={"error": "INVALID_ROUTE_SLOT"})
        if str(dest.robot_id) != str(robot.id):
            raise HTTPException(status_code=422, detail={"error": "DESTINATION_NOT_ON_THIS_ROBOT"})
    if dest.route_slot is None and dest.map_id is None:
        raise HTTPException(status_code=409, detail={"error": "DESTINATION_CONFIGURATION_INVALID"})
    if dest.route_map_id is not None and dest.stop_order is not None:
        end_order = (await route_end_orders(db, str(robot.id))).get(str(dest.route_map_id))
        if end_order is not None and dest.stop_order < end_order and not (await rover_capabilities(robot))["multi_stop"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "STOP_NEEDS_FIRMWARE",
                    "message": (
                        "This stop is in the middle of a recorded route. The rover firmware must be updated "
                        "before it can stop there. Deliveries to the route's last stop work now."
                    ),
                },
            )
    if request.recipient_id and await db.get(User, request.recipient_id) is None:
        raise HTTPException(status_code=404, detail={"error": "RECIPIENT_NOT_FOUND"})

    # Booking may be queued while the rover is offline; dispatch rechecks safety.
    if dest.map_id:
        await _validate_destination_map(str(dest.map_id), str(robot.id))

    delivery = Delivery(
        robot_id=request.robot_id,
        destination_id=request.destination_id,
        source_id=request.source_id,
        source_destination_id=request.source_id,
        requester_id=str(current_user.id),
        recipient_id=request.recipient_id,
        status=DeliveryStatus.IDLE,
        state_history_json=[],
    )
    db.add(delivery)
    await db.flush()
    await db.refresh(
        delivery, ["destination", "source_destination"]
    )
    await log_event(
        db,
        type="delivery.created",
        severity=EventSeverity.INFO,
        robot_id=str(robot.id),
        user_id=str(current_user.id),
        payload={
            "delivery_id": str(delivery.id),
            "destination_id": request.destination_id,
            "source_id": request.source_id,
        },
    )
    # get_db only commits after the response is sent, so a dispatch request sent straight away got 404.
    await db.commit()
    return _serialize(delivery)


@router.get("")
@_with_db
async def get_all_deliveries(
    current_admin: Annotated[User, Depends(require_admin())],
    db: Any = Depends(get_db),
) -> Any:
    """Get all deliveries. ADMIN only. Requirement 5.10"""
    result = await db.execute(
        select(Delivery)
        .options(
            selectinload(Delivery.destination),
            selectinload(Delivery.source_destination),
        )
        .order_by(Delivery.created_at.desc())
    )
    return [_serialize(d) for d in result.scalars().all()]


@router.get("/mine")
@_with_db
async def get_my_deliveries(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Any = Depends(get_db),
) -> Any:
    """Get my deliveries. (USER or ADMIN). Requirement 5.11"""
    result = await db.execute(
        select(Delivery)
        .options(
            selectinload(Delivery.destination),
            selectinload(Delivery.source_destination),
        )
        .where(
            (Delivery.requester_id == str(current_user.id))
            | (Delivery.recipient_id == str(current_user.id))
        )
        .order_by(Delivery.created_at.desc())
    )
    return [_serialize(d) for d in result.scalars().all()]


@router.get("/{delivery_id}")
@_with_db
async def get_delivery(
    delivery_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Any = Depends(get_db),
) -> Any:
    """Get single delivery."""
    delivery = await _load(db, delivery_id)
    await _assert_visible(db, current_user, delivery)
    return _serialize(delivery)


# ---------------------------------------------------------------------------
# Lifecycle actions
# ---------------------------------------------------------------------------


@router.post("/{delivery_id}/dispatch")
@_with_db
async def dispatch_delivery(
    delivery_id: str,
    current_admin: Annotated[User, Depends(require_admin())],
    db: Any = Depends(get_db),
) -> Any:
    """
    Dispatch delivery to the robot (ADMIN only).

    ESP32: IDLE -> GO_TO_SOURCE. The operator confirms loading, then the rover
    drives its saved route slot. The rover keeps its own OTP verification.
    """
    delivery = await _load(db, delivery_id)
    robot = await db.get(Robot, delivery.robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})
    destination = await db.get(Destination, delivery.destination_id)
    if destination is None:
        raise HTTPException(status_code=409, detail={"error": "DELIVERY_CONFIGURATION_INVALID"})

    _validate_robot_for_dispatch(robot)
    if not _is_esp32(robot) and destination.map_id:
        await _validate_destination_map(str(destination.map_id), str(robot.id))

    try:
        await _run_dispatch(delivery, robot, str(current_admin.id))
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    except InvalidTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_TRANSITION", "message": str(exc)},
        ) from exc

    await log_event(
        db,
        type="delivery.dispatched",
        severity=EventSeverity.INFO,
        robot_id=str(robot.id),
        user_id=str(current_admin.id),
        payload={"delivery_id": delivery_id},
    )
    updated = await _reload(db, delivery_id)
    return {
        "id": str(updated.id),
        "status": updated.status.value,
        "physical_execution_confirmed": False,
    }


@router.post("/{delivery_id}/confirm-loading")
@_with_db
async def confirm_loading(
    delivery_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Any = Depends(get_db),
) -> Any:
    """
    Package loaded: start the saved route (ESP32) or the Nav2 goal.

    This is the app-side confirmation required by the Android client. The
    rover's OTP/QR step still decides when the parcel is actually released.
    """
    delivery = await _load(db, delivery_id)
    await _assert_visible(db, current_user, delivery)
    robot = await db.get(Robot, delivery.robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})
    _validate_robot_for_dispatch(robot)

    try:
        if _is_esp32(robot):
            machine = Esp32DeliveryStateMachine(_bridge_for(robot))
            await machine.start_transit(delivery_id, actor_id=str(current_user.id))
        else:
            await _require_navigation().dispatch(
                delivery_id, str(current_user.id), loading_confirmed=True
            )
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    except InvalidTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_TRANSITION", "message": str(exc)},
        ) from exc

    await log_event(
        db,
        type="delivery.loading_confirmed",
        severity=EventSeverity.INFO,
        robot_id=str(robot.id),
        user_id=str(current_user.id),
        payload={"delivery_id": delivery_id},
    )
    return _serialize(await _reload(db, delivery_id))


@router.post("/{delivery_id}/confirm-pickup")
@_with_db
async def confirm_pickup(
    delivery_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Any = Depends(get_db),
) -> Any:
    """
    Confirm package pickup at destination. Requirement 5.4

    On the ESP32 the rover verifies the recipient's OTP/QR itself and then
    returns home. This endpoint records the hand-over the operator saw; it
    does not pretend the backend saw a QR code.
    """
    delivery = await _load(db, delivery_id)
    await _assert_visible(db, current_user, delivery)

    # Map-based deliveries are confirmed by the named recipient/operator and
    # never require a navigation transport just to record receipt.
    if _source_id(delivery):
        if delivery.status in _IDEMPOTENT_PICKUP_STATES:
            raise HTTPException(status_code=409, detail={"error": "INVALID_TRANSITION"})
        try:
            await DeliveryStateMachine.record_source_receipt(
                db, delivery, str(current_user.id)
            )
            await db.commit()
        except InvalidTransitionError as exc:
            raise HTTPException(
                status_code=409, detail={"error": "INVALID_TRANSITION", "message": str(exc)}
            ) from exc
        return _serialize(await _reload(db, delivery_id))

    if delivery.status in _IDEMPOTENT_PICKUP_STATES:
        return _serialize(delivery)
    if delivery.status == DeliveryStatus.EMERGENCY_STOP:
        raise HTTPException(status_code=409, detail={"error": "DELIVERY_ESTOPPED"})

    robot = await db.get(Robot, delivery.robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})

    try:
        if _is_esp32(robot):
            machine = Esp32DeliveryStateMachine(_bridge_for(robot))
            await machine.on_pickup_confirmed(
                delivery_id,
                str(current_user.id),
                send_return_goal=False,
                verification_method="app_confirmation",
            )
        else:
            await _require_navigation().on_pickup_confirmed(
                delivery_id, str(current_user.id)
            )
    except RobotUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "ROBOT_UNREACHABLE", "message": str(exc)},
        ) from exc
    except InvalidTransitionError as exc:
        refreshed = await _reload(db, delivery_id)
        if refreshed.status in _IDEMPOTENT_PICKUP_STATES:
            return _serialize(refreshed)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_TRANSITION", "message": str(exc)},
        ) from exc

    return _serialize(await _reload(db, delivery_id))


@router.post("/{delivery_id}/cancel")
@_with_db
async def cancel_delivery(
    delivery_id: str,
    current_admin: Annotated[User, Depends(require_admin())],
    db: Any = Depends(get_db),
) -> Any:
    """Cancel delivery (ADMIN only). Also asks the rover to stop its route."""
    delivery = await _load(db, delivery_id)
    robot = await db.get(Robot, delivery.robot_id)
    if robot is None:
        raise HTTPException(status_code=404, detail={"error": "ROBOT_NOT_FOUND"})

    try:
        if _is_esp32(robot):
            machine = Esp32DeliveryStateMachine(_bridge_for(robot))
            await machine.cancel(
                delivery_id,
                actor_id=str(current_admin.id),
                reason="operator cancelled",
            )
            try:
                await _client_for(robot).cancel()
            except RobotUnavailable:
                # The database records the request; physical stopping remains unconfirmed.
                pass
        else:
            await _require_navigation().cancel(delivery_id, str(current_admin.id))
    except InvalidTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "INVALID_TRANSITION", "message": str(exc)},
        ) from exc

    return _serialize(await _reload(db, delivery_id))
