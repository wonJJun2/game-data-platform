"""Persist resumable season Discord post references."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "52f04613ae78"
down_revision = "4a7ed118ec33"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("discord_patch_notification_outbox",
                  sa.Column("season_delivery_progress", JSONB(), nullable=True))


def downgrade():
    op.drop_column("discord_patch_notification_outbox", "season_delivery_progress")
