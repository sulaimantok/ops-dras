"""Record the origin and actor of Cinder deletion intents.

Completed manual intents lose origin and actor attribution if downgraded to
20270102_4b_user_account_center. Downgrading while any manual intent is still
pending is refused.
"""
from alembic import op
import sqlalchemy as sa

revision = "20270102_5b_delete_intent"
down_revision = "20270102_4b_user_account_center"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("retention_deletions") as batch:
        batch.add_column(sa.Column("origin", sa.String(16), nullable=False, server_default="retention"))
        batch.add_column(sa.Column("actor", sa.String(255), nullable=False, server_default="retention"))
        batch.create_check_constraint("ck_deletion_origin", "origin IN ('retention', 'manual')")


def downgrade():
    bind = op.get_bind()
    pending_manual = bind.execute(sa.text(
        "SELECT 1 FROM retention_deletions WHERE origin = 'manual' AND deleted_at IS NULL LIMIT 1"
    )).first()
    if pending_manual is not None:
        raise RuntimeError(
            "Cannot downgrade 20270102_5b_delete_intent while pending manual deletion intents exist. "
            "Reconcile or clear pending manual intents first."
        )
    with op.batch_alter_table("retention_deletions") as batch:
        batch.drop_constraint("ck_deletion_origin", type_="check")
        batch.drop_column("actor")
        batch.drop_column("origin")
