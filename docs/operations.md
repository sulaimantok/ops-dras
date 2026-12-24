# Operations and Protection

## UI responsibilities

```text
Volumes     Cinder inventory and native quick backup action
Protection  Create backups and restore recovery points
Tasks       Queue progress, results, errors, cancellation, and history
```

Protection uses two URL-backed tabs (`?tab=restore` and `?tab=backup`) that work
without JavaScript. Both Protection and Volumes default to the `Automatic`
backup mode, and timestamps across the UI render in UTC via the shared `fmt_utc`
filter (`DD Mon HH:MM UTC` for the current UTC year, or `DD Mon YYYY HH:MM UTC`
for other years). Search (with literal `%` and `_`), source-cluster filtering,
and pagination run in the database across all succeeded backup tasks. Only the
recovery points shown on the current page are checked against
`GET /backups/{backup_id}` in source Cinder, bounded per cluster by
`RECOVERY_CHECK_TIMEOUT` (default `5` seconds) across connect, read, and
authentication with no retries or re-auth on the same request. If a cluster
fails verification, its remaining points on that page are marked `Not checked`
with one warning showing the actual failure reason (authentication rejected,
temporary Cinder error, or cluster unreachable) and a `Check again` link; those
points remain restorable with an unverified notice, while healthy clusters are
still checked. Backups returning `404` (`Not found`) or a status other than
`available` remain visible in the list without a restore action so totals and
page numbers stay accurate.

Interactive volume lists (the Back up tab and `GET /api/clusters/<id>/volumes`)
use `VOLUME_LIST_TIMEOUT` (default `12` seconds) with Keystone authentication
capped by `min(RECOVERY_CHECK_TIMEOUT, VOLUME_LIST_TIMEOUT)` and no automatic
`401` retry. Unreachable clusters fail within the connect/auth budget (2 seconds
connect, 5 seconds auth), while healthy large clusters keep the remaining budget
to stream `/volumes/detail`. On failure, Protection shows a plain error message,
collapsible technical details, and a `Try again` control instead of leaving an
empty picker. Late responses for a previously selected cluster are ignored.

## Operations dashboard

The dashboard summarizes registered clusters, active tasks, successful and
failed operations, and recent backup/restore activity.

![ops-dras operations dashboard showing cluster and task summaries](images/dashboard.png)

## Volume inventory

The Volumes page provides the native Cinder inventory and a quick backup action
for each volume. Operators select a source cluster, review volume state and
bootability, then choose a backup mode.

![Cinder volume inventory with backup mode selection and backup actions](images/volumes.png)

## Protection workspace

The Protection page is the primary workspace for creating backups and
restoring recovery points. The Restore tab shows the recovery points next to a
Restore plan panel, and the Back up tab lists the volumes of one cluster.

![Protection page on the Restore tab: a list of recovery points and a Restore plan that overwrites the db-standby volume after its name is typed](images/protections.png)

## Backup and restore details

Flow diagrams and the incremental backup behavior are documented in
the sections below. Cross-cluster restore transfers backup metadata, not
backup payload data; source and destination Cinder services must access a
compatible/shared backup backend.

### Backup flow

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/backup-flow-dark.svg">
  <img src="diagrams/backup-flow-light.svg" alt="Backup flow: the operator selects a volume, with Automatic as the default mode, ops-dras validates and queues the task, and the worker claims it. Full mode creates a full backup. Incremental and Automatic look for an available parent: if there is one, an incremental backup is created; if not, Automatic creates a full backup and Incremental fails. The worker then polls Cinder and records the result.">
</picture>

### Restore flow

The restore runs in two parts. The first ends when Cinder accepts the restore
request. The second watches Cinder until the result is known.

#### Part 1: request the restore

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/restore-request-dark.svg">
  <img src="diagrams/restore-request-light.svg" alt="Restore request: the operator picks a recovery point in Protection, ops-dras checks it in the source Cinder, and the operator chooses a destination cluster and target_mode. A new volume goes straight to the queue. For an existing volume, the operator types its name, and ops-dras checks that the ID is confirmed and the volume is available and large enough. If not, the request is rejected and the operator returns to Protection. The worker then claims the queued task. If restore_requested_at is already set, the worker goes straight to monitoring. Otherwise it restores the source backup directly on the same cluster, or exports and imports the backup record first for another cluster unless dest_backup_id is already set. A temporary error before Cinder accepts goes back to the queue and uses an attempt. After acceptance, restore_requested_at and dest_volume_id are saved and monitoring starts.">
</picture>

#### Part 2: monitor until finished

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/restore-monitoring-dark.svg">
  <img src="diagrams/restore-monitoring-light.svg" alt="Restore monitoring: the worker polls the destination volume and backup in stage waiting_restore. It waits and polls again while Cinder is still restoring, and waits with backoff after a temporary error without using an attempt. The task ends as succeeded when volume and backup are both available, as Result unknown (stage=unverified) when the result is unclear, or as failed when Cinder reports an explicit failure. When the result is unknown, the operator checks OpenStack before retrying.">
</picture>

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

- The Protection Restore tab pairs the recovery-point list with a Restore plan
  panel. Nothing is auto-selected: until the operator selects a recovery point,
  the panel shows guidance only (with no form or submit button) and stays below
  the list on narrow screens. If `?select=` references a missing or unavailable
  backup, Protection states that clearly instead of falling back to another
  row.
