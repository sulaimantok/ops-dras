"""Add restore_requested_at marker to tasks for idempotent restore polling."""
from alembic import op
import sqlalchemy as sa

revision = "20261222_04"
down_revision = "20260731_03"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("restore_requested_at", sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("restore_requested_at")
