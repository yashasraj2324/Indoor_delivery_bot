"""
Delivery State Machine — Module 4.1

Manages the lifecycle of a delivery.
Requirements: 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Delivery, DeliveryStatus, Destination, EventSeverity, Robot
from app.db.session import AsyncSessionLocal
from app.events.service import log_event
from app.nav2.bridge import GoalResult, GoalStatus, Nav2Bridge, Pose
from app.delivery.state_machine import InvalidTransitionError  # shared class: main.py maps it to HTTP 422

logger = logging.getLogger(__name__)


async def _stop_room_to_visit(db: AsyncSession, robot_id: Any, dest: Any) -> int | None:
    """The marker room to stop at, or None when the destination is the route's end (the normal case).

    A stop in the middle of a recorded route can only be served by a firmware that advertises
    ``multi_stop``; without it the rover would drive past the stop to the route end, so refuse instead.
    """
    from sqlalchemy import func

    if dest is None or dest.stop_room is None or dest.route_map_id is None or dest.stop_order is None:
        return None
    end_order = await db.scalar(
        select(func.max(Destination.stop_order)).where(Destination.route_map_id == dest.route_map_id)
    )
    if end_order is None or dest.stop_order >= end_order:
        return None
    robot = await db.get(Robot, str(robot_id))
    from app.robot.capabilities import rover_capabilities

    if robot is None or not (await rover_capabilities(robot))["multi_stop"]:
        raise InvalidTransitionError(
            "This stop is in the middle of a recorded route. The rover firmware has to be updated before it can "
            "stop there (see docs/FIRMWARE_MULTI_STOP_SPEC.md)."
        )
    return dest.stop_room


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Esp32DeliveryStateMachine:
    """
    State machine for an autonomous delivery.
    
    States: IDLE -> GO_TO_DESTINATION -> ARRIVED -> DELIVERED -> RETURN_HOME -> HOME -> IDLE
    """
    
    def __init__(self, nav2_bridge: Nav2Bridge) -> None:
        self._bridge = nav2_bridge
    
    async def dispatch(self, delivery_id: str, *, two_phase: bool = False) -> None:
        """
        Start a delivery.

        ``two_phase`` (used by the app + ESP32 rover):
          IDLE -> GO_TO_SOURCE (operator confirms loading)
               -> GO_TO_DESTINATION (rover drives the saved route)

        ``two_phase=False`` keeps the original ROS/Nav2 behaviour used by the
        existing tests and simulation: IDLE -> GO_TO_DESTINATION immediately.

        Requirement 5.2
        """
        async with AsyncSessionLocal() as db:
            delivery = await self._get_delivery(db, delivery_id)
            if not delivery:
                raise ValueError(f"Delivery {delivery_id} not found")

            if delivery.status != DeliveryStatus.IDLE:
                raise InvalidTransitionError(f"Cannot dispatch delivery in state {delivery.status}")

            # Get destination pose (requires joining destination or fetching it)
            await db.refresh(delivery, ["destination"])
            dest = delivery.destination

            if two_phase:
                self._record_transition(delivery, DeliveryStatus.IDLE, DeliveryStatus.GO_TO_SOURCE)
                delivery.status = DeliveryStatus.GO_TO_SOURCE
                delivery.started_at = _utcnow()
                await db.commit()
                logger.info("Delivery %s dispatched. Waiting at source.", delivery_id)
                return

            nav_pose = Pose(
                x=dest.x,
                y=dest.y,
                theta=dest.theta,
                route_slot=dest.route_slot,
                stop_room=await _stop_room_to_visit(db, delivery.robot_id, dest),
            )

            # Record transition and update status BEFORE sending goal to avoid race conditions
            self._record_transition(delivery, DeliveryStatus.IDLE, DeliveryStatus.GO_TO_DESTINATION)
            delivery.status = DeliveryStatus.GO_TO_DESTINATION
            delivery.started_at = delivery.started_at or _utcnow()

            # Send nav goal
            goal_id = await self._bridge.send_goal(nav_pose, delivery_id)
            delivery.nav_goal_id = goal_id

            await db.commit()

            logger.info("Delivery %s dispatched. Nav goal: %s", delivery_id, goal_id)

    async def mark_at_source(self, delivery_id: str) -> None:
        """Advance GO_TO_SOURCE -> AT_SOURCE (used by the telemetry poller)."""
        async with AsyncSessionLocal() as db:
            delivery = await self._get_delivery(db, delivery_id)
            if not delivery or delivery.status != DeliveryStatus.GO_TO_SOURCE:
                return
            self._record_transition(delivery, DeliveryStatus.GO_TO_SOURCE, DeliveryStatus.AT_SOURCE)
            delivery.status = DeliveryStatus.AT_SOURCE
            await db.commit()

    async def start_transit(self, delivery_id: str, *, actor_id: str | None = None) -> None:
        """Confirm loading: AT_SOURCE -> GO_TO_DESTINATION and start the route."""
        async with AsyncSessionLocal() as db:
            delivery = await self._get_delivery(db, delivery_id)
            if not delivery:
                raise ValueError(f"Delivery {delivery_id} not found")
            if delivery.status not in (DeliveryStatus.GO_TO_SOURCE, DeliveryStatus.AT_SOURCE):
                raise InvalidTransitionError(
                    f"Cannot confirm loading in state {delivery.status}"
                )

            await db.refresh(delivery, ["destination"])
            dest = delivery.destination

            if delivery.status == DeliveryStatus.GO_TO_SOURCE:
                self._record_transition(delivery, DeliveryStatus.GO_TO_SOURCE, DeliveryStatus.AT_SOURCE)
            self._record_transition(delivery, DeliveryStatus.AT_SOURCE, DeliveryStatus.GO_TO_DESTINATION)
            delivery.status = DeliveryStatus.GO_TO_DESTINATION
            delivery.loading_confirmed_at = _utcnow()
            delivery.started_at = delivery.started_at or _utcnow()

            nav_pose = Pose(
                x=dest.x if dest else 0.0,
                y=dest.y if dest else 0.0,
                theta=dest.theta if dest else 0.0,
                route_slot=dest.route_slot if dest else None,
                stop_room=await _stop_room_to_visit(db, delivery.robot_id, dest) if dest else None,
            )
            goal_id = await self._bridge.send_goal(nav_pose, delivery_id)
            delivery.nav_goal_id = goal_id

            await db.commit()
            logger.info("Delivery %s loading confirmed; route started (%s)", delivery_id, goal_id)

    async def on_pickup_confirmed(
        self,
        delivery_id: str,
        user_id: str,
        *,
        send_return_goal: bool = True,
        verification_method: str = "app_confirmation",
    ) -> None:
        """
        Transition ARRIVED -> DELIVERED and, when the robot does not return
        itself, trigger the return leg.

        Requirement 5.4, 5.5
        """
        async with AsyncSessionLocal() as db:
            delivery = await self._get_delivery(db, delivery_id)
            if not delivery:
                raise ValueError(f"Delivery {delivery_id} not found")
                
            if delivery.status != DeliveryStatus.ARRIVED:
                raise InvalidTransitionError(f"Cannot confirm pickup in state {delivery.status}")
                
            self._record_transition(delivery, DeliveryStatus.ARRIVED, DeliveryStatus.DELIVERED)
            delivery.status = DeliveryStatus.DELIVERED
            delivery.delivered_at = _utcnow()
            delivery.verification_method = verification_method
            
            # Trigger log event for pickup
            await log_event(
                db, 
                type="delivery.pickup_confirmed", 
                severity=EventSeverity.INFO, 
                robot_id=str(delivery.robot_id),
                user_id=user_id,
                payload={"delivery_id": delivery_id, "verification_method": verification_method}
            )

            if send_return_goal:
                # Now transition to RETURN_HOME and send the return goal.
                self._record_transition(delivery, DeliveryStatus.DELIVERED, DeliveryStatus.RETURN_HOME)
                delivery.status = DeliveryStatus.RETURN_HOME

                # Note: A real app would get the "Home" destination pose for this map.
                nav_pose = Pose(x=0.0, y=0.0, theta=0.0, home=True)

                goal_id = await self._bridge.send_goal(nav_pose, delivery_id)
                delivery.nav_goal_id = goal_id

            await db.commit()
            logger.info("Delivery %s pickup confirmed.", delivery_id)

    async def cancel(self, delivery_id: str, *, actor_id: str | None = None, reason: str = "") -> None:
        """Cancel an in-flight delivery (does not assert a physical stop).

        An E-stopped delivery may also be cancelled: the operator has to
        release the robot explicitly before it can carry a new parcel.
        """
        async with AsyncSessionLocal() as db:
            delivery = await self._get_delivery(db, delivery_id)
            if not delivery:
                raise ValueError(f"Delivery {delivery_id} not found")
            if delivery.status in (
                DeliveryStatus.DELIVERED,
                DeliveryStatus.HOME,
                DeliveryStatus.CANCELLED,
            ):
                raise InvalidTransitionError(f"Cannot cancel delivery in state {delivery.status}")

            self._record_transition(delivery, delivery.status, DeliveryStatus.CANCELLED)
            delivery.status = DeliveryStatus.CANCELLED
            delivery.cancellation_requested = True
            delivery.completed_at = _utcnow()

            await log_event(
                db,
                type="delivery.cancelled",
                severity=EventSeverity.WARN,
                robot_id=str(delivery.robot_id),
                user_id=actor_id,
                payload={"delivery_id": delivery_id, "reason": reason},
            )
            await db.commit()

    async def on_emergency_stop(self, delivery_id: str, reason: str = "") -> None:
        """
        Transition any state -> EMERGENCY_STOP.
        Requirement 5.7
        """
        async with AsyncSessionLocal() as db:
            delivery = await self._get_delivery(db, delivery_id)
            if not delivery:
                return
                
            old_status = delivery.status
            if old_status == DeliveryStatus.EMERGENCY_STOP:
                return
                
            self._record_transition(delivery, old_status, DeliveryStatus.EMERGENCY_STOP)
            delivery.status = DeliveryStatus.EMERGENCY_STOP
            
            await db.commit()
            logger.warning("Delivery %s transitioned to EMERGENCY_STOP", delivery_id)
            
    async def on_nav_result(self, delivery_id: str, result: GoalResult) -> None:
        """
        Handle a navigation result callback from the goal tracker.
        Advances state based on current state and goal outcome.
        Requirement 5.3, 5.6
        """
        if not delivery_id:
            return
            
        async with AsyncSessionLocal() as db:
            delivery = await self._get_delivery(db, delivery_id)
            if not delivery:
                return
                
            # If goal failed or cancelled, trigger emergency/error state
            if result.status in (GoalStatus.FAILED, GoalStatus.CANCELLED):
                logger.error("Delivery %s nav goal failed/cancelled", delivery_id)
                old_status = delivery.status
                self._record_transition(delivery, old_status, DeliveryStatus.EMERGENCY_STOP)
                delivery.status = DeliveryStatus.EMERGENCY_STOP
                await db.commit()
                return

            # Note: Goal is SUCCEEDED
            if delivery.status == DeliveryStatus.GO_TO_DESTINATION:
                # Arrived at destination
                self._record_transition(delivery, DeliveryStatus.GO_TO_DESTINATION, DeliveryStatus.ARRIVED)
                delivery.status = DeliveryStatus.ARRIVED
                await db.commit()
                logger.info("Delivery %s arrived at destination", delivery_id)
                
            elif delivery.status == DeliveryStatus.RETURN_HOME:
                # Arrived back home
                self._record_transition(delivery, DeliveryStatus.RETURN_HOME, DeliveryStatus.HOME)
                self._record_transition(delivery, DeliveryStatus.HOME, DeliveryStatus.IDLE)
                delivery.status = DeliveryStatus.IDLE
                delivery.completed_at = _utcnow()
                await db.commit()
                logger.info("Delivery %s completed and robot is IDLE", delivery_id)

    async def _get_delivery(self, db: AsyncSession, delivery_id: str) -> Delivery | None:
        res = await db.execute(select(Delivery).where(Delivery.id == delivery_id))
        return res.scalar_one_or_none()
        
    def _record_transition(self, delivery: Delivery, from_state: DeliveryStatus, to_state: DeliveryStatus) -> None:
        """
        Records the transition in the history json.
        Requirement 5.8
        """
        # Ensure we are working with a new list object so SQLAlchemy detects the mutation
        history = list(delivery.state_history_json) if delivery.state_history_json else []
        history.append({
            "from": from_state.value,
            "to": to_state.value,
            "timestamp": _utcnow().isoformat()
        })
        delivery.state_history_json = history
