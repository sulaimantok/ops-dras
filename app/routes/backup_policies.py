"""Backup schedule, retention policy, and notification channel controls."""
import json
from functools import wraps
from uuid import UUID

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import db
from app.db.schema import audit_logs, backup_schedules, clusters, notification_channels, notification_deliveries
from app.db.schema import retention_policies
from app.security.auth import get_current_user, login_required, roles_required
from app.security.network import get_client_ip
from app.services.backup_safety import lock_cluster_operations, pending_manual_deletion_for_volume
from app.services.backup_scheduler import cron_expression, next_run, utcnow
from app.services.failure_notifications import validate_channel

bp = Blueprint("backup_policies", __name__, url_prefix="/backup-policies")


def _postgres_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if db._engine().dialect.name != "postgresql":
            abort(409, "Backup policies require PostgreSQL.")
        return view(*args, **kwargs)
    return wrapped


def _name(field="name", limit=120):
    value = request.form.get(field, "").strip()
    if not value or len(value) > limit:
        raise ValueError(f"Enter a name of up to {limit} characters")
    return value


def _positive_int(field, maximum):
    raw = request.form.get(field, "").strip()
    if not raw:
        return None
    result = request.form.get(field, type=int)
    if result is None or not 1 <= result <= maximum:
        raise ValueError(f"Enter a whole number from 1 to {maximum}")
    return result


def _audit(conn, action, table, identifier):
    current_user = get_current_user()
    conn.execute(audit_logs.insert().values(
        actor=(current_user["username"] if current_user else None) or "system",
        action=action,
        resource_type=table.name,
        resource_id=str(identifier),
        ip_address=get_client_ip(),
    ))


def _save(table, action, values, identifier=None):
    try:
        with db.db_cursor() as conn:
            if identifier is None:
                identifier = conn.scalar(table.insert().values(**values).returning(table.c.id))
            else:
                result = conn.execute(table.update().where(table.c.id == identifier).values(**values))
                if result.rowcount != 1:
                    abort(404)
            _audit(conn, action, table, identifier)
    except IntegrityError:
        flash("Could not save. Check for a duplicate name or a missing cluster or policy.", "error")
    else:
        flash("Changes saved", "success")
    return redirect(url_for(".index"))


@bp.get("")
@login_required
def index():
    current_user = get_current_user()
    role = current_user["role"] if current_user else None
    can_schedule = role in {"admin", "operator"}
    admin = role == "admin"
    with db.db_cursor() as conn:
        supported = conn.dialect.name == "postgresql"
        schedules = conn.execute(select(backup_schedules, clusters.c.name.label("cluster_name")).outerjoin(
            clusters, clusters.c.id == backup_schedules.c.cluster_id,
        ).order_by(backup_schedules.c.name)).mappings().all()
        policies = conn.execute(select(retention_policies).order_by(retention_policies.c.name)).mappings().all()
        cluster_options = conn.execute(select(clusters.c.id, clusters.c.name).order_by(clusters.c.name)).all()
        channels, deliveries = [], []
        if admin:
            channels = conn.execute(select(
                notification_channels.c.id, notification_channels.c.name, notification_channels.c.kind,
                notification_channels.c.enabled,
            ).order_by(notification_channels.c.name)).mappings().all()
            deliveries = conn.execute(select(
                notification_deliveries.c.task_id, notification_deliveries.c.status, notification_deliveries.c.attempts,
                notification_deliveries.c.last_error, notification_channels.c.name,
            ).join(notification_channels).order_by(notification_deliveries.c.id.desc()).limit(50)).mappings().all()
    return render_template(
        "backup_policies.html", schedules=schedules, policies=policies, cluster_options=cluster_options,
        channels=channels, deliveries=deliveries, can_schedule=can_schedule and supported,
        admin=admin, supported=supported,
        deleting=current_app.config["RETENTION_DELETE_ENABLED"],
    )


def _save_schedule_locked(action, values):
    try:
        with db.db_cursor() as conn:
            lock_cluster_operations(conn, values["cluster_id"])
            identifier = conn.scalar(backup_schedules.insert().values(**values).returning(backup_schedules.c.id))
            _audit(conn, action, backup_schedules, identifier)
    except IntegrityError:
        flash("Could not save. Check for a duplicate name or a missing cluster or policy.", "error")
    else:
        flash("Changes saved", "success")
    return redirect(url_for(".index"))


@bp.post("/schedules")
@roles_required("admin", "operator")
@_postgres_required
def create_schedule():
    try:
        cluster_id = _positive_int("cluster_id", 2**31 - 1)
        if cluster_id is None or db.get_cluster(cluster_id) is None:
            raise ValueError("Choose a source cluster")
        try:
            volume_id = str(UUID(request.form.get("volume_id", "")))
        except ValueError:
            raise ValueError("Enter the OpenStack volume UUID") from None
        cron = cron_expression(request.form.get("cron_utc", ""))
        mode = request.form.get("backup_mode")
        if mode not in {"full", "incremental", "automatic"}:
            raise ValueError("Choose a backup mode")
        values = {
            "name": _name(), "cluster_id": cluster_id, "volume_id": volume_id,
            "volume_name": _name("volume_name", 255), "cron_utc": cron, "backup_mode": mode,
            "next_run_at": next_run(cron, utcnow()),
        }
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for(".index"))
    return _save_schedule_locked("schedule.created", values)


