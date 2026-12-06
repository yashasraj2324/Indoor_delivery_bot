"""Background telemetry poller for the ESP32 rover.

The firmware has no push channel.  This poller reads ``/api/status`` every
``TELEMETRY_POLL_MS`` and writes the result into the existing dashboard tables,
then advances the delivery state machine when the rover reaches a new stage.

It deliberately does **not** require Redis: the demo laptop may not have a
Redis server, and a missing cache must never stop the backend from running.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from app.core.config import settings
from app.db.models import (
    ControlMode,
    Delivery,
    DeliveryStatus,
    Destination,
    EventSeverity,
    Robot,
    RobotStatus,
    SafetyState,
)
from app.db.session import AsyncSessionLocal
from app.dashboard.ws_hub import hub
from app.events.service import log_event
from app.robot.arrival_check import schedule_marker_check
from app.robot.client import Esp32Client, RobotUnavailable
from app.robot.mapping import (
    control_mode_from_status,
    delivery_block,
    pose_from_status,
    safety_state_from_status,
    slam_state_from_status,
)
from app.robot.routes import sync_routes

logger = logging.getLogger(__name__)

_TERMINAL_DELIVERY_STATES = {
    DeliveryStatus.IDLE,
    DeliveryStatus.CANCELLED,
    DeliveryStatus.EMERGENCY_STOP,
}
_ACTIVE_DELIVERY_STATES = {
    DeliveryStatus.GO_TO_SOURCE,
    DeliveryStatus.AT_SOURCE,
    DeliveryStatus.GO_TO_DESTINATION,
    DeliveryStatus.ARRIVED,
    DeliveryStatus.DELIVERED,
    DeliveryStatus.RETURN_HOME,
}


def redact_receiver_code(payload: dict) -> dict:
    """A copy of the rover's report without the receiver's one-time code and token.

    The rover shows that code to the person receiving the parcel. The backend only needs the
    `verified` flag, so the code is not stored in `robots.telemetry_json` and not broadcast to
    dashboards. The input is left untouched (the delivery sync still reads the original).
    """
    block = payload.get("d")
    if not isinstance(block, dict):
        return payload
    clean = dict(payload)
    clean["d"] = {k: v for k, v in block.items() if k not in ("otp", "token")}
    return clean


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _state(payload: dict[str, Any]) -> str:
    return str(payload.get("state") or payload.get("raw") or "").upper()


def _record(delivery: Delivery, to_state: DeliveryStatus, reason: str | None = None) -> None:
    history = list(delivery.state_history_json or [])
    history.append(
        {
            "from": delivery.status.value,
            "to": to_state.value,
            "timestamp": _utcnow().isoformat(),
            "reason": reason,
        }
    )
    delivery.state_history_json = history
    delivery.status = to_state


async def _broadcast_delivery(delivery: Delivery) -> None:
    await hub.broadcast(
        "delivery.status",
        {
            "id": str(delivery.id),
            "status": delivery.status.value,
            "robot_id": str(delivery.robot_id),
        },
    )


async def _sync_delivery(
    db: Any,
    robot: Robot,
    payload: dict[str, Any],
) -> None:
    result = await db.execute(
        select(Delivery)
        .where(
            Delivery.robot_id == str(robot.id),
            Delivery.status.in_(_ACTIVE_DELIVERY_STATES),
        )
        .order_by(Delivery.created_at.desc())
        .limit(1)
    )
    delivery = result.scalar_one_or_none()
    if delivery is None:
        return

    state = _state(payload)
    block = delivery_block(payload)
    verified = bool(block.get("verified"))

    if state in {"E-STOP", "ESTOP", "ST_ESTOP"}:
        if delivery.status != DeliveryStatus.EMERGENCY_STOP:
            _record(delivery, DeliveryStatus.EMERGENCY_STOP, "rovers reported E-STOP")
            await log_event(
                db,
                type="delivery.emergency_stop",
                severity=EventSeverity.CRITICAL,
                robot_id=str(robot.id),
                payload={"delivery_id": str(delivery.id), "source": "rover_status"},
            )
            # The session is closed right after this function returns, so the
            # transition has to be committed here.
            await db.commit()
            await _broadcast_delivery(delivery)
        return

    changed = False
    arrived_now = False

    if delivery.status == DeliveryStatus.GO_TO_SOURCE:
        # The rover waits at home; the package is loaded there. Once the
        # rover is idle the operator can confirm loading.
        if state in {"IDLE", "MANUAL", "HOME"} or not block.get("active"):
            _record(delivery, DeliveryStatus.AT_SOURCE, "rover at pickup")
            changed = True

    if delivery.status == DeliveryStatus.GO_TO_DESTINATION:
        if verified:
            _record(delivery, DeliveryStatus.DELIVERED, "code verified on rover")
            delivery.delivered_at = _utcnow()
            delivery.verification_method = "rover_otp"
            changed = True
        elif state in {"WAITING"} or block.get("left") == 0:
            _record(delivery, DeliveryStatus.ARRIVED, "rover waiting for recipient")
            changed = True
            arrived_now = True
        elif state in {"IDLE", "HOME"} and not block.get("active") and not block.get("verified"):
            # The rover finished or was powered off mid-route. Do not claim
            # arrival; surface an operator-visible warning instead.
            await log_event(
                db,
                type="delivery.rover_idle",
                severity=EventSeverity.WARN,
                robot_id=str(robot.id),
                payload={"delivery_id": str(delivery.id), "state": state},
            )
            await db.commit()

    if delivery.status == DeliveryStatus.ARRIVED and verified:
        _record(delivery, DeliveryStatus.DELIVERED, "recipient verified on rover")
        delivery.delivered_at = _utcnow()
        delivery.verification_method = "rover_otp"
        changed = True

    if delivery.status == DeliveryStatus.DELIVERED:
        if state in {"RETURN", "RETURNING"}:
            _record(delivery, DeliveryStatus.RETURN_HOME, "rover returning home")
            changed = True
        elif state in {"IDLE", "HOME", "MANUAL"} and not block.get("active"):
            _record(delivery, DeliveryStatus.RETURN_HOME, "rover returned home")
            _record(delivery, DeliveryStatus.HOME, "rover at home")
            _record(delivery, DeliveryStatus.IDLE, "delivery complete")
            delivery.completed_at = _utcnow()
            changed = True

    if delivery.status == DeliveryStatus.RETURN_HOME:
        if state in {"IDLE", "HOME", "MANUAL"} and not block.get("active"):
            _record(delivery, DeliveryStatus.HOME, "rover at home")
            _record(delivery, DeliveryStatus.IDLE, "delivery complete")
            delivery.completed_at = _utcnow()
            changed = True

    if changed:
        await db.commit()
        await _broadcast_delivery(delivery)
        if arrived_now:
            schedule_marker_check(str(delivery.id))    # advisory ArUco check, runs in the background


class TelemetryPoller:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._last_route_sync: dict[str, float] = {}
        self._offline_broadcast: set[str] = set()

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="esp32_telemetry")

    async def stop(self) -> None:
        self._stopping = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _run(self) -> None:
        # Let startup finish before the first poll.
        await asyncio.sleep(1.0)
        while not self._stopping:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Telemetry poll failed")
            await asyncio.sleep(max(settings.TELEMETRY_POLL_MS, 200) / 1000.0)

    async def _poll_once(self) -> None:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Robot).where(Robot.platform.in_(["ESP32", "esp32"]))
            )
            robots = result.scalars().all()

        for robot in robots:
            client = Esp32Client(
                base_url=robot.base_url or settings.ROBOT_BASE_URL,
                api_user=robot.api_user,
                api_password=robot.api_password,
            )
            try:
                payload = await client.status()
            except RobotUnavailable as exc:
                await self._mark_unreachable(str(robot.id), str(exc))
                continue
            except Exception as exc:  # defensive: never let one robot kill the loop
                await self._mark_unreachable(str(robot.id), str(exc))
                continue

            await self._apply_status(str(robot.id), payload)

            # Refresh the saved-route list periodically so the app can show
            # newly recorded routes without a manual sync.
            now = asyncio.get_event_loop().time()
            last = self._last_route_sync.get(str(robot.id), 0.0)
            if now - last >= settings.ROUTE_SYNC_INTERVAL_S:
                try:
                    info = await client.info()
                    async with AsyncSessionLocal() as db:
                        robot_row = await db.get(Robot, robot.id)
                        if robot_row is not None:
                            await sync_routes(db, robot_row, info=info, status=payload)
                    self._last_route_sync[str(robot.id)] = now
                except Exception:
                    logger.debug("Route sync skipped for %s", robot.name, exc_info=True)

    async def _mark_unreachable(self, robot_id: str, reason: str) -> None:
        async with AsyncSessionLocal() as db:
            robot = await db.get(Robot, robot_id)
            if robot is None:
                return
            if robot.status == RobotStatus.ONLINE:
                robot.status = RobotStatus.OFFLINE
                await log_event(
                    db,
                    type="robot.offline",
                    severity=EventSeverity.WARN,
                    robot_id=robot_id,
                    payload={"reason": reason[:300]},
                )
                await db.commit()
                if robot_id not in self._offline_broadcast:
                    self._offline_broadcast.add(robot_id)
                    await hub.broadcast(
                        "robot.offline",
                        {"robot_id": robot_id, "reason": reason[:200]},
                    )

    async def _apply_status(self, robot_id: str, payload: dict[str, Any]) -> None:
        x, y, theta = pose_from_status(payload)
        control_mode = control_mode_from_status(payload)
        safety_state = safety_state_from_status(payload)
        slam_state = slam_state_from_status(payload)
        now = _utcnow()

        async with AsyncSessionLocal() as db:
            robot = await db.get(Robot, robot_id)
            if robot is None:
                return
            was_offline = robot.status != RobotStatus.ONLINE
            robot.status = RobotStatus.ONLINE
            robot.last_seen = now
            robot.control_mode = control_mode
            robot.safety_state = safety_state
            robot.slam_state = slam_state
            robot.pose_x = x
            robot.pose_y = y
            robot.pose_theta = theta
            robot.firmware_version = str(payload.get("fw") or robot.firmware_version or "")
            robot.telemetry_json = redact_receiver_code(payload)   # the one-time code must not sit in the database

            # Keep cached safety state in sync so mode switches and E-stop
            # validation reflect the rover's real state.
            from app.safety.manager import safety_manager

            safety_manager._cache.current_mode = control_mode
            safety_manager._cache.current_safety_state = safety_state
            # The firmware's own state decides when the rover is out of the
            # emergency stop again. The flag used to be cleared only by an
            # explicit mode call, so an app that never sets the mode would be
            # told to re-select it forever.
            if control_mode != ControlMode.STOPPED:
                safety_manager._cache.needs_mode_reselection = False

            await db.commit()
            await db.refresh(robot)
            self._offline_broadcast.discard(robot_id)

            if was_offline:
                await hub.broadcast(
                    "robot.online",
                    {
                        "id": robot_id,
                        "name": robot.name,
                        "status": robot.status.value,
                        "control_mode": robot.control_mode.value,
                        "safety_state": robot.safety_state.value,
                    },
                )

            # The Android client follows the classic dashboard contract for
            # the pose and for feed freshness. The ESP32 has no push channel,
            # so the poller emits them from the polled report.
            await hub.broadcast(
                "robot.pose_update",
                {"x": x, "y": y, "theta": theta, "timestamp": now.isoformat()},
            )
            await hub.broadcast(
                "robot.freshness",
                {"connection_state": "ONLINE", "last_seen": now.isoformat()},
            )

            await hub.broadcast(
                "robot.telemetry",
                {
                    "robot_id": robot_id,
                    "status": robot.status.value,
                    "connection_state": "ONLINE",
                    "control_mode": robot.control_mode.value,
                    "safety_state": robot.safety_state.value,
                    "slam_state": robot.slam_state.value,
                    "battery_level": robot.battery_level,
                    "pose": {"x": x, "y": y, "theta": theta, "timestamp": now.isoformat()},
                    "firmware_version": robot.firmware_version,
                    "platform": robot.platform,
                    "rover_state": payload.get("state"),
                    "rover_mode": payload.get("mode"),
                    "front_distance_cm": payload.get("f"),
                    "side_distance_cm": payload.get("s"),
                    "obstacle_threshold_cm": payload.get("th"),
                    "route_count": len(payload.get("dests") or []),
                    "selected_route": payload.get("dest"),
                    "delivery": redact_receiver_code(payload).get("d"),
                    "qr": payload.get("q"),
                    "counters": payload.get("cnt"),
                    "wifi_clients": payload.get("cli"),
                    "free_heap": payload.get("heap"),
                    "uptime_s": payload.get("up"),
                    "physical_execution_confirmed": False,
                },
            )

            await _sync_delivery(db, robot, payload)


telemetry_poller = TelemetryPoller()
