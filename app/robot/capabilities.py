"""What the connected rover's firmware can do, read from its own ``/api/info``.

Today's firmware (2.1) reports no ``caps``, so ``multi_stop`` is False: a recorded route can only be driven
to its END. A firmware that implements docs/FIRMWARE_MULTI_STOP_SPEC.md advertises ``"caps": ["multi_stop"]``
and the backend then starts delivering to the intermediate stops too. Never assumed: an unreachable rover
counts as "not supported".
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

from app.db.models import Robot
from app.robot.client import Esp32Client, RobotUnavailable
from app.robot.markers import ARUCO_DICTIONARY

logger = logging.getLogger(__name__)

TTL_S = 30.0
# Firmware limits (MAXDEST and MAXSTEPS in smartmate_main.ino); the firmware does not report them.
MAX_ROUTES = 5
MAX_STEPS = 80

_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def clear_cache() -> None:
    _cache.clear()


def client_for(robot: Robot) -> Esp32Client:
    from app.core.config import settings

    return Esp32Client(
        base_url=robot.base_url or settings.ROBOT_BASE_URL,
        api_user=robot.api_user,
        api_password=robot.api_password,
    )


def parse_info(info: dict[str, Any]) -> dict[str, Any]:
    caps = info.get("caps")
    caps = [str(c) for c in caps] if isinstance(caps, list) else []
    return {
        "reachable": True,
        "firmware": str(info.get("fw") or ""),
        "multi_stop": "multi_stop" in caps,
        "caps": caps,
    }


async def rover_capabilities(
    robot: Robot,
    client: Esp32Client | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Capabilities of this robot's rover (cached for 30 s so booking a delivery stays cheap)."""
    key = str(robot.id)
    hit = _cache.get(key)
    if hit and clock() - hit[0] < TTL_S:
        return hit[1]
    try:
        detail = parse_info(await (client or client_for(robot)).info())
    except RobotUnavailable as exc:
        logger.info("Capabilities unknown, rover unreachable: %s", exc)
        detail = {"reachable": False, "firmware": "", "multi_stop": False, "caps": []}
    result = {
        **detail,
        "max_routes": MAX_ROUTES,
        "max_steps": MAX_STEPS,
        "qr": "SMATE:ROOM:{n}",
        "aruco": ARUCO_DICTIONARY,
    }
    _cache[key] = (clock(), result)
    return result
