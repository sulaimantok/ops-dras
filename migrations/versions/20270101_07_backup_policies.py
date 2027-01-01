"""Persist backup policies, cron slots, retention intents, and notification deliveries."""
from alembic import op
from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer,
    String, Text, UniqueConstraint, false, func,
)

revision = "20270101_07"
down_revision = "20270101_06"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("retention_policies",
        Column("id", Integer, primary_key=True),
        Column("name", String(120), nullable=False, unique=True),
        Column("max_age_days", Integer),
        Column("max_copies", Integer),
        CheckConstraint(
            "(max_age_days IS NOT NULL OR max_copies IS NOT NULL) AND "
            "(max_age_days IS NULL OR max_age_days > 0) AND (max_copies IS NULL OR max_copies > 0)",
            name="ck_retention_limits",
        ),
    )
    op.create_table("backup_schedules",
        Column("id", Integer, primary_key=True),
        Column("name", String(120), nullable=False, unique=True),
        Column("cluster_id", Integer, ForeignKey("clusters.id", ondelete="SET NULL")),
        Column("volume_id", String(255), nullable=False),
        Column("volume_name", String(255), nullable=False),
        Column("cron_utc", String(120), nullable=False),
        Column("backup_mode", String(32), nullable=False),
        Column("enabled", Boolean, nullable=False, server_default=false()),
        Column("next_run_at", DateTime, nullable=False),
        Column("retention_policy_id", Integer, ForeignKey("retention_policies.id")),
        CheckConstraint("backup_mode IN ('full', 'incremental', 'automatic')", name="ck_schedule_mode"),
    )
    op.create_index("ix_schedules_due", "backup_schedules", ["enabled", "next_run_at"])
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(Column("schedule_id", Integer))
        batch.add_column(Column("scheduled_for_utc", DateTime))
        batch.create_foreign_key("fk_tasks_schedule", "backup_schedules", ["schedule_id"], ["id"])
        batch.create_unique_constraint("uq_tasks_schedule_slot", ["schedule_id", "volume_id", "scheduled_for_utc"])
    op.create_table("retention_deletions",
        Column("cluster_id", Integer, ForeignKey("clusters.id", ondelete="CASCADE"), primary_key=True),
        Column("backup_id", String(255), primary_key=True),
        Column("task_id", Integer, ForeignKey("tasks.id"), nullable=False, unique=True),
        Column("requested_at", DateTime, nullable=False, server_default=func.now()),
        Column("deleted_at", DateTime),
    )
    op.create_table("notification_channels",
        Column("id", Integer, primary_key=True),
        Column("name", String(120), nullable=False, unique=True),
        Column("kind", String(16), nullable=False),
        Column("encrypted_config", Text, nullable=False),
        Column("enabled", Boolean, nullable=False, server_default=false()),
        CheckConstraint("kind IN ('webhook', 'slack', 'email')", name="ck_notification_kind"),
    )
    op.create_table("notification_deliveries",
        Column("id", Integer, primary_key=True),
        Column("task_id", Integer, nullable=False),
        Column("channel_id", Integer, ForeignKey("notification_channels.id"), nullable=False),
        Column("payload", Text, nullable=False),
        Column("status", String(16), nullable=False, server_default="pending"),
        Column("attempts", Integer, nullable=False, server_default="0"),
        Column("available_at", DateTime, nullable=False, server_default=func.now()),
        Column("claim_token", String(32)),
        Column("last_error", String(120)),
        Column("sent_at", DateTime),
        UniqueConstraint("task_id", "channel_id", name="uq_notification_task_channel"),
    )
    op.create_index("ix_notifications_due", "notification_deliveries", ["status", "available_at"])


def downgrade():
    op.drop_table("notification_deliveries")
    op.drop_table("notification_channels")
    op.drop_table("retention_deletions")
    with op.batch_alter_table("tasks") as batch:
        batch.drop_constraint("uq_tasks_schedule_slot", type_="unique")
        batch.drop_constraint("fk_tasks_schedule", type_="foreignkey")
        batch.drop_column("scheduled_for_utc")
        batch.drop_column("schedule_id")
    op.drop_table("backup_schedules")
    op.drop_table("retention_policies")
