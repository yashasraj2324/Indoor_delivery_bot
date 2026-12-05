"""Marker generation (ArUco + QR) and ArUco detection at the phone camera's resolution. No hardware needed."""
import asyncio

import cv2
import numpy as np
import pytest

from app.robot.aruco import NOT_SEEN, SKIPPED, VERIFIED, detect_ids, verify_arrival
from app.robot.client import RobotUnavailable
from app.robot.markers import (
    MAX_ROOM,
    aruco_image,
    aruco_png,
    check_room,
    qr_png,
    qr_text,
    sheet_png,
)


def _decode(png: bytes) -> np.ndarray:
    return cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)


def phone_frame(marker_px: int | None, ident: int = 123, angle: float = 0, blur: int = 0, quality: int = 70) -> bytes:
    """A 320x240 JPEG like the mounted phone posts, with an optional marker in it."""
    frame = np.full((240, 320), 140, np.uint8)
    if marker_px:
        img = cv2.resize(aruco_image(ident, 420), (marker_px, marker_px), interpolation=cv2.INTER_AREA)
        y0, x0 = (240 - marker_px) // 2, (320 - marker_px) // 2
        frame[y0:y0 + marker_px, x0:x0 + marker_px] = img
    if angle:
        frame = cv2.warpAffine(frame, cv2.getRotationMatrix2D((160, 120), angle, 1.0), (320, 240), borderValue=140)
    if blur:
        frame = cv2.GaussianBlur(frame, (blur, blur), 0)
    ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    assert ok
    return jpg.tobytes()


# ------------------------------------------------------------------------------------ generation
@pytest.mark.parametrize("bad", [0, 1000, -1, True, "5", None, 3.5])
def test_only_rooms_1_to_999_are_valid(bad):
    with pytest.raises(ValueError):
        check_room(bad)


@pytest.mark.parametrize("ok", [1, 2, 123, MAX_ROOM])
def test_valid_rooms_are_accepted(ok):
    assert check_room(ok) == ok


def test_qr_text_is_what_the_firmware_expects():
    assert qr_text(101) == "SMATE:ROOM:101"


def test_the_qr_marker_decodes_to_that_text():
    img = _decode(qr_png(101, 500))
    text, _points, _ = cv2.QRCodeDetector().detectAndDecode(img)
    assert text == "SMATE:ROOM:101"


@pytest.mark.parametrize("ident", [1, 7, 123, 999])
def test_every_aruco_marker_reads_back_as_itself(ident):
    assert detect_ids(aruco_png(ident, 400)) == [ident]


def test_aruco_size_is_limited():
    for px in (10, 59, 2001):
        with pytest.raises(ValueError):
            aruco_image(5, px)


def test_the_sheet_carries_both_markers_and_decodes():
    png = sheet_png("Pharmacy", 42)
    page = _decode(png)
    assert page.shape == (1754, 1240)                       # A4 at 150 dpi
    assert detect_ids(png) == [42]
    text, _p, _ = cv2.QRCodeDetector().detectAndDecode(page)
    assert text == "SMATE:ROOM:42"


def test_sheet_can_use_a_marker_id_that_differs_from_the_room():
    assert detect_ids(sheet_png("Lab", 5, marker_id=77)) == [77]


# ------------------------------------------------------------------------------------ detection
@pytest.mark.parametrize("size", [60, 100, 140])
@pytest.mark.parametrize("variant", [{}, {"angle": 15}, {"blur": 3}])
def test_marker_is_found_in_a_phone_sized_jpeg(size, variant):
    assert detect_ids(phone_frame(size, **variant)) == [123]


def test_nothing_is_found_when_there_is_nothing_to_find():
    assert detect_ids(phone_frame(None)) == []
    assert detect_ids(b"not an image") == []
    assert detect_ids(b"") == []


def test_another_marker_is_not_mistaken_for_the_destinations():
    assert detect_ids(phone_frame(140, ident=5)) == [5]


# ------------------------------------------------------------------------------------ arrival check
class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, seconds):
        self.t += seconds


def _run(coro):
    return asyncio.run(coro)


def test_arrival_is_verified_when_the_marker_shows_up():
    clock = Clock()
    frames = [phone_frame(None), phone_frame(None), phone_frame(100)]    # the marker appears on the 3rd frame
    calls = {"n": 0}

    async def fetch():
        i = min(calls["n"], len(frames) - 1)
        calls["n"] += 1
        return frames[i]

    assert _run(verify_arrival(fetch, 123, timeout_s=15, clock=clock, sleep=clock.sleep)) == VERIFIED
    assert calls["n"] == 3


def test_arrival_not_seen_when_frames_never_show_it():
    clock = Clock()

    async def fetch():
        return phone_frame(100, ident=9)                     # a different marker

    assert _run(verify_arrival(fetch, 123, timeout_s=5, clock=clock, sleep=clock.sleep)) == NOT_SEEN
    assert clock.t >= 5


def test_arrival_is_skipped_without_a_camera():
    clock = Clock()

    async def none():
        return None

    async def down():
        raise RobotUnavailable("rover unreachable")

    assert _run(verify_arrival(none, 123, timeout_s=3, clock=clock, sleep=clock.sleep)) == SKIPPED
    clock2 = Clock()
    assert _run(verify_arrival(down, 123, timeout_s=3, clock=clock2, sleep=clock2.sleep)) == SKIPPED
