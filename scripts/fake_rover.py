"""Fake SMART-MATE ESP32 rover.

This is a *test double* for the physical rover. It speaks the same HTTP API
as ``firmware/smartmate_main/smartmate_main.ino`` so the backend can be
exercised end to end (dispatch, OTP verification, automatic return home)
without the hardware on the desk.

It is not a simulator of the navigation itself: the route is a list of timed
steps, exactly like the firmware.

    py -3.12 scripts/fake_rover.py --port 18081

Then point the backend at it:

    POST /admin/robot-connection {"robot_ip": "127.0.0.1", "port": 18081}
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Firmware state names (STN[] in the sketch).
IDLE = "IDLE"
DELIVERY = "DELIVERY"
WAITING = "WAITING"
VERIFIED = "VERIFIED"
RETURNING = "RETURNING"
HOME = "HOME"
ESTOP = "E-STOP"
RECORDING = "RECORDING"
PLAYING = "PLAYING"


# Routes whose recording passed several marker rooms (the firmware stores each one as a checkpoint step).
ROUTE_ROOMS = {2: [21, 22, 23]}


def marker_frame_jpeg(room: int | None) -> bytes | None:
    """A 320x240 frame like the mounted phone posts: a floor and, when room is given, that room's ArUco marker.

    Needs OpenCV and the backend's marker code; returns None when they are not importable.
    """
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import cv2
        import numpy as np
        from app.robot.markers import aruco_image
    except Exception:
        return None
    frame = np.full((240, 320), 140, np.uint8)
    if room is not None and room > 0:
        marker = cv2.resize(aruco_image(room, 420), (120, 120), interpolation=cv2.INTER_AREA)
        frame[60:180, 100:220] = marker
    ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return jpg.tobytes() if ok else None


class FakeRover:
    """Stateful stand-in for the rover's delivery machinery."""

    def __init__(self, drive_seconds: float = 2.0, wait_seconds: float = 120.0, show_marker: bool = True) -> None:
        self.lock = threading.RLock()
        self.show_marker = show_marker              # False: the camera never sees the destination's marker
        self.drive_seconds = drive_seconds
        self.wait_seconds = wait_seconds

        self.state = IDLE
        self.selected = -1
        self.delivery_id = 0
        self.delivery = {
            "active": False,
            "verified": False,
            "id": 0,
            "ref": "",
            "token": "",
            "otp": "",
            "tries": 0,
            "max": 3,
            "left": -1,
        }
        self.history: list[str] = []
        self.log: list[str] = []
        self.pose = {"x": 0.0, "y": 0.0, "h": 0.0}
        self._paths: dict[int, list[tuple[float, float]]] = {}
        self.routes = [
            {"i": 0, "n": "Home", "c": 14, "q": 1, "r": 0},
            {"i": 1, "n": "Lab", "c": 9, "q": 0, "r": 1},
            {"i": 2, "n": "Office", "c": 17, "q": 3, "r": 23},
            {"i": 3, "n": "Store", "c": 8, "q": 0, "r": 3},
            {"i": 4, "n": "Kitchen", "c": 11, "q": 1, "r": 4},
        ]
        self.delivered_count = 0
        self.cancelled_count = 0

    # -- helpers ---------------------------------------------------------
    def _new_credentials(self) -> None:
        self.delivery["otp"] = f"{random.randint(0, 999999):06d}"
        self.delivery["token"] = f"{random.getrandbits(32):08x}"

    def _route(self, slot: int) -> dict | None:
        for route in self.routes:
            if route["i"] == slot:
                return route
        return None

    def log_event(self, text: str) -> None:
        self.log.append(text)
        self.log = self.log[-20:]

    # -- actions ---------------------------------------------------------
    def action(self, name: str, params: dict[str, str]) -> tuple[bool, str, int]:
        with self.lock:
            if name == "estop":
                self.state = ESTOP
                self.delivery["active"] = False
                self.log_event("EMERGENCY STOP")
                return True, "E-STOP engaged", 200
            if name == "reset":
                if self.state == ESTOP:
                    self.state = IDLE
                    self.log_event("E-STOP reset")
                    return True, "Reset", 200
                return False, "Not in E-STOP", 200
            if self.state == ESTOP:
                return False, "E-STOP active - press RESET", 200

            if name == "cancel":
                self.state = IDLE
                if self.delivery["active"] and not self.delivery["verified"]:
                    self.cancelled_count += 1
                self.delivery["active"] = False
                self.delivery["otp"] = ""
                self.delivery["token"] = ""
                self.log_event("Stopped - manual mode")
                return True, "Stopped - manual mode", 200

            if name == "select":
                slot = int(params.get("i", "-1"))
                route = self._route(slot)
                if route is None:
                    return False, "Empty slot", 200
                self.selected = slot
                self.log_event(f"Destination: {route['n']}")
                return True, f"Selected {route['n']}", 200

            if name == "delivery":
                if self.state not in (IDLE, HOME):
                    return False, "Robot busy", 200
                route = self._route(self.selected)
                if route is None:
                    return False, "Select a destination first", 200
                self.delivery_id += 1
                self.delivery.update(
                    {
                        "active": True,
                        "verified": False,
                        "id": self.delivery_id,
                        "ref": (params.get("ref") or "")[:40],
                        "tries": 0,
                        "left": -1,
                    }
                )
                self._new_credentials()
                self.state = DELIVERY
                self._deadline = time.monotonic() + self.drive_seconds
                self._started_at = time.monotonic()
                self.log_event(f"Delivery #{self.delivery_id} to {route['n']}")
                return True, f"Delivery to {route['n']} started", 200

            if name == "return":
                self.state = RETURNING
                self._deadline = time.monotonic() + 1.0
                self.log_event("Manual return started")
                return True, "Returning", 200

            if name == "newcode":
                if not self.delivery["active"]:
                    return False, "No active delivery", 200
                self._new_credentials()
                self.log_event("New delivery code generated")
                return True, "New QR/OTP generated", 200

            return False, "Unknown action", 200

    def verify(self, kind: str, code: str) -> tuple[bool, str, int]:
        with self.lock:
            if self.delivery["verified"]:
                return False, "Delivery already confirmed", 208
            if not self.delivery["active"] or self.state != WAITING:
                return False, "Robot has not arrived yet", 409
            expected = self.delivery["token"] if kind == "token" else self.delivery["otp"]
            if str(code).strip() != str(expected):
                self.delivery["tries"] += 1
                return False, f"Invalid code ({self.delivery['max'] - self.delivery['tries']} attempts left)", 403
            self.delivery["verified"] = True
            self.delivery["otp"] = ""
            self.delivery["token"] = ""
            self.state = VERIFIED
            self.delivered_count += 1
            self._deadline = time.monotonic() + 1.0
            self.log_event(f"Delivery #{self.delivery['id']} CONFIRMED by receiver")
            return True, "Delivery confirmed. Thank you!", 200

    def tick(self) -> None:
        """Advance the simulated timeline."""
        with self.lock:
            deadline = getattr(self, "_deadline", 0.0)
            now = time.monotonic()
            if self.state == DELIVERY and getattr(self, "_started_at", 0.0):
                # The rover drives its timed route: the pose follows the
                # polyline exactly like the firmware's replay.
                progress = (now - self._started_at) / max(self.drive_seconds, 0.1)
                self._move_along_route(progress)
            if not deadline or now < deadline:
                return
            self._deadline = 0.0
            if self.state == DELIVERY:
                self.state = WAITING
                self.delivery["left"] = int(self.wait_seconds)
                self.log_event("Arrived - waiting for the recipient")
            elif self.state == VERIFIED:
                self.state = RETURNING
                self._deadline = now + 1.0
                self._started_at = now
                self.log_event("Returning home")
            elif self.state == RETURNING:
                self.state = HOME
                self.delivery["active"] = False
                self._deadline = now + 0.5
                self.log_event("Home")
            elif self.state == HOME:
                self.state = IDLE
                self.pose = {"x": 0.0, "y": 0.0, "h": 0.0}

    # -- payloads --------------------------------------------------------
    def status(self) -> dict:
        with self.lock:
            state = self.state
            routes = []
            for route in self.routes:
                routes.append(
                    {
                        "i": route["i"],
                        "n": route["n"],
                        "c": route["c"],
                        "d": 0,
                        "q": route["q"],
                        "r": route["r"],
                    }
                )
            delivery = dict(self.delivery)
            if state != WAITING:
                delivery["left"] = -1
            return {
                "state": state,
                "raw": state,
                "mode": "DELIVERY" if state in (DELIVERY, WAITING, VERIFIED) else ("RETURN" if state == RETURNING else "MANUAL"),
                "dir": "S",
                "f": 120.0,
                "s": 120.0,
                "th": 25.0,
                "spd": 170,
                "n": 14,
                "ei": 0,
                "en": 1,
                "oe": 0,
                "blk": False,
                "cli": 1,
                "pcam": False,
                "up": int(time.time()) % 100000,
                "heap": 180000,
                "x": self.pose["x"],
                "y": self.pose["y"],
                "h": self.pose["h"],
                "pe": 1,
                "obs": [],
                "dest": self.selected,
                "dests": routes,
                "cnt": {
                    "deliv": self.delivered_count,
                    "cancel": self.cancelled_count,
                    "auto": 0,
                    "replay": 0,
                    "dstart": self.delivery_id,
                    "avok": 0,
                    "avfail": 0,
                },
                "q": {"cam": False, "room": -1, "age": -1, "w": False, "t": -1, "ok": 0, "miss": 0, "tot": 0},
                "d": delivery,
                "managed": False,
                "hw": "FAKE-ROVER-01",
                "fw": "2.1",
                "hist": list(self.history),
                "log": list(self.log),
            }

    def info(self) -> dict:
        with self.lock:
            return {
                "hw": "FAKE-ROVER-01",
                "fw": "2.1",
                "managed": False,
                "routes": [
                    {"i": r["i"], "n": r["n"], "c": r["c"], "q": r["q"], "r": r["r"]}
                    for r in self.routes
                ],
            }

    def route_map(self, slot: int) -> dict:
        with self.lock:
            route = self._route(slot)
            if route is None:
                return {"ok": False, "msg": "Empty slot"}
            steps = route["c"]
            path = [[0, 0]]
            x = y = 0.0
            for index in range(steps):
                x += 10.0
                path.append([round(x, 1), round(y, 1)])
            self._paths[slot] = [(float(px), float(py)) for px, py in path]
            return {
                "ok": True,
                "i": slot,
                "n": route["n"],
                "steps": steps,
                "path": path,
                "cps": self._checkpoints(slot, route, x, y),
                "end": [round(x, 1), round(y, 1)],
            }

    def _checkpoints(self, slot: int, route: dict, end_x: float, end_y: float) -> list[dict]:
        rooms = ROUTE_ROOMS.get(slot)
        if rooms:
            steps = route["c"]
            return [
                {"x": 10.0 * s, "y": 0.0, "room": room, "step": s}
                for room, s in zip(rooms, [steps // 4, steps // 2, steps - 1])
            ]
        return [{"x": end_x, "y": end_y, "room": route["r"], "step": route["c"] - 1}] if route["q"] else []

    def camera_frame(self) -> bytes | None:
        """The mounted phone's view: the marker of the room the rover is waiting at, when it is waiting."""
        with self.lock:
            route = self._route(self.selected)
            room = route["r"] if (self.state == WAITING and route is not None and self.show_marker) else None
        return marker_frame_jpeg(room)

    def _path_for(self, slot: int) -> list[tuple[float, float]]:
        """Polyline of a route in centimetres, built the same way as the firmware."""
        if slot in self._paths:
            return self._paths[slot]
        route = self._route(slot)
        if route is None:
            return [(0.0, 0.0)]
        path = [(0.0, 0.0)]
        x = 0.0
        for _ in range(route["c"]):
            x += 10.0
            path.append((x, 0.0))
        self._paths[slot] = path
        return path

    def _move_along_route(self, progress: float) -> None:
        """Put the rover on its route, the way the firmware's timed replay does."""
        path = self._path_for(self.selected)
        if len(path) < 2:
            return
        progress = max(0.0, min(1.0, progress))
        position = progress * (len(path) - 1)
        index = min(int(position), len(path) - 2)
        fraction = position - index
        x0, y0 = path[index]
        x1, y1 = path[index + 1]
        self.pose["x"] = x0 + (x1 - x0) * fraction
        self.pose["y"] = y0 + (y1 - y0) * fraction
        self.pose["h"] = 0.0 if x1 >= x0 else 180.0

    def qr(self) -> dict:
        with self.lock:
            return {
                "state": self.state,
                "active": self.delivery["active"],
                "verified": self.delivery["verified"],
                "id": self.delivery["id"],
                "token": self.delivery["token"],
                "otp": self.delivery["otp"],
            }


class Handler(BaseHTTPRequestHandler):
    rover: FakeRover
    user: str | None = None
    password: str | None = None

    def log_message(self, fmt: str, *args) -> None:  # keep the console readable
        return

    def _authorized(self) -> bool:
        if not self.user:
            return True
        import base64

        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
        except Exception:
            return False
        return decoded == f"{self.user}:{self.password}"

    def _send_json(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if not self._authorized():
            self._send_json({"ok": False, "msg": "unauthorized"}, 401)
            return
        parsed = urlparse(self.path)
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        rover = self.rover

        if parsed.path == "/api/status":
            self._send_json(rover.status())
            return
        if parsed.path == "/api/info":
            self._send_json(rover.info())
            return
        if parsed.path == "/api/map":
            try:
                slot = int(params.get("i", "-1"))
            except ValueError:
                slot = -1
            self._send_json(rover.route_map(slot))
            return
        if parsed.path == "/phoneframe.jpg":
            frame = rover.camera_frame()
            if frame is None:
                self._send_json({"ok": False, "msg": "No frame"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(frame)))
            self.end_headers()
            self.wfile.write(frame)
            return
        if parsed.path == "/api/qr":
            self._send_json(rover.qr())
            return
        if parsed.path == "/api/pub":
            self._send_json({"state": rover.state, "waiting": rover.state == WAITING})
            return
        if parsed.path == "/api/action":
            ok, msg, code = rover.action(params.get("name", ""), params)
            self._send_json({"ok": ok, "msg": msg}, code)
            return
        self._send_json({"ok": False, "msg": "Not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        if not self._authorized():
            self._send_json({"ok": False, "msg": "unauthorized"}, 401)
            return
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        if parsed.path == "/api/verify":
            form = {k: v[0] for k, v in parse_qs(raw).items()}
            ok, msg, code = self.rover.verify(form.get("type", "otp"), form.get("code", ""))
            self._send_json({"ok": ok, "msg": msg}, code)
            return
        self._send_json({"ok": False, "msg": "Not found"}, 404)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument("--drive-seconds", type=float, default=2.0)
    parser.add_argument("--wait-seconds", type=float, default=120.0)
    parser.add_argument("--user", default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--no-marker", action="store_true", help="the camera never shows the destination's ArUco marker")
    args = parser.parse_args()

    rover = FakeRover(drive_seconds=args.drive_seconds, wait_seconds=args.wait_seconds, show_marker=not args.no_marker)
    Handler.rover = rover
    Handler.user = args.user
    Handler.password = args.password

    def ticker() -> None:
        while True:
            time.sleep(0.2)
            rover.tick()

    threading.Thread(target=ticker, daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"fake SMART-MATE rover on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
