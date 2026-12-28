"""Index pre-open assessments by their actual observation time."""

from alembic import op
import sqlalchemy as sa

revision = "20261228_0026"
down_revision = "20261004_0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pre_open_assessment_runs", sa.Column("analyzed_at", sa.DateTime(timezone=True)))
    # Preserve the original JSON exactly. Legacy naive timestamps are UTC
    # under the application contract. Invalid times abort the transaction.
    op.execute("SET LOCAL TIME ZONE 'UTC'")
    op.execute(
        "UPDATE pre_open_assessment_runs "
        "SET analyzed_at = CAST(assessment_payload ->> 'analyzed_at' AS timestamptz)"
    )
    op.alter_column("pre_open_assessment_runs", "analyzed_at", nullable=False)
    op.create_index(
        "ix_pre_open_timeline", "pre_open_assessment_runs",
        ["external_account_id", "analyzed_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_pre_open_timeline", table_name="pre_open_assessment_runs")
    op.drop_column("pre_open_assessment_runs", "analyzed_at")
