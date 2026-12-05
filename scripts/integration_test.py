"""End-to-end delivery test against the fake ESP32 rover.

Starts ``scripts/fake_rover.py``, points the backend at it and walks a full
delivery: book -> dispatch -> confirm loading -> rover drives the saved route
-> recipient verifies with the OTP -> rover returns home -> delivery completes.

    py -3.12 scripts/integration_test.py [base_url]
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8021").rstrip("/")
ROVER_PORT = 18081
ROVER = f"http://127.0.0.1:{ROVER_PORT}"
ROOT = Path(__file__).resolve().parents[1]

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -> {detail}" if detail else ""))


def env_value(key: str, default: str) -> str:
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    return default


def wait_for(label: str, predicate, timeout: float = 20.0, interval: float = 0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    check(f"timeout waiting for {label}", False, f"last={last}")
    return None


def main() -> int:
    rover_process = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "scripts" / "fake_rover.py"),
            "--port",
            str(ROVER_PORT),
            "--drive-seconds",
            "2",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = httpx.Client(base_url=BASE, timeout=20.0)
    rover_client = httpx.Client(base_url=ROVER, timeout=10.0)

    try:
        # The fake rover must be up before the backend polls it.
        for _ in range(40):
            try:
                if rover_client.get("/api/status").status_code == 200:
                    break
            except Exception:
                time.sleep(0.25)
        else:
            check("fake rover reachable", False)
            return 1
        check("fake rover reachable", True, ROVER)

        # Login -------------------------------------------------------------
        email = env_value("ADMIN_EMAIL", "admin@example.com")
        password = env_value("ADMIN_PASSWORD", "change-me-admin-password")
        r = client.post("/auth/login", json={"email": email, "password": password})
        if r.status_code != 200:
            check("POST /auth/login", False, f"{r.status_code} {r.text[:160]}")
            return 1
        client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        check("POST /auth/login", True, email)

        # Point the backend at the fake rover --------------------------------
        r = client.post(
            "/admin/robot-connection",
            json={"robot_ip": "127.0.0.1", "port": ROVER_PORT},
        )
        check(
            "POST /admin/robot-connection",
            r.status_code == 200,
            f"{r.status_code} {r.text[:160]}",
        )

        status = wait_for(
            "rover online",
            lambda: (
                client.get("/robot/status").json()
                if client.get("/robot/status").status_code == 200
                and client.get("/robot/status").json().get("connection_state") == "ONLINE"
                else None
            ),
            timeout=25,
        )
        check("rover reports ONLINE", status is not None, str(status)[:200] if status else "")
        if status is None:
            return 1
        robot_id = status["id"]

        # Sync the saved routes ----------------------------------------------
        r = client.post(f"/admin/robots/{robot_id}/sync-routes")
        check("POST /admin/robots/{id}/sync-routes", r.status_code == 200, f"{r.status_code} {r.text[:160]}")

        destinations = client.get("/destinations").json()
        route_destinations = [d for d in destinations if d.get("route_slot") is not None]
        slots = {d["route_slot"] for d in route_destinations}   # one route can now hold several stops
        check("route destinations synced", len(slots) == 5, f"{len(slots)} slots, {len(route_destinations)} destinations")
        if not route_destinations:
            return 1
        # deliver to the route's last stop; mid-route stops need the firmware change (docs/FIRMWARE_MULTI_STOP_SPEC.md)
        destination = next(d for d in route_destinations
                           if d["route_slot"] == 2 and d.get("stop_state") in (None, "route_end"))

        # Book a delivery ----------------------------------------------------
        r = client.post(
            "/deliveries",
            json={"robot_id": robot_id, "destination_id": destination["id"]},
        )
        check("POST /deliveries", r.status_code == 201, f"{r.status_code} {r.text[:200]}")
        if r.status_code != 201:
            return 1
        delivery = r.json()
        delivery_id = delivery["id"]

        # Dispatch ------------------------------------------------------------
        r = client.post(f"/deliveries/{delivery_id}/dispatch")
        check(
            "POST /deliveries/{id}/dispatch",
            r.status_code == 200 and r.json()["status"] in ("GO_TO_SOURCE", "AT_SOURCE"),
            f"{r.status_code} {r.json().get('status') if r.status_code == 200 else r.text[:160]}",
        )

        # The rover stays home until the package is loaded.
        rover_state = rover_client.get("/api/status").json()["state"]
        check("rover still at home after dispatch", rover_state in ("IDLE", "HOME"), rover_state)

        # Confirm loading ------------------------------------------------------
        r = client.post(f"/deliveries/{delivery_id}/confirm-loading")
        check(
            "POST /deliveries/{id}/confirm-loading",
            r.status_code == 200 and r.json()["status"] == "GO_TO_DESTINATION",
            f"{r.status_code} {r.json().get('status') if r.status_code == 200 else r.text[:200]}",
        )

        rover_state = rover_client.get("/api/status").json()["state"]
        check("rover started its saved route", rover_state == "DELIVERY", rover_state)

        # The rover arrives and waits for the recipient -----------------------
        arrived = wait_for(
            "delivery ARRIVED",
            lambda: (
                client.get(f"/deliveries/{delivery_id}").json()
                if client.get(f"/deliveries/{delivery_id}").json().get("status") == "ARRIVED"
                else None
            ),
            timeout=25,
        )
        check("delivery reaches ARRIVED", arrived is not None, str(arrived)[:160] if arrived else "")
        if arrived is None:
            return 1

        # The recipient verifies with the OTP shown by the rover ---------------
        qr = rover_client.get("/api/qr").json()
        otp = qr.get("otp", "")
        check("rover published an OTP", bool(otp), otp)

        r = rover_client.post("/api/verify", data={"type": "otp", "code": otp})
        check(
            "rover accepted the OTP",
            r.status_code == 200 and r.json().get("ok") is True,
            f"{r.status_code} {r.text[:120]}",
        )

        # Wrong code must be refused ------------------------------------------
        r = rover_client.post("/api/verify", data={"type": "otp", "code": "000000"})
        check(
            "rover refuses a wrong OTP",
            r.status_code in (403, 208, 409),
            f"{r.status_code} {r.text[:120]}",
        )

        # The delivery completes and the rover returns home --------------------
        finished = wait_for(
            "delivery finished",
            lambda: (
                client.get(f"/deliveries/{delivery_id}").json()
                if client.get(f"/deliveries/{delivery_id}").json().get("status") == "IDLE"
                else None
            ),
            timeout=30,
        )
        check("delivery completes back to IDLE", finished is not None, str(finished)[:200] if finished else "")
        if finished:
            history = [f"{h.get('from')}->{h.get('to')}" for h in finished.get("history", [])]
            check(
                "history shows the full lifecycle",
                any("DELIVERED" in h for h in history) and any("RETURN_HOME" in h for h in history),
                ", ".join(history),
            )
            check(
                "verification method is the rover OTP",
                finished.get("verification_method") == "rover_otp",
                str(finished.get("verification_method")),
            )

        rover_state = rover_client.get("/api/status").json()["state"]
        check("rover ended up home", rover_state in ("IDLE", "HOME"), rover_state)

        # The server survived the whole run -----------------------------------
        r = client.get("/health")
        check("GET /health after the run", r.status_code == 200, str(r.status_code))

    finally:
        rover_process.terminate()
        try:
            rover_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            rover_process.kill()

    print(f"\npassed {len(PASS)}, failed {len(FAIL)}")
    for item in FAIL:
        print("  FAILED:", item)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
