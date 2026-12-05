"""Find ArUco markers in the mounted phone's camera frames and check arrival at a destination.

Advisory only: the result is recorded on the delivery and in the events log, it never blocks a delivery.
The phone posts small JPEGs (about 320x240, a few per second) to the rover, which the backend reads with
``Esp32Client.phone_frame()``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

import cv2
import numpy as np

from app.robot.client import RobotUnavailable
from app.robot.markers import aruco_dictionary

logger = logging.getLogger(__name__)

VERIFIED, NOT_SEEN, SKIPPED = "VERIFIED", "NOT_SEEN", "SKIPPED"


def _detector() -> "cv2.aruco.ArucoDetector":
    params = cv2.aruco.DetectorParameters()
    params.minMarkerPerimeterRate = 0.02          # small frames: allow markers down to about 25 px across
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    return cv2.aruco.ArucoDetector(aruco_dictionary(), params)


def detect_ids(jpeg: bytes) -> list[int]:
    """Ids of every ArUco marker found in one JPEG (empty when none, or when the bytes are not an image)."""
    if not jpeg:
        return []
    try:
        frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if frame is None:
            return []
        _corners, ids, _rejected = _detector().detectMarkers(frame)
    except cv2.error:                       # a corrupt frame must never break the arrival check
        logger.debug("OpenCV could not read a camera frame")
        return []
    return sorted(int(i) for i in ids.flatten()) if ids is not None else []


async def verify_arrival(
    fetch_frame: Callable[[], Awaitable[bytes | None]],
    marker_id: int,
    *,
    timeout_s: float = 15.0,
    interval_s: float = 0.4,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> str:
    """VERIFIED when the destination's marker shows up in a frame within the timeout.

    NOT_SEEN when frames arrived but never showed it; SKIPPED when there was no camera at all
    (no frame ever arrived), because then nothing can be said either way.
    """
    deadline = clock() + timeout_s
    got_frame = False
    while True:
        try:
            frame = await fetch_frame()
        except RobotUnavailable:
            frame = None
        if frame:
            got_frame = True
            if marker_id in await asyncio.to_thread(detect_ids, frame):
                return VERIFIED
        if clock() >= deadline:
            return NOT_SEEN if got_frame else SKIPPED
        await sleep(interval_s)
