"""Index completed recording history lookups by end time.

Revision ID: 20261228_recording_history
Revises: 20261116_eventsub
"""

from alembic import op

revision = "20261228_recording_history"
down_revision = "20261116_eventsub"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_recordings_status_end_time",
        "recordings",
        ["status", "end_time"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_recordings_status_end_time", table_name="recordings")
