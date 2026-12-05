"""When a delivery arrives, look for the destination's ArUco marker in the mounted phone's camera.

Advisory: the result (VERIFIED, NOT_SEEN or SKIPPED) is stored on the delivery and written to the events log.
It never blocks, delays or fails a delivery.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from app.core.config import settings
from app.db.models import Delivery, Destination, EventSeverity, Robot
from app.db.session import AsyncSessionLocal
from app.events.service import log_event
from app.robot.aruco import NOT_SEEN, SKIPPED, VERIFIED, verify_arrival
from app.robot.capabilities import client_for

logger = logging.getLogger(__name__)

_running: set[str] = set()
_tasks: set[asyncio.Task] = set()          # keeps a reference so a running check is not garbage collected

_EVENTS = {
    VERIFIED: ("delivery.marker_verified", EventSeverity.INFO),
    NOT_SEEN: ("delivery.marker_not_seen", EventSeverity.WARN),
    SKIPPED: ("delivery.marker_skipped", EventSeverity.INFO),
}


async def check_arrival_marker(
    delivery_id: str, *, session_factory=AsyncSessionLocal, fetch_frame=None, timeout_s: float | None = None
) -> str | None:
    """Run the check for one delivery and store the result. Returns the result, or None if it was not run."""
    if delivery_id in _running:
        return None
    _running.add(delivery_id)
    try:
        async with session_factory() as db:
            delivery = await db.get(Delivery, delivery_id)
            if delivery is None:
                return None
            dest = await db.get(Destination, str(delivery.destination_id))
            robot = await db.get(Robot, str(delivery.robot_id))
            marker = (dest.marker_id or dest.stop_room) if dest is not None else None

            if marker is None or robot is None:
                result = SKIPPED                       # nothing to look for
            else:
                fetch = fetch_frame or client_for(robot).phone_frame
                result = await verify_arrival(
                    fetch, int(marker), timeout_s=timeout_s if timeout_s is not None else settings.ARUCO_VERIFY_TIMEOUT_S
                )

            delivery.marker_check = result
            delivery.marker_checked_at = datetime.now(timezone.utc)
            event_type, severity = _EVENTS[result]
            await log_event(
                db,
                type=event_type,
                severity=severity,
                robot_id=str(delivery.robot_id),
                payload={"delivery_id": str(delivery.id), "marker_id": marker, "result": result},
            )
            await db.commit()
            return result
    except Exception:                                  # never let a camera problem touch the delivery
        logger.exception("ArUco arrival check failed for delivery %s", delivery_id)
        return None
    finally:
        _running.discard(delivery_id)


def schedule_marker_check(delivery_id: str) -> None:
    """Start the check in the background (does nothing when ARUCO_ENABLED is false)."""
    if not settings.ARUCO_ENABLED:
        return
    task = asyncio.create_task(check_arrival_marker(delivery_id), name=f"aruco-check-{delivery_id}")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
