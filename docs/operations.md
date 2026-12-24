# Operations and Protection

## UI responsibilities

```text
Volumes     Cinder inventory and native quick backup action
Protection Create backups and restore verified recovery points
Tasks       Queue progress, results, errors, cancellation, and history
```

Protection supports Full, Incremental, and Automatic backup modes. Search
(with literal `%` and `_`), source-cluster filtering, and pagination run in
the database across all succeeded backup tasks. Only the recovery points shown
on the current page are checked against `GET /backups/{backup_id}` in source
Cinder, bounded per cluster by `RECOVERY_CHECK_TIMEOUT` (default `5` seconds)
across connect, read, and authentication with no retries or re-auth on the same
request. If a cluster cannot be reached, its remaining points on that page are
marked `Not checked` with one warning naming the failed cluster; those points
remain restorable with an unverified notice, while healthy clusters are still
checked. Backups returning `404` (`Not found`) or a status other than
`available` remain visible in the list without a Restore button so totals and
page numbers stay accurate.

## Volume inventory

The Volumes page provides the native Cinder inventory and a quick backup action
for each volume. Operators select a source cluster, review volume state and
bootability, then choose a backup mode.

![Cinder volume inventory with backup mode selection and backup actions](images/volumes.png)

## Protection workspace

The Protection page is the primary workspace for creating backups and
restoring verified recovery points. Backup creation and recovery are presented
as separate full-width operations so large inventories remain readable.

![Protection workspace with create backup and restore volume sections](images/protections.png)

## Backup and restore details

Detailed Mermaid flows and the incremental backup behavior are documented in
the sections below. Cross-cluster restore transfers backup metadata, not
backup payload data; source and destination Cinder services must access a
compatible/shared backup backend.

### Backup flow

```mermaid
flowchart TD
    start[Select volume] --> validate[Validate cluster and mode]
    validate --> queue[Enqueue PostgreSQL task]
    queue --> claim[Worker claims task]
    claim --> mode{Backup mode}
    mode -->|Full| full[Create full backup]
    mode -->|Incremental or Automatic| lookup[Find available parent]
    lookup --> found{Parent found?}
    found -->|Yes| incremental[Create incremental backup]
    found -->|No, Automatic| full
    found -->|No, Incremental| fail[Fail task]
    full --> poll[Poll Cinder status]
    incremental --> poll
    poll --> result[Record result and audit event]
```

### Restore flow

```mermaid
flowchart TD
    select[Select recovery point] --> verify[Verify against source Cinder]
    verify --> destination[Choose destination]
    destination --> queue[Enqueue PostgreSQL task]
    queue --> claim[Worker claims task]
    claim --> resumed{restore_requested_at set?}
    resumed -->|Yes| poll[Poll volume and backup status<br/>waiting_restore]
    resumed -->|No| same{Same cluster?}
    same -->|Yes| direct[POST restore directly]
    same -->|No| destbkp{dest_backup_id set?}
    destbkp -->|No| export[Export source record]
    export --> import[Import destination record]
    import --> restore[POST restore destination backup]
    destbkp -->|Yes| restore
    direct -->|Transient error before accepted| pre_retry[Retry task with backoff<br/>consumes TASK_MAX_ATTEMPTS]
    restore -->|Transient error before accepted| pre_retry
    pre_retry --> queue
    direct --> persist[Persist dest_volume_id and<br/>restore_requested_at]
    restore --> persist
    persist --> poll
    poll -->|Retryable poll error<br/>within RESTORE_POLL_TIMEOUT| poll_backoff[Wait with backoff<br/>does not consume attempts]
    poll_backoff --> poll
    poll --> outcome{Final status}
    outcome -->|Volume and backup available| succeed[Mark succeeded and log<br/>restore.succeeded]
    outcome -->|Volume in-use, backup missing, ambiguous,<br/>non-retryable API error, or timeout| unverified[Mark status=failed, stage=unverified<br/>log task.unverified for operator check]
    outcome -->|Explicit Cinder failure status| fail[Mark failed and log<br/>task.failed]
```

Before Cinder accepts a restore request (`restore_requested_at` is still null),
transient failures during export, import, or `POST /backups/{id}/restore` use
the normal task retry queue and count toward `TASK_MAX_ATTEMPTS`. If the
database or connection fails in the gap after Cinder returns HTTP 202 and
before `restore_requested_at` is saved, the task may end as `failed`, or worker
restart recovery may re-send `POST /backups/{id}/restore`; operators must
inspect OpenStack before retrying. After Cinder accepts the request and
`restore_requested_at` is saved, the worker stores `dest_volume_id`, clears any
prior `error_code`/`error_detail`, moves the task to `waiting_restore`, and
polls both the destination volume and backup until Cinder finishes.

