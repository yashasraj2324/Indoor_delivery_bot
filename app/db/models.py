"""
SQLAlchemy ORM models for all 6 tables.

All ENUMs are defined as Python enum.Enum first, then wrapped in
SQLAlchemy's Enum type so they are shared between models and application code.
"""

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BIGINT,
    CHAR,
    FLOAT,
    JSON,
    Boolean,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.db.session import Base


# ---------------------------------------------------------------------------
# Python enums
# ---------------------------------------------------------------------------


class UserRole(str, enum.Enum):
    SUPER_ADMIN = "SUPER_ADMIN"
    ADMIN = "ADMIN"
    USER = "USER"


class RobotStatus(str, enum.Enum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"


class ControlMode(str, enum.Enum):
    MANUAL = "MANUAL"
    AUTONOMOUS = "AUTONOMOUS"
    STOPPED = "STOPPED"


class SafetyState(str, enum.Enum):
    SAFE = "SAFE"
    SLOW = "SLOW"
    REPLAN = "REPLAN"
    EMERGENCY_STOP = "EMERGENCY_STOP"


class SlamState(str, enum.Enum):
    TRACKING = "TRACKING"
    LOST = "LOST"
    RELOCATING = "RELOCATING"
    IDLE = "IDLE"


class MappingSessionStatus(str, enum.Enum):
    IDLE = "IDLE"
    MAPPING = "MAPPING"
    PAUSED = "PAUSED"
    FINISHED = "FINISHED"


class SlamStatusEnum(str, enum.Enum):
    TRACKING = "TRACKING"
    LOST = "LOST"
    RELOCATING = "RELOCATING"


class DeliveryStatus(str, enum.Enum):
    IDLE = "IDLE"
    GO_TO_SOURCE = "GO_TO_SOURCE"
    AT_SOURCE = "AT_SOURCE"
    GO_TO_DESTINATION = "GO_TO_DESTINATION"
    ARRIVED = "ARRIVED"
    DELIVERED = "DELIVERED"
    RETURN_HOME = "RETURN_HOME"
    HOME = "HOME"
    CANCELLED = "CANCELLED"
    EMERGENCY_STOP = "EMERGENCY_STOP"


class EventSeverity(str, enum.Enum):
    INFO = "INFO"
    WARN = "WARN"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# ORM Models
# ---------------------------------------------------------------------------


class User(Base):
    """Requirement 9.2 — users table."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole, name="userrole"),
        nullable=False,
        default=UserRole.USER,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    # Relationships
    deliveries: Mapped[list["Delivery"]] = relationship(
        "Delivery", back_populates="requester", foreign_keys="Delivery.requester_id"
    )
    events: Mapped[list["Event"]] = relationship("Event", back_populates="user")
    robot_access_grants: Mapped[list["UserRobotAccess"]] = relationship(
        "UserRobotAccess",
        back_populates="user",
        foreign_keys="UserRobotAccess.user_id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (Index("ix_users_email", "email"),)


class Robot(Base):
    """Requirement 9.1 — robots table."""

    __tablename__ = "robots"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    api_key_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[RobotStatus] = mapped_column(
        SAEnum(RobotStatus, name="robotstatus"),
        nullable=False,
        default=RobotStatus.OFFLINE,
    )
    control_mode: Mapped[ControlMode] = mapped_column(
        SAEnum(ControlMode, name="controlmode"),
        nullable=False,
        default=ControlMode.STOPPED,
    )
    safety_state: Mapped[SafetyState] = mapped_column(
        SAEnum(SafetyState, name="safetystate"),
        nullable=False,
        default=SafetyState.SAFE,
    )
    slam_state: Mapped[SlamState] = mapped_column(
        SAEnum(SlamState, name="slamstate"),
        nullable=False,
        default=SlamState.IDLE,
    )
    battery_level: Mapped[float | None] = mapped_column(FLOAT, nullable=True)
    last_seen: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    firmware_version: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # ESP32 gateway columns. platform distinguishes the ROS2/Nav2 robot from
    # the current SMART-MATE rover (plain HTTP, saved timed routes).
    platform: Mapped[str] = mapped_column(String(32), nullable=False, default="ESP32")
    base_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    api_user: Mapped[str | None] = mapped_column(String(100), nullable=True)
    api_password: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Latest dead-reckoned pose (metres / radians) and raw telemetry blob.
    pose_x: Mapped[float | None] = mapped_column(FLOAT, nullable=True)
    pose_y: Mapped[float | None] = mapped_column(FLOAT, nullable=True)
    pose_theta: Mapped[float | None] = mapped_column(FLOAT, nullable=True)
    telemetry_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    # Relationships
    mapping_sessions: Mapped[list["MappingSession"]] = relationship(
        "MappingSession", back_populates="robot"
    )
    deliveries: Mapped[list["Delivery"]] = relationship(
        "Delivery", back_populates="robot"
    )
    events: Mapped[list["Event"]] = relationship("Event", back_populates="robot")
    user_access_grants: Mapped[list["UserRobotAccess"]] = relationship(
        "UserRobotAccess",
        back_populates="robot",
        foreign_keys="UserRobotAccess.robot_id",
        cascade="all, delete-orphan",
    )


class MappingSession(Base):
    """Requirement 9.3 — mapping_sessions table."""

    __tablename__ = "mapping_sessions"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    robot_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36),
        ForeignKey("robots.id", ondelete="RESTRICT"),
        nullable=False,
    )
    status: Mapped[MappingSessionStatus] = mapped_column(
        SAEnum(MappingSessionStatus, name="mappingsessionstatus"),
        nullable=False,
        default=MappingSessionStatus.IDLE,
    )
    elapsed_ms: Mapped[int] = mapped_column(BIGINT, nullable=False, default=0)
    pose_update_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_pose_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    slam_status: Mapped[SlamStatusEnum | None] = mapped_column(
        SAEnum(SlamStatusEnum, name="slamstatusenum"),
        nullable=True,
    )
    map_data_ref: Mapped[str | None] = mapped_column(String(500), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    paused_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    # Relationships
    robot: Mapped["Robot"] = relationship("Robot", back_populates="mapping_sessions")
    destinations: Mapped[list["Destination"]] = relationship(
        "Destination", back_populates="map_session"
    )

    __table_args__ = (Index("ix_mapping_sessions_robot_id", "robot_id"),)


class Destination(Base):
    """Requirement 9.4 — destinations table.

    Two destination families share this table:

    * ROS/Nav2 destinations: ``map_id`` set, ``x``/``y``/``theta`` meaningful.
    * ESP32 route slots: ``robot_id`` + ``route_slot`` set, coordinates 0.0.
      The rover stores the timed route locally; the backend only references
      the slot index that is already saved on the robot.
    """

    __tablename__ = "destinations"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    robot_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36),
        ForeignKey("robots.id", ondelete="CASCADE"),
        nullable=True,
    )
    map_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36),
        ForeignKey("mapping_sessions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    route_slot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    route_steps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    route_checkpoints: Mapped[int | None] = mapped_column(Integer, nullable=True)
    route_room: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # A recording can pass several marker rooms. Each room is a stop = one destination of the route map.
    route_map_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36),
        ForeignKey("route_maps.id", ondelete="SET NULL"),
        nullable=True,
    )
    stop_room: Mapped[int | None] = mapped_column(Integer, nullable=True)    # marker number, 1-999 (0 = dock)
    stop_order: Mapped[int | None] = mapped_column(Integer, nullable=True)   # 0 = first stop on the route
    marker_id: Mapped[int | None] = mapped_column(Integer, nullable=True)    # ArUco id, defaults to stop_room
    x: Mapped[float] = mapped_column(FLOAT, nullable=False, default=0.0)
    y: Mapped[float] = mapped_column(FLOAT, nullable=False, default=0.0)
    theta: Mapped[float] = mapped_column(FLOAT, nullable=False, default=0.0)
    is_home: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    # Relationships
    map_session: Mapped["MappingSession | None"] = relationship(
        "MappingSession", back_populates="destinations"
    )
    robot: Mapped["Robot | None"] = relationship("Robot", foreign_keys=[robot_id])
    deliveries: Mapped[list["Delivery"]] = relationship(
        "Delivery", back_populates="destination", foreign_keys="Delivery.destination_id"
    )

    __table_args__ = (
        Index("ix_destinations_map_id", "map_id"),
        Index("ix_destinations_robot_id", "robot_id"),
        Index("ix_destinations_route_slot", "robot_id", "route_slot"),
        Index("ix_destinations_route_map_id", "route_map_id"),
        UniqueConstraint("route_map_id", "stop_room", name="uq_destinations_route_map_room"),
    )


class RouteMap(Base):
    """One recorded route of a rover (a route slot) with its polyline and the marker rooms it passes.

    The firmware keeps the timed steps; this row keeps what the backend needs to draw a floor plan:
    the dead-reckoned polyline (cm) and the checkpoints ``[{x, y, room, step}]``.
    """

    __tablename__ = "route_maps"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    robot_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), ForeignKey("robots.id", ondelete="CASCADE"), nullable=False
    )
    route_slot: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    path_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    checkpoints_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    __table_args__ = (
        UniqueConstraint("robot_id", "route_slot", name="uq_route_maps_robot_slot"),
    )


class Delivery(Base):
    """Requirement 9.5 — deliveries table."""

    __tablename__ = "deliveries"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    robot_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36),
        ForeignKey("robots.id", ondelete="RESTRICT"),
        nullable=False,
    )
    # Nullable only for deliveries created before explicit pickup locations existed.
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36), ForeignKey("destinations.id", ondelete="RESTRICT"), nullable=True
    )
    destination_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36),
        ForeignKey("destinations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    requester_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    recipient_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_destination_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36),
        ForeignKey("destinations.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[DeliveryStatus] = mapped_column(
        SAEnum(DeliveryStatus, name="deliverystatus"),
        nullable=False,
        default=DeliveryStatus.IDLE,
    )
    state_history_json: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list
    )
    nav_goal_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    loading_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    physical_execution_confirmed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    cancellation_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    verification_method: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # ArUco check of the mounted phone's camera at arrival: VERIFIED, NOT_SEEN or SKIPPED. Advisory only.
    marker_check: Mapped[str | None] = mapped_column(String(16), nullable=True)
    marker_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    robot: Mapped["Robot"] = relationship("Robot", back_populates="deliveries")
    destination: Mapped["Destination"] = relationship(
        "Destination", back_populates="deliveries", foreign_keys=[destination_id]
    )
    source_destination: Mapped["Destination | None"] = relationship(
        "Destination",
        foreign_keys=[source_destination_id],
        primaryjoin="Delivery.source_destination_id == Destination.id",
    )
    requester: Mapped["User"] = relationship(
        "User",
        back_populates="deliveries",
        foreign_keys=[requester_id],
    )
    recipient: Mapped["User | None"] = relationship(
        "User", foreign_keys=[recipient_id]
    )

    __table_args__ = (
        Index("ix_deliveries_robot_id", "robot_id"),
        Index("ix_deliveries_requester_id", "requester_id"),
        Index("ix_deliveries_recipient_id", "recipient_id"),
        Index("ix_deliveries_status", "status"),
    )


class Event(Base):
    """Requirement 9.6 — events append-only audit log table."""

    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    robot_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36),
        ForeignKey("robots.id", ondelete="SET NULL"),
        nullable=True,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    severity: Mapped[EventSeverity] = mapped_column(
        SAEnum(EventSeverity, name="eventseverity"),
        nullable=False,
        default=EventSeverity.INFO,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    robot: Mapped["Robot | None"] = relationship("Robot", back_populates="events")
    user: Mapped["User | None"] = relationship("User", back_populates="events")

    __table_args__ = (
        Index("ix_events_robot_id", "robot_id"),
        Index("ix_events_user_id", "user_id"),
        Index("ix_events_severity", "severity"),
        Index("ix_events_type", "type"),
        Index("ix_events_created_at", "created_at"),
    )


class UserRobotAccess(Base):
    """
    Per-user robot-access grant.

    A USER can only dispatch deliveries on a robot if a row exists here for
    that (user_id, robot_id) pair. ADMIN bypasses this check (admin can act
    on any robot).

    A user may have access to multiple robots, and a robot may be granted to
    multiple users. `granted_by` records which admin provisioned the access
    (audit trail). Soft-deleting a user via DELETE /admin/users/:id cascades
    and revokes all their robot access automatically.
    """

    __tablename__ = "user_robot_access"

    user_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    robot_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36),
        ForeignKey("robots.id", ondelete="CASCADE"),
        primary_key=True,
    )
    granted_by: Mapped[uuid.UUID] = mapped_column(
        CHAR(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    # Relationships
    user: Mapped["User"] = relationship(
        "User", back_populates="robot_access_grants", foreign_keys=[user_id]
    )
    robot: Mapped["Robot"] = relationship(
        "Robot", back_populates="user_access_grants", foreign_keys=[robot_id]
    )
    granted_by_user: Mapped["User"] = relationship(
        "User", foreign_keys=[granted_by]
    )

    __table_args__ = (
        Index("ix_ura_user_id", "user_id"),
        Index("ix_ura_robot_id", "robot_id"),
    )


# ---------------------------------------------------------------------------
# Groups — grant robot access to many users at once
# ---------------------------------------------------------------------------


class Group(Base):
    """A named set of users (e.g. "Ward 3", "Lab technicians")."""

    __tablename__ = "groups"

    id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        CHAR(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    members: Mapped[list["GroupMembership"]] = relationship(
        "GroupMembership", back_populates="group", cascade="all, delete-orphan"
    )
    robot_access: Mapped[list["GroupRobotAccess"]] = relationship(
        "GroupRobotAccess", back_populates="group", cascade="all, delete-orphan"
    )


class GroupMembership(Base):
    __tablename__ = "group_memberships"

    group_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    group: Mapped["Group"] = relationship("Group", back_populates="members")
    user: Mapped["User"] = relationship("User", foreign_keys=[user_id])

    __table_args__ = (Index("ix_group_memberships_user", "user_id"),)


class GroupRobotAccess(Base):
    __tablename__ = "group_robot_access"

    group_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )
    robot_id: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), ForeignKey("robots.id", ondelete="CASCADE"), primary_key=True
    )
    granted_by: Mapped[uuid.UUID] = mapped_column(
        CHAR(36), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    group: Mapped["Group"] = relationship("Group", back_populates="robot_access")
    robot: Mapped["Robot"] = relationship("Robot", foreign_keys=[robot_id])
    granted_by_user: Mapped["User"] = relationship("User", foreign_keys=[granted_by])

    __table_args__ = (Index("ix_group_robot_access_robot", "robot_id"),)
