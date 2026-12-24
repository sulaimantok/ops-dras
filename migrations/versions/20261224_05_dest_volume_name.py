"""Add nullable dest_volume_name column to tasks for overwrite display."""
from alembic import op
import sqlalchemy as sa

revision = "20261224_05"
down_revision = "20261222_04"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("dest_volume_name", sa.String(length=255), nullable=True))


def downgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("dest_volume_name")