@bp.post("/schedules/<int:identifier>/state")
@roles_required("admin", "operator")
@_postgres_required
def schedule_state(identifier):
    state = request.form.get("enabled")
    if state not in {"0", "1"}:
        abort(400, "Choose a schedule state")
    enabled = state == "1"
    with db.db_cursor() as conn:
        target = conn.execute(select(backup_schedules.c.cluster_id).where(
            backup_schedules.c.id == identifier,
        )).first()
        if target is None:
            abort(404)
        # Take the cluster advisory lock before the schedule row lock to match retention.
        lock_cluster_operations(conn, target.cluster_id)
        schedule = conn.execute(select(backup_schedules).where(
            backup_schedules.c.id == identifier,
        ).with_for_update()).mappings().first()
        if schedule is None:
            abort(404)
        if schedule["cluster_id"] != target.cluster_id:
            abort(409, "Schedule cluster changed during update. Try again.")
        if enabled and schedule["cluster_id"] is None:
            flash("The source cluster is no longer available", "error")
        elif enabled and pending_manual_deletion_for_volume(conn, schedule["cluster_id"], schedule["volume_id"]):
            flash("Wait for pending manual backup deletion on this volume to finish before enabling the schedule", "error")
        elif schedule["enabled"] != enabled:
            values = {"enabled": enabled}
            if enabled:
                values["next_run_at"] = next_run(schedule["cron_utc"], utcnow())
            conn.execute(backup_schedules.update().where(backup_schedules.c.id == identifier).values(**values))
            _audit(conn, "schedule.enabled" if enabled else "schedule.paused", backup_schedules, identifier)
            flash("Schedule enabled" if enabled else "Schedule paused", "success")
    return redirect(url_for(".index"))


@bp.post("/schedules/<int:identifier>/retention")
@roles_required("admin")
@_postgres_required
def schedule_retention(identifier):
    try:
        policy_id = _positive_int("policy_id", 2**31 - 1)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for(".index"))
    try:
        with db.db_cursor() as conn:
            target = conn.execute(select(backup_schedules.c.cluster_id).where(
                backup_schedules.c.id == identifier,
            )).first()
            if target is None:
                abort(404)
            lock_cluster_operations(conn, target.cluster_id)
            schedule = conn.execute(select(backup_schedules).where(
                backup_schedules.c.id == identifier,
            ).with_for_update()).mappings().first()
            if schedule is None:
                abort(404)
            if schedule["cluster_id"] != target.cluster_id:
                abort(409, "Schedule cluster changed during update. Try again.")
            if policy_id is not None and schedule["cluster_id"] is not None and pending_manual_deletion_for_volume(
                conn, schedule["cluster_id"], schedule["volume_id"],
            ):
                flash(
                    "Wait for pending manual backup deletion on this volume to finish before attaching a policy",
                    "error",
                )
                return redirect(url_for(".index"))
            conn.execute(backup_schedules.update().where(backup_schedules.c.id == identifier).values(
                retention_policy_id=policy_id,
            ))
            _audit(conn, "schedule.retention_changed", backup_schedules, identifier)
    except IntegrityError:
        flash("Could not save. Check for a duplicate name or a missing cluster or policy.", "error")
    else:
        flash("Changes saved", "success")
    return redirect(url_for(".index"))


@bp.post("/retention")
@bp.post("/retention/<int:identifier>")
@roles_required("admin")
@_postgres_required
def save_retention(identifier=None):
    try:
        age = _positive_int("max_age_days", 36500)
        copies = _positive_int("max_copies", 100000)
        if age is None and copies is None:
            raise ValueError("Set an age limit, a copy limit, or both")
        values = {"name": _name(), "max_age_days": age, "max_copies": copies}
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for(".index"))
    return _save(retention_policies, "retention.changed", values, identifier)


@bp.post("/channels")
@roles_required("admin")
@_postgres_required
def create_channel():
    try:
        kind = request.form.get("kind", "")
        settings = validate_channel(kind, request.form)
        values = {
            "name": _name(), "kind": kind,
            "encrypted_config": db._credential_cipher(required=True).encrypt(json.dumps(settings)),
        }
    except ValueError:
        flash("Could not save the channel. Check the name, destination and notification settings.", "error")
        return redirect(url_for(".index"))
    return _save(notification_channels, "notification.created", values)


@bp.post("/channels/<int:identifier>/state")
@roles_required("admin")
@_postgres_required
def channel_state(identifier):
    state = request.form.get("enabled")
    if state not in {"0", "1"}:
        abort(400, "Choose a channel state")
    enabled = state == "1"
    with db.db_cursor() as conn:
        result = conn.execute(notification_channels.update().where(
            notification_channels.c.id == identifier,
        ).values(enabled=enabled))
        if result.rowcount != 1:
            abort(404)
        if not enabled:
            conn.execute(notification_deliveries.update().where(
                notification_deliveries.c.channel_id == identifier, notification_deliveries.c.status == "pending",
            ).values(status="cancelled", claim_token=None, last_error="Channel is disabled"))
        _audit(conn, "notification.enabled" if enabled else "notification.disabled", notification_channels, identifier)
    flash("Channel enabled" if enabled else "Channel disabled", "success")
    return redirect(url_for(".index"))
