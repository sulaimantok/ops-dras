"""Database schema shared by the application and Alembic migrations."""
from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer,
    LargeBinary, MetaData, String, Table, Text, UniqueConstraint, false, func,
)

metadata = MetaData()

users = Table(
    "users", metadata,
    Column("id", Integer, primary_key=True),
    Column("username", String(255), nullable=False, unique=True),
    Column("password_hash", Text, nullable=False),
    Column("role", String(32), nullable=False, server_default="admin"),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("display_name", String(80)),
    Column("avatar_color", String(16)),
    Column("avatar_blob", LargeBinary),
    Column("avatar_mime", String(32)),
    Column("avatar_updated_at", DateTime),
    Column("preferences_json", Text),
    Column("session_version", Integer, nullable=False, server_default="1"),
    Column("last_login_at", DateTime),
)

clusters = Table(
    "clusters", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(120), nullable=False),
    Column("auth_url", Text, nullable=False, server_default=""),
    Column("auth_method", String(32), nullable=False, server_default="password"),
    Column("username", String(255), nullable=False, server_default=""),
    Column("password", Text, nullable=False, server_default=""),
    Column("app_cred_id", String(255), nullable=False, server_default=""),
    Column("app_cred_secret", Text, nullable=False, server_default=""),
    Column("project_name", String(255), nullable=False, server_default=""),
    Column("project_id", String(255), nullable=False, server_default=""),
    Column("user_domain", String(255), nullable=False, server_default="Default"),
    Column("project_domain", String(255), nullable=False, server_default="Default"),
    Column("region", String(255), nullable=False, server_default="RegionOne"),
    Column("verify_ssl", Boolean, nullable=False, server_default="true"),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("updated_at", DateTime, nullable=False, server_default=func.now()),
)

retention_policies = Table(
    "retention_policies", metadata,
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

backup_schedules = Table(
    "backup_schedules", metadata,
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
    Index("ix_schedules_due", "enabled", "next_run_at"),
)

tasks = Table(
    "tasks", metadata,
    Column("id", Integer, primary_key=True),
    Column("task_type", String(32), nullable=False),
    Column("volume_id", String(255)),
    Column("volume_name", String(255)),
    Column("source_backup_id", String(255)),
    Column("backup_mode", String(32), nullable=False, server_default="full"),
    Column("is_incremental", Boolean),
    Column("parent_backup_id", String(255)),
    Column("dest_backup_id", String(255)),
    Column("dest_volume_id", String(255)),
    Column("dest_volume_name", String(255)),
    Column("restore_submission_started", Boolean, nullable=False, server_default="false"),
    Column("restore_requested_at", DateTime),
    Column("source_cluster_id", Integer, ForeignKey("clusters.id", ondelete="SET NULL")),
    Column("dest_cluster_id", Integer, ForeignKey("clusters.id", ondelete="SET NULL")),
    Column("status", String(32), nullable=False, server_default="pending"),
    Column("stage", String(32), nullable=False, server_default="queued"),
    Column("message", Text),
    Column("error_code", String(64)),
    Column("error_detail", Text),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("claim_token", String(32)),
    Column("max_attempts", Integer, nullable=False, server_default="3"),
    Column("available_at", DateTime, nullable=False, server_default=func.now()),
    Column("started_at", DateTime),
    Column("finished_at", DateTime),
    Column("idempotency_key", String(255), unique=True),
    Column("schedule_id", Integer, ForeignKey("backup_schedules.id", name="fk_tasks_schedule")),
    Column("scheduled_for_utc", DateTime),
    Column("created_by", String(255)),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
    Column("updated_at", DateTime, nullable=False, server_default=func.now()),
    UniqueConstraint("schedule_id", "volume_id", "scheduled_for_utc", name="uq_tasks_schedule_slot"),
    Index("ix_tasks_queue", "status", "available_at"),
)

retention_deletions = Table(
    "retention_deletions", metadata,
    Column("cluster_id", Integer, ForeignKey("clusters.id", ondelete="CASCADE"), primary_key=True),
    Column("backup_id", String(255), primary_key=True),
    Column("task_id", Integer, ForeignKey("tasks.id"), nullable=False, unique=True),
    Column("requested_at", DateTime, nullable=False, server_default=func.now()),
    Column("attempted_at", DateTime),
    Column("deleted_at", DateTime),
    Column("origin", String(16), nullable=False, server_default="retention"),
    Column("actor", String(255), nullable=False, server_default="retention"),
    Column("cinder_endpoint", Text),
    Column("project_id", String(255)),
    CheckConstraint("origin IN ('retention', 'manual')", name="ck_deletion_origin"),
)

notification_channels = Table(
    "notification_channels", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(120), nullable=False, unique=True),
    Column("kind", String(16), nullable=False),
    Column("encrypted_config", Text, nullable=False),
    Column("enabled", Boolean, nullable=False, server_default=false()),
    CheckConstraint("kind IN ('webhook', 'slack', 'email')", name="ck_notification_kind"),
)

notification_deliveries = Table(
    "notification_deliveries", metadata,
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
    Index("ix_notifications_due", "status", "available_at"),
)

audit_logs = Table(
    "audit_logs", metadata,
    Column("id", Integer, primary_key=True),
    Column("actor", String(255), nullable=False),
    Column("action", String(64), nullable=False),
    Column("resource_type", String(64), nullable=False),
    Column("resource_id", String(255)),
    Column("details", Text),
    Column("ip_address", String(64)),
    Column("created_at", DateTime, nullable=False, server_default=func.now()),
)
