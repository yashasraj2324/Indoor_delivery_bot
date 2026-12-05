"""Nav2-compatible bridge that drives the ESP32 rover's saved routes."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

from app.nav2.bridge import GoalStatus, Nav2Bridge, Pose
from app.robot.client import Esp32Client, RobotUnavailable

logger = logging.getLogger(__name__)


class Esp32RouteBridge(Nav2Bridge):
    """Implements the Nav2Bridge interface using ``/api/action`` calls.

    * ``send_goal(pose)`` with ``pose.route_slot`` selects that slot and starts
      the firmware's ``delivery`` action, preserving the rover's own OTP/QR
      verification and automatic return-home behaviour.
    * ``send_goal(pose)`` with ``pose.home=True`` calls the firmware's
      ``return`` action.
    * Arrival is reported by the telemetry poller, not by callbacks, because
      the firmware has no event stream.
    """

    def __init__(
        self,
        client_factory: Callable[[], Esp32Client],
        robot_id: str,
    ) -> None:
        self._client_factory = client_factory
        self.robot_id = robot_id
        self._goals: dict[str, GoalStatus] = {}
        self._result_callback = None
        self._feedback_callback = None
        self._last_client: Esp32Client | None = None

    def _client(self) -> Esp32Client:
        client = self._client_factory()
        self._last_client = client
        return client

    @property
    def last_client(self) -> Esp32Client | None:
        return self._last_client

    async def send_goal(self, pose: Pose, delivery_id: str) -> str:
        goal_id = f"esp32-{uuid.uuid4().hex[:12]}"
        self._goals[goal_id] = GoalStatus.PENDING
        client = self._client()

        try:
            if pose.home:
                await client.return_home()
                logger.info("ESP32 return-home started for delivery %s", delivery_id)
            else:
                if pose.route_slot is None:
                    raise RobotUnavailable(
                        "Destination has no route_slot; sync routes from the rover first"
                    )
                await client.dispatch_route(pose.route_slot, delivery_id, stop_room=pose.stop_room)
                logger.info(
                    "ESP32 route slot %s started for delivery %s",
                    pose.route_slot,
                    delivery_id,
                )
        except RobotUnavailable:
            self._goals[goal_id] = GoalStatus.FAILED
            raise

        self._goals[goal_id] = GoalStatus.ACTIVE
        return goal_id

    async def cancel_goal(self, goal_id: str) -> None:
        client = self._client()
        try:
            await client.cancel()
        finally:
            self._goals[goal_id] = GoalStatus.CANCELLED
        logger.info("ESP32 goal cancelled: %s", goal_id)

    def get_goal_status(self, goal_id: str) -> GoalStatus | None:
        return self._goals.get(goal_id)

    # The telemetry poller is the source of truth for completion.
    async def mark_succeeded(self, goal_id: str) -> None:
        self._goals[goal_id] = GoalStatus.SUCCEEDED
