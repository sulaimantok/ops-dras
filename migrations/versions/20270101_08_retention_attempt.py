"""Track whether a retention deletion may have reached Cinder."""
from alembic import op
import sqlalchemy as sa

revision = "20270101_08"
down_revision = "20270101_07"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("retention_deletions", sa.Column("attempted_at", sa.DateTime()))
    op.execute("UPDATE retention_deletions SET attempted_at = requested_at WHERE deleted_at IS NULL")


def downgrade():
    with op.batch_alter_table("retention_deletions") as batch:
        batch.drop_column("attempted_at")
