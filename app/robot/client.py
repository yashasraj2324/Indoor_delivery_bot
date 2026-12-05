"""ESP32 SMART-MATE HTTP client.

The current rover firmware is an access point at ``192.168.4.1`` and exposes a
small, unauthenticated (unless ``REQUIRE_LOGIN`` is set) HTTP API.  This module
is the only place in the backend that speaks that API.

Everything here fails soft: callers receive :class:`RobotUnavailable` and can
return a clean 503/409 instead of crashing the server.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class RobotUnavailable(RuntimeError):
    """Raised when the rover cannot be reached or rejects a command."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RobotCommandError(RobotUnavailable):
    """Raised when the rover answers but reports ``ok: false``."""


def _refusal_message(response: httpx.Response) -> str | None:
    """The firmware's own text when it refuses a command, or None for anything else."""
    try:
        data = response.json()
    except ValueError:
        return None
    if isinstance(data, dict) and data.get("ok") is False:
        text = str(data.get("msg") or data.get("message") or "").strip()
        return text or "Rover rejected command"
    return None


def _reason(exc: Exception) -> str:
    """Human readable cause. httpx connect errors carry an empty message."""
    detail = str(exc).strip()
    return detail if detail else type(exc).__name__


class Esp32Client:
    """Thin async wrapper around the SMART-MATE ``/api/*`` endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float | None = None,
        api_user: str | None = None,
        api_password: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or settings.ROBOT_BASE_URL).rstrip("/")
        self.timeout = timeout or settings.ROBOT_HTTP_TIMEOUT_S
        self.api_user = api_user
        self.api_password = api_password
        self._transport = transport     # tests inject a fake rover here

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        auth = None
        if self.api_user:
            # The ESP32 WebServer challenges with BASIC_AUTH; Digest never succeeds against it.
            auth = httpx.BasicAuth(self.api_user, self.api_password or "")
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            auth=auth,
            headers={"Accept": "application/json"},
            transport=self._transport,
        )

    async def _get(self, path: str, **params: Any) -> Any:
        try:
            async with self._client() as client:
                response = await client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise RobotUnavailable(f"Rover unreachable at {self.base_url}: {_reason(exc)}") from exc

        if response.status_code >= 400:
            refusal = _refusal_message(response)
            if refusal:
                raise RobotCommandError(refusal, status_code=response.status_code)
            raise RobotUnavailable(
                f"Rover returned HTTP {response.status_code} for {path}",
                status_code=response.status_code,
            )

        content_type = response.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                data = response.json()
            except ValueError as exc:
                raise RobotUnavailable(f"Invalid JSON from rover for {path}") from exc
            if isinstance(data, dict) and data.get("ok") is False:
                raise RobotCommandError(
                    str(data.get("msg") or data.get("message") or "Rover rejected command")
                )
            return data
        return response.text

    async def _post_form(self, path: str, **data: Any) -> Any:
        try:
            async with self._client() as client:
                response = await client.post(path, data=data)
        except httpx.HTTPError as exc:
            raise RobotUnavailable(f"Rover unreachable at {self.base_url}: {_reason(exc)}") from exc

        if response.status_code >= 400:
            raise RobotUnavailable(
                f"Rover returned HTTP {response.status_code} for {path}",
                status_code=response.status_code,
            )
        try:
            payload = response.json()
        except ValueError:
            return response.text
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise RobotCommandError(
                str(payload.get("msg") or payload.get("message") or "Rover rejected command")
            )
        return payload

    # ------------------------------------------------------------------
    # Read endpoints
    # ------------------------------------------------------------------

    async def status(self) -> dict[str, Any]:
        data = await self._get("/api/status")
        return data if isinstance(data, dict) else {}

    async def info(self) -> dict[str, Any]:
        data = await self._get("/api/info")
        return data if isinstance(data, dict) else {}

    async def route_map(self, slot: int) -> dict[str, Any]:
        data = await self._get("/api/map", i=int(slot))
        return data if isinstance(data, dict) else {}

    async def phone_frame(self) -> bytes | None:
        """The newest JPEG the mounted phone posted, or None when there is none yet."""
        try:
            async with self._client() as client:
                response = await client.get("/phoneframe.jpg")
        except httpx.HTTPError as exc:
            raise RobotUnavailable(f"Rover unreachable at {self.base_url}: {_reason(exc)}") from exc
        if response.status_code == 404 or not response.content:
            return None
        body = response.content
        # a JPEG starts with FF D8; anything else is an error page, and 64 KB is the firmware's own cap
        if response.status_code != 200 or len(body) > 64 * 1024 or body[:2] != b"\xff\xd8":
            raise RobotUnavailable("Rover returned an invalid camera frame")
        return body

    async def qr(self) -> dict[str, Any]:
        data = await self._get("/api/qr")
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def drive(self, direction: str) -> Any:
        direction = (direction or "S").upper()[:1]
        if direction not in {"F", "B", "L", "R", "S"}:
            raise ValueError("direction must be one of F, B, L, R, S")
        return await self._get("/api/drive", d=direction)

    async def speed(self, value: int) -> Any:
        return await self._get("/api/speed", v=int(value))

    async def action(self, name: str, **params: Any) -> Any:
        clean = {k: v for k, v in params.items() if v is not None}
        return await self._get("/api/action", name=name, **clean)

    async def verify(self, kind: str, code: str) -> Any:
        return await self._post_form("/api/verify", type=kind, code=code)

    # Convenience aliases used by the safety manager / bridge.
    async def estop(self) -> Any:
        return await self.action("estop")

    async def reset_estop(self) -> Any:
        return await self.action("reset")

    async def cancel(self) -> Any:
        return await self.action("cancel")

    async def return_home(self) -> Any:
        return await self.action("return")

    async def dispatch_route(self, slot: int, delivery_ref: str, stop_room: int | None = None) -> Any:
        await self.action("select", i=int(slot))
        # `to` is only sent for a stop in the middle of the route; the current firmware ignores it, a firmware
        # with multi_stop (docs/FIRMWARE_MULTI_STOP_SPEC.md) drives to that marker room and waits there.
        return await self.action("delivery", ref=delivery_ref, to=stop_room)
