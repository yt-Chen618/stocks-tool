"""Distinguish a new fill or change in exposure from a metadata-only refresh."""

from alembic import op
import sqlalchemy as sa

revision = "20261228_0028"
down_revision = "20261228_0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("exposure_changed_at", sa.DateTime(timezone=True)))
    # The original update time is the conservative watermark for legacy rows.
    op.execute("UPDATE orders SET exposure_changed_at = updated_at")
    op.alter_column("orders", "exposure_changed_at", nullable=False, server_default=sa.func.now())
    op.create_index(
        "ix_orders_reservation_scope", "orders",
        ["broker_account_id", "execution_mode", "exposure_changed_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_orders_reservation_scope", table_name="orders")
    op.drop_column("orders", "exposure_changed_at")
