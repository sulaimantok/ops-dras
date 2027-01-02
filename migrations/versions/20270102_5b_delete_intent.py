"""Record origin, actor, and verified Cinder scope of deletion intents.

Completed manual intents lose origin, actor, and scope attribution if downgraded
to 20270102_4b_user_account_center. Downgrading while any manual intent is still
pending is refused. Stop writers (web app and policy-worker) before downgrade.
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
        batch.add_column(sa.Column("cinder_endpoint", sa.Text()))
        batch.add_column(sa.Column("project_id", sa.String(255)))
        batch.create_check_constraint("ck_deletion_origin", "origin IN ('retention', 'manual')")


def downgrade():
    bind = op.get_bind()
    pending_manual = bind.execute(sa.text(
        "SELECT 1 FROM retention_deletions WHERE origin = 'manual' AND deleted_at IS NULL LIMIT 1"
    )).first()
    if pending_manual is not None:
        raise RuntimeError(
            "Cannot downgrade 20270102_5b_delete_intent while pending manual deletion intents exist. "
            "Reconcile pending manual intents with writers stopped first."
        )
    with op.batch_alter_table("retention_deletions") as batch:
        batch.drop_constraint("ck_deletion_origin", type_="check")
        batch.drop_column("project_id")
        batch.drop_column("cinder_endpoint")
        batch.drop_column("actor")
        batch.drop_column("origin")
