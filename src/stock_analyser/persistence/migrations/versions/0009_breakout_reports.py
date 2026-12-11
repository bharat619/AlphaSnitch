"""Immutable Phase 2 breakout reports and replay inputs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "breakout_reports",
        sa.Column("report_id", sa.String(64), primary_key=True),
        sa.Column("previous_report_id", sa.String(64), sa.ForeignKey("breakout_reports.report_id")),
        sa.Column("payload", JSONB, nullable=False),
    )


def downgrade():
    op.drop_table("breakout_reports")
