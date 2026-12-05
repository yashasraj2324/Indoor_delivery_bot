"""Route maps with several stops, and the ArUco arrival check.

One recorded route can pass several marker rooms. Each room is a stop = one destination of the route
map. route_maps keeps the polyline and the checkpoints so the app can draw a floor plan.
"""
from alembic import op
import sqlalchemy as sa

revision = "d4a7c2f19b63"
down_revision = "b7f1c2d3e4a5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "route_maps",
        sa.Column("id", sa.CHAR(36), primary_key=True),
        sa.Column("robot_id", sa.CHAR(36), sa.ForeignKey("robots.id", ondelete="CASCADE"), nullable=False),
        sa.Column("route_slot", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("steps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("path_json", sa.JSON(), nullable=True),
        sa.Column("checkpoints_json", sa.JSON(), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("robot_id", "route_slot", name="uq_route_maps_robot_slot"),
    )

    op.add_column("destinations", sa.Column("route_map_id", sa.CHAR(36), nullable=True))
    op.add_column("destinations", sa.Column("stop_room", sa.Integer(), nullable=True))
    op.add_column("destinations", sa.Column("stop_order", sa.Integer(), nullable=True))
    op.add_column("destinations", sa.Column("marker_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_destinations_route_map_id", "destinations", "route_maps", ["route_map_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index("ix_destinations_route_map_id", "destinations", ["route_map_id"])
    op.create_unique_constraint(
        "uq_destinations_route_map_room", "destinations", ["route_map_id", "stop_room"]
    )

    op.add_column("deliveries", sa.Column("marker_check", sa.String(16), nullable=True))
    op.add_column("deliveries", sa.Column("marker_checked_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("deliveries", "marker_checked_at")
    op.drop_column("deliveries", "marker_check")

    # MySQL needs the foreign key dropped before the index and unique constraint it uses.
    op.drop_constraint("fk_destinations_route_map_id", "destinations", type_="foreignkey")
    op.drop_constraint("uq_destinations_route_map_room", "destinations", type_="unique")
    op.drop_index("ix_destinations_route_map_id", table_name="destinations")
    op.drop_column("destinations", "marker_id")
    op.drop_column("destinations", "stop_order")
    op.drop_column("destinations", "stop_room")
    op.drop_column("destinations", "route_map_id")

    op.drop_table("route_maps")
