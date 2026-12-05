"""ESP32 rover integration, SUPER_ADMIN, groups and route-slot destinations

Revision ID: b7f1c2d3e4a5
Revises: 72c1a5e9d031
Create Date: 2026-12-04 17:20:00.000000

Adds everything the backend needs to drive the current SMART-MATE rover:

* SUPER_ADMIN role and the two new delivery states (GO_TO_SOURCE, AT_SOURCE)
  plus CANCELLED.
* Robot gateway columns (platform, base_url, credentials, pose, telemetry).
* Route-slot destinations (robot_id + route_slot, map_id now optional).
* Delivery recipient / loading / cancellation bookkeeping.
* Groups so one robot can be granted to many users at once.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b7f1c2d3e4a5"
down_revision: Union[str, None] = "72c1a5e9d031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _is_mysql() -> bool:
    return op.get_bind().dialect.name in ("mysql", "mariadb")


def _extend_mysql_enum(
    table: str, column: str, values: list[str], default: str | None = None
) -> None:
    if not _is_mysql():
        return
    rendered = ", ".join(f"'{v}'" for v in values)
    default_sql = f" DEFAULT '{default}'" if default else ""
    op.execute(
        f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` "
        f"ENUM({rendered}) NOT NULL{default_sql}"
    )


def upgrade() -> None:
    # ------------------------------------------------------------------
    # Enums (MySQL native ENUM needs an explicit widen)
    # ------------------------------------------------------------------
    _extend_mysql_enum(
        "users",
        "role",
        ["SUPER_ADMIN", "ADMIN", "USER"],
    )
    _extend_mysql_enum(
        "deliveries",
        "status",
        [
            "IDLE",
            "GO_TO_SOURCE",
            "AT_SOURCE",
            "GO_TO_DESTINATION",
            "ARRIVED",
            "DELIVERED",
            "RETURN_HOME",
            "HOME",
            "CANCELLED",
            "EMERGENCY_STOP",
        ],
        default="IDLE",
    )

    # ------------------------------------------------------------------
    # Robots: gateway connection + latest telemetry
    # ------------------------------------------------------------------
    op.add_column(
        "robots",
        sa.Column("platform", sa.String(length=32), nullable=False, server_default="ESP32"),
    )
    op.add_column("robots", sa.Column("base_url", sa.String(length=255), nullable=True))
    op.add_column("robots", sa.Column("api_user", sa.String(length=100), nullable=True))
    op.add_column(
        "robots", sa.Column("api_password", sa.String(length=255), nullable=True)
    )
    op.add_column("robots", sa.Column("pose_x", sa.FLOAT(), nullable=True))
    op.add_column("robots", sa.Column("pose_y", sa.FLOAT(), nullable=True))
    op.add_column("robots", sa.Column("pose_theta", sa.FLOAT(), nullable=True))
    op.add_column("robots", sa.Column("telemetry_json", sa.JSON(), nullable=True))

    # ------------------------------------------------------------------
    # Destinations: route slots belong to a robot, not necessarily a map
    # ------------------------------------------------------------------
    op.alter_column(
        "destinations",
        "map_id",
        existing_type=sa.CHAR(length=36),
        nullable=True,
    )
    op.add_column("destinations", sa.Column("robot_id", sa.CHAR(length=36), nullable=True))
    op.add_column("destinations", sa.Column("route_slot", sa.Integer(), nullable=True))
    op.add_column("destinations", sa.Column("route_steps", sa.Integer(), nullable=True))
    op.add_column(
        "destinations", sa.Column("route_checkpoints", sa.Integer(), nullable=True)
    )
    op.add_column("destinations", sa.Column("route_room", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_destinations_robot_id",
        "destinations",
        "robots",
        ["robot_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_destinations_robot_id", "destinations", ["robot_id"])
    op.create_index(
        "ix_destinations_route_slot", "destinations", ["robot_id", "route_slot"]
    )

    # ------------------------------------------------------------------
    # Deliveries: recipient binding + loading confirmation
    # ------------------------------------------------------------------
    op.add_column("deliveries", sa.Column("recipient_id", sa.CHAR(length=36), nullable=True))
    op.add_column(
        "deliveries", sa.Column("source_destination_id", sa.CHAR(length=36), nullable=True)
    )
    op.add_column(
        "deliveries",
        sa.Column("loading_confirmed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "deliveries",
        sa.Column(
            "physical_execution_confirmed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "deliveries",
        sa.Column(
            "cancellation_requested",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "deliveries", sa.Column("verification_method", sa.String(length=50), nullable=True)
    )
    op.add_column(
        "deliveries",
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_deliveries_recipient_id",
        "deliveries",
        "users",
        ["recipient_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_deliveries_recipient_id", "deliveries", ["recipient_id"])
    op.create_foreign_key(
        "fk_deliveries_source_destination_id",
        "deliveries",
        "destinations",
        ["source_destination_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_deliveries_source_destination_id",
        "deliveries",
        ["source_destination_id"],
    )

    # ------------------------------------------------------------------
    # Groups
    # ------------------------------------------------------------------
    op.create_table(
        "groups",
        sa.Column("id", sa.CHAR(length=36), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("created_by", sa.CHAR(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_table(
        "group_memberships",
        sa.Column("group_id", sa.CHAR(length=36), nullable=False),
        sa.Column("user_id", sa.CHAR(length=36), nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("group_id", "user_id"),
    )
    op.create_index("ix_group_memberships_user", "group_memberships", ["user_id"])
    op.create_table(
        "group_robot_access",
        sa.Column("group_id", sa.CHAR(length=36), nullable=False),
        sa.Column("robot_id", sa.CHAR(length=36), nullable=False),
        sa.Column("granted_by", sa.CHAR(length=36), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["robot_id"], ["robots.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["granted_by"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("group_id", "robot_id"),
    )
    op.create_index("ix_group_robot_access_robot", "group_robot_access", ["robot_id"])


def downgrade() -> None:
    op.drop_index("ix_group_robot_access_robot", table_name="group_robot_access")
    op.drop_table("group_robot_access")
    op.drop_index("ix_group_memberships_user", table_name="group_memberships")
    op.drop_table("group_memberships")
    op.drop_table("groups")

    op.drop_index("ix_deliveries_recipient_id", table_name="deliveries")
    op.drop_constraint("fk_deliveries_recipient_id", "deliveries", type_="foreignkey")
    op.drop_index("ix_deliveries_source_destination_id", table_name="deliveries")
    op.drop_constraint(
        "fk_deliveries_source_destination_id", "deliveries", type_="foreignkey"
    )
    op.drop_column("deliveries", "started_at")
    op.drop_column("deliveries", "verification_method")
    op.drop_column("deliveries", "cancellation_requested")
    op.drop_column("deliveries", "physical_execution_confirmed")
    op.drop_column("deliveries", "loading_confirmed_at")
    op.drop_column("deliveries", "source_destination_id")
    op.drop_column("deliveries", "recipient_id")

    op.drop_index("ix_destinations_route_slot", table_name="destinations")
    op.drop_index("ix_destinations_robot_id", table_name="destinations")
    op.drop_constraint("fk_destinations_robot_id", "destinations", type_="foreignkey")
    op.drop_column("destinations", "route_room")
    op.drop_column("destinations", "route_checkpoints")
    op.drop_column("destinations", "route_steps")
    op.drop_column("destinations", "route_slot")
    op.drop_column("destinations", "robot_id")
    op.alter_column(
        "destinations",
        "map_id",
        existing_type=sa.CHAR(length=36),
        nullable=False,
    )

    op.drop_column("robots", "telemetry_json")
    op.drop_column("robots", "pose_theta")
    op.drop_column("robots", "pose_y")
    op.drop_column("robots", "pose_x")
    op.drop_column("robots", "api_password")
    op.drop_column("robots", "api_user")
    op.drop_column("robots", "base_url")
    op.drop_column("robots", "platform")