`RESTORE_POLL_TIMEOUT` (default `7200` seconds) is measured from
`restore_requested_at`, including any time spent while the worker is down. On
resume near or past that deadline, the worker still grants a minimum grace
window of `OPENSTACK_TIMEOUT + 3 * BACKUP_POLL_INTERVAL` (capped by
`RESTORE_POLL_TIMEOUT`) so a single HTTP timeout or temporary error immediately
after restart does not prematurely time out. During polling, retryable API
errors, non-JSON responses, and empty catalogs are retried inside the polling
loop with capped exponential backoff and do not consume `TASK_MAX_ATTEMPTS`.
HTTP `401` errors trigger re-authentication up to `5` consecutive times
(`MAX_CONSECUTIVE_401_ERRORS = 5`); after the fifth consecutive `401`, polling
stops as `stage=unverified` (`error_code=restore_auth_failed`, audit
`task.unverified`). Any successful poll cycle (`get_volume` + `get_backup`)
resets the consecutive `401` counter to `0`. Database errors while writing
progress messages are logged and ignored so polling continues; `succeeded` and
`restore.succeeded` are committed atomically with retries, and persistent DB
errors re-queue monitoring without consuming `attempts` or overwriting an
already `succeeded` task. If requeueing itself fails due to a DB error, the
worker raises so startup recovery (`recover_interrupted_tasks`) requeues the
task on restart.

Once `restore_requested_at` is set, the task can no longer be cancelled.
Duplicate restore tasks are blocked only while the existing task is active
(`queued` or `running`); once it ends as `stage=unverified` (`status=failed`),
a new restore task is allowed again, so operators must check OpenStack before
starting another restore. For tasks whose `restore_requested_at` marker has
already been persisted, only an explicit Cinder failure status
(`error_restoring`, `error`, `error_deleting`, `deleting` on volume or `error`
on backup) records `stage=failed` and `task.failed`. Uncertain outcomes
(`restore_timeout`, `restore_auth_failed`, `restore_volume_in_use`,
`restore_status_ambiguous`, `restore_backup_missing` when backup is
`404`/`deleting`/`deleted` while volume is `available`, or non-retryable
post-POST API errors) end with `stage=unverified`, `status=failed`, audit
`task.unverified`, and a message stating that the restore request was already
accepted so the operator should check OpenStack.

### Restore worker operational limits

- Only a single worker instance is supported; running multiple workers is unsafe
  because startup recovery requeues all `running` tasks globally without
  leases or heartbeats.
- Because the single worker handles one task at a time, a long restore holds
  the queue for up to `RESTORE_POLL_TIMEOUT` (default 2 hours).
- Before running `alembic downgrade` below revision `20261222_04`, stop the
  worker and wait for all active restore tasks to finish, because downgrading
  drops the `restore_requested_at` column.

### Protection at scale

- Volume search works by name or ID without a page reload.
- The volume table has bounded scrolling and a sticky header.
- Recovery points support database-backed search by volume name, volume ID, or
  backup ID (treating `%` and `_` literally).
- Recovery points support source-cluster filtering and pagination across all
  succeeded backups, checking only the current page against source Cinder
  under `RECOVERY_CHECK_TIMEOUT`.
- Restores are started from Protection rather than Tasks; Tasks links directly
  to the backup ID on Protection. Overwriting an existing volume requires
  exact `dest_volume_id` confirmation (`confirm_overwrite_volume_id`), checked
  on the server before contacting OpenStack and recorded in the audit log.

## Task monitoring

The Tasks page separates operation monitoring from resource selection. It
shows task type, route, stage, result, timestamps, backup IDs, error detail,
and permitted actions such as cancellation, linking succeeded backups to
Protection, or deleting non-recovery history entries. Succeeded backup tasks
cannot be deleted from Tasks (in the UI or via direct `POST`) because they
back the recovery-point list in Protection.

![Task monitoring page showing backup and restore task cards](images/tasks.png)

### Incremental backup behavior

- **Full** always requests a full Cinder backup.
- **Incremental** requires an `available` parent backup for the same volume;
  otherwise the task fails with `incremental_parent_missing`.
- **Automatic** uses incremental when a parent exists and falls back to full
  when it does not.

Task metadata includes `backup_mode`, `is_incremental`, and
`parent_backup_id`. Actual support depends on the configured Cinder backend.
