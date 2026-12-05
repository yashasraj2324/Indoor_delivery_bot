"""Printable markers for a destination (stop).

One number identifies a stop: the *room*. The rover's own camera reads the QR marker ``SMATE:ROOM:<n>``
(the firmware decodes QR only); the backend reads the ArUco marker with the same id from the mounted
phone's camera frames. ArUco uses the 5x5 dictionary with 1000 ids, which covers rooms 0-999.
"""
from __future__ import annotations

import io

import cv2
import numpy as np
import qrcode
from PIL import Image, ImageDraw, ImageFont

ARUCO_DICTIONARY = "DICT_5X5_1000"
MIN_ROOM, MAX_ROOM = 1, 999          # 0 is the dock marker (ROOM 0) and is never a stop
MIN_PRINT_MM = 120                   # smallest size that a 320x240 camera still reads from about 40 cm


def qr_text(room: int) -> str:
    """The text the firmware's QR decoder expects (see docs/QR_NAVIGATION.md in the firmware repo)."""
    return f"SMATE:ROOM:{int(room)}"


def check_room(room: int) -> int:
    if not isinstance(room, int) or isinstance(room, bool) or not MIN_ROOM <= room <= MAX_ROOM:
        raise ValueError(f"room must be a whole number from {MIN_ROOM} to {MAX_ROOM}")
    return room


def aruco_dictionary():
    return cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, ARUCO_DICTIONARY))


def _png(gray: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", gray)
    if not ok:                                              # pragma: no cover - encoder failure
        raise RuntimeError("could not encode the marker")
    return buf.tobytes()


def aruco_image(marker_id: int, px: int = 400) -> np.ndarray:
    """The marker as a grey image with a white quiet zone of one cell around its black border."""
    check_room(marker_id)
    if not 60 <= px <= 2000:
        raise ValueError("size must be 60-2000 pixels")
    cell = max(1, px // 7)                                   # 5 data cells + 2 border cells = 7 across
    inner = cell * 7
    marker = cv2.aruco.generateImageMarker(aruco_dictionary(), marker_id, inner)
    return cv2.copyMakeBorder(marker, cell, cell, cell, cell, cv2.BORDER_CONSTANT, value=255)


def aruco_png(marker_id: int, px: int = 400) -> bytes:
    return _png(aruco_image(marker_id, px))


def qr_image(room: int, px: int = 400) -> Image.Image:
    check_room(room)
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
    qr.add_data(qr_text(room))
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("L")
    return img.resize((px, px), Image.NEAREST)               # nearest keeps the modules crisp


def qr_png(room: int, px: int = 400) -> bytes:
    buf = io.BytesIO()
    qr_image(room, px).save(buf, format="PNG")
    return buf.getvalue()


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:                                        # Pillow older than 10.1
        return ImageFont.load_default()


def sheet_png(name: str, room: int, marker_id: int | None = None) -> bytes:
    """An A4 page (150 dpi) with the ArUco and the QR marker, the stop's name and how big to print.

    Both markers are drawn 700 px wide = about 118 mm at 150 dpi, i.e. at the minimum print size.
    Print the page at 100 % (no "fit to page") and cut the markers out, or glue the page to a board.
    """
    check_room(room)
    marker_id = room if marker_id is None else check_room(marker_id)
    page = Image.new("L", (1240, 1754), 255)
    draw = ImageDraw.Draw(page)
    draw.text((60, 60), name[:40], fill=0, font=_font(72))
    draw.text((60, 160), f"Room {room}", fill=0, font=_font(48))

    aruco = Image.fromarray(aruco_image(marker_id, 700)).resize((700, 700), Image.NEAREST)
    qr = qr_image(room, 700)
    page.paste(aruco, (270, 280))
    draw.text((60, 990), f"ArUco {ARUCO_DICTIONARY}, id {marker_id}  (read by the backend from the phone camera)", fill=0, font=_font(30))
    page.paste(qr, (270, 1050))
    draw.text((60, 1700), f"QR {qr_text(room)}  (read by the rover).  Print at 100 %, markers about {MIN_PRINT_MM} mm.", fill=0, font=_font(26))

    buf = io.BytesIO()
    page.save(buf, format="PNG", dpi=(150, 150))
    return buf.getvalue()
