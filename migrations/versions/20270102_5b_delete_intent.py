"""Record the origin and actor of Cinder deletion intents."""
from alembic import op
import sqlalchemy as sa

revision = "20270102_5b_delete_intent"
down_revision = "20270101_08"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("retention_deletions") as batch:
        batch.add_column(sa.Column("origin", sa.String(16), nullable=False, server_default="retention"))
        batch.add_column(sa.Column("actor", sa.String(255), nullable=False, server_default="retention"))
        batch.create_check_constraint("ck_deletion_origin", "origin IN ('retention', 'manual')")


def downgrade():
    with op.batch_alter_table("retention_deletions") as batch:
        batch.drop_constraint("ck_deletion_origin", type_="check")
        batch.drop_column("actor")
        batch.drop_column("origin")
