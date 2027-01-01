"""Track worker ownership and fence restore submission."""
from alembic import op
import sqlalchemy as sa

revision = "20270101_06"
down_revision = "20261224_05"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("claim_token", sa.String(32), nullable=True))
        batch.add_column(sa.Column(
            "restore_submission_started", sa.Boolean(), nullable=False, server_default=sa.false(),
        ))
    # The old worker could lose the response after sending the restore POST.
    op.execute(sa.text("""
        UPDATE tasks SET restore_submission_started = true
        WHERE task_type = 'restore' AND status IN ('queued', 'running')
          AND restore_requested_at IS NULL
          AND (attempts > 0 OR status = 'running' OR stage IN ('restoring', 'waiting_restore'))
    """))

    op.execute(sa.text("""
        UPDATE tasks
        SET restore_submission_started = true, status = 'failed', stage = 'unverified',
            message = RTRIM('OpenStack may have received this restore request. Check OpenStack before retrying. '
                            || COALESCE(message, ''))
        WHERE task_type = 'restore' AND idempotency_key IS NOT NULL AND restore_requested_at IS NULL
          AND (
              (status = 'cancelled' AND attempts > 0)
              OR (status = 'failed' AND stage != 'unverified' AND (
                  attempts > 1
                  OR (stage = 'failed' AND error_code IN (
                      'cinder_network', 'cinder_http', 'invalid_json', 'restore_missing_volume', 'unexpected_error'
                  ))
              ))
          )
    """))


def downgrade():
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("restore_submission_started")
        batch.drop_column("claim_token")