- When more than one cluster is configured, the destination cluster starts
  unselected. Existing destination volumes also start unselected (`Select a
  volume`), and the overwrite warning box appears only after a volume is
  chosen (with and without JavaScript). Selecting a different recovery point or
  destination cluster resets the target back to `A new volume` and clears any
  overwrite confirmation.
- On `POST /backups/<id>/restore`, mismatched `target_mode` combinations (`new`
  with a `dest_volume_id`, or `existing` without a `dest_volume_id`) are
  rejected before contacting OpenStack. Requests that omit `target_mode` keep
  existing behavior. All restore rejections redirect back to Protection with
  both `recovery_q` (the source backup ID) and `select` so the same recovery
  point stays visible and selected even beyond page 1.
- When restoring to an existing volume, the source backup size comes from the
  Cinder backup response. Destination volumes that are not `available` or are
  smaller than the known backup size are hidden with a readable reason. The
  server also rejects undersized overwrites when both sizes are known; when
  either size is unknown, the UI notes it and the server queues with a warning.
- Overwriting an existing volume displays the volume's last succeeded backup
  from the ops-dras database (or `None found in ops-dras`). Operators type the
  volume name (or the volume ID when unnamed or duplicated on that cluster) to
  enable the button; without JavaScript, the form asks directly for the volume
  ID. The server continues to require exact `confirm_overwrite_volume_id ==
  dest_volume_id` before contacting OpenStack and records it in the audit log.
  When restoring to an existing volume, the restore task stores the target
  volume name in `dest_volume_name` (or `dest_volume_id` when the volume is
  unnamed) so Tasks reliably displays `overwriting <name>`.
- On the Back up tab, per-row `Queue backup` buttons use the `secondary` style,
  volume search works by name or ID without a page reload, and full volume names
  wrap instead of being truncated.
- Recovery points support database-backed search by volume name, volume ID, or
  backup ID (treating `%` and `_` literally).
- Recovery points support source-cluster filtering and pagination across all
  succeeded backups, checking only the current page against source Cinder
  under `RECOVERY_CHECK_TIMEOUT`.
- Restores are started from Protection rather than Tasks; Tasks links directly
  to the backup ID on Protection with both `recovery_q` and `select`.

## Task monitoring

The Tasks page (`/backups`) separates operation monitoring into four URL-backed
tabs (`Overview`, `Needs attention`, `In progress`, and `Finished`) with
database-backed counts that work without JavaScript. Legacy query parameters
(`status`, `type`, `q`) continue to route to the matching view.

- **Needs attention** lists failed tasks and uncertain restores (`Result
  unknown`, stored as `stage=unverified`). A failed backup moves automatically
  to **Finished** as `Failed (superseded)` once a newer succeeded backup exists
  for the same volume and source cluster; failed and unverified restores never
  move out on their own.
- **Result unknown** restores name the destination volume to inspect in
  OpenStack (or, when no destination volume has been recorded yet, ask the
  operator to look for a newly created volume on the destination cluster), warn
  against retrying blindly, show the full operator message, and keep technical
  identifiers (`dest_volume_id`, `stage`, `error_code`, `attempts`, and
  `error_detail`) inside `<details>`.
- **In progress** shows real worker stages as an `<ol>` progress list without
  invented steps: backup (4 steps), same-cluster restore (4 steps), and
  cross-cluster restore (6 steps). Overwrite restores display
  `overwriting <dest_volume_name>` (for legacy rows without `dest_volume_name`,
  `overwriting` appears only when an intact non-`:new` idempotency key remains;
  otherwise Tasks displays the neutral `volume <ID>`).
- **Finished** presents a compact table with volume search, type/result filters,
  pagination, elapsed duration (`Took`), and empty search feedback (`No matching
  tasks.`).
- Live refresh polls `GET /backups/fragment` every 4 seconds and replaces only
  changed server-rendered task regions while preserving filter inputs, open
  `<details>`, and active keyboard focus. Polling pauses when the browser tab
  is hidden, refreshes immediately on return, shows an alert with the last
  updated timestamp when refreshes fail, and stops with a sign-in link on HTTP
  `401` session expiry. `GET /api/tasks` remains available as JSON.
- Roles remain unchanged: `Cancel task` is available to `admin` and `operator`
  before OpenStack accepts a restore, `Delete` is `admin`-only, and succeeded
  backup tasks cannot be deleted because they back Protection recovery points.
- Before running `alembic downgrade` below revision `20261224_05`, note that
  downgrading drops the nullable `dest_volume_name` column (older rows fall back
  to displaying `dest_volume_id`).

![Tasks page overview: one failed backup needs attention, one restore is in progress, and finished tasks are listed in a table](images/tasks.png)

### Incremental backup behavior

- **Full** always requests a full Cinder backup.
- **Incremental** requires an `available` parent backup for the same volume;
  otherwise the task fails with `incremental_parent_missing`.
- **Automatic** uses incremental when a parent exists and falls back to full
  when it does not.

Task metadata includes `backup_mode`, `is_incremental`, and
`parent_backup_id`. Actual support depends on the configured Cinder backend.
