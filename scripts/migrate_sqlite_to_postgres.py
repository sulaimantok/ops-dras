#!/usr/bin/env python3
"""Copy existing ops-dras SQLite data into an already-migrated PostgreSQL DB.

The source database is read-only. Run `alembic upgrade head` against the
target first, then run this script once while ops-dras is stopped.
"""
import argparse
import sys
from pathlib import Path

from sqlalchemy import MetaData, Table, create_engine, inspect, literal, select, text

# Running a file inside scripts/ does not put the repository root on
# sys.path, unlike `python -m ...`.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.schema import clusters, tasks, users


TABLES = (users, clusters, tasks)
POLICY_TABLES = {
    "backup_schedules", "retention_policies", "retention_deletions", "notification_channels", "notification_deliveries",
}


def _source_rows(source, table):
    source_table = Table(table.name, MetaData(), autoload_with=source)
    rows = [dict(row) for row in source.execute(select(source_table)).mappings()]
    if table is tasks and "restore_submission_started" not in source_table.c:
        for row in rows:
            _classify_legacy_task(row)
    if table is tasks:
        # Policy ownership cannot be carried without the schedule and its history.
        for row in rows:
            row.pop("schedule_id", None)
            row.pop("scheduled_for_utc", None)
    return rows


def _classify_legacy_task(row):
    row["restore_submission_started"] = False
    if row["task_type"] != "restore" or row.get("restore_requested_at") is not None:
        return

    status, stage = row["status"], row.get("stage")
    attempts = row.get("attempts") or 0
    if status in {"queued", "running"}:
        row["restore_submission_started"] = (
            attempts > 0 or status == "running" or stage in {"restoring", "waiting_restore"}
        )
        return
    if row.get("idempotency_key") is None:
        return

    ambiguous_error = stage == "failed" and row.get("error_code") in {
        "cinder_network", "cinder_http", "invalid_json", "restore_missing_volume", "unexpected_error",
    }
    if (status == "cancelled" and attempts > 0) or (
        status == "failed" and stage != "unverified" and (attempts > 1 or ambiguous_error)
    ):
        row["restore_submission_started"] = True
        row["status"] = "failed"
        row["stage"] = "unverified"
        row["message"] = (
            "OpenStack may have received this restore request. Check OpenStack before retrying. "
            + (row.get("message") or "")
        ).rstrip(" ")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="SQLite source URL, e.g. sqlite:////path/ops-dras.sqlite3")
    parser.add_argument("--target", required=True, help="PostgreSQL target DATABASE_URL")
    args = parser.parse_args()

    source_engine = create_engine(args.source)
    target_engine = create_engine(args.target, pool_pre_ping=True)
    source_tables = set(inspect(source_engine).get_table_names())
    target_tables = set(inspect(target_engine).get_table_names())
    required = {table.name for table in TABLES}
    if not required.issubset(source_tables):
        sys.exit(f"Source is missing tables: {', '.join(sorted(required - source_tables))}")
    if not required.issubset(target_tables):
        sys.exit("Target schema is missing. Run `alembic upgrade head` first.")

    with target_engine.begin() as target:
        if any(target.execute(select(table.c.id).limit(1)).first() for table in TABLES):
            sys.exit("Target database is not empty; refusing to merge data.")
        with source_engine.connect() as source:
            populated_policies = any(
                source.scalar(select(literal(1)).select_from(Table(name, MetaData(), autoload_with=source)).limit(1))
                is not None
                for name in sorted(source_tables & POLICY_TABLES)
            )
            if populated_policies:
                sys.exit("SQLite contains backup policy records. Export and reconcile them before migrating.")
            if source_tables & POLICY_TABLES:
                print("Backup policy tables are not copied. Recreate policies on PostgreSQL.", file=sys.stderr)
            for table in TABLES:
                rows = _source_rows(source, table)
                if rows:
                    target.execute(table.insert(), rows)
                print(f"Copied {len(rows)} row(s) to {table.name}")
        if target.dialect.name == "postgresql":
            for table in TABLES:
                target.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{table.name}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {table.name}), 1), true)"
                ))
    print("Migration complete. Keep the SQLite file as a rollback backup until validation is complete.")


if __name__ == "__main__":
    main()
