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
TLS certificate or CA bundle error, temporary Cinder error, or cluster
unreachable) and a `Check again` link; those
points remain restorable with an unverified notice, while healthy clusters are
still checked. For private OpenStack CA setup, see
[Private OpenStack CA (permanent mount)](deployment.md#private-openstack-ca-permanent-mount). Backups returning `404` (`Not found`) or a status other than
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
the sections below. For a one-page overview, see the
[current workflow](high-level-design.md#current-workflow). Cross-cluster restore transfers backup metadata, not
backup payload data; source and destination Cinder services must access a
compatible/shared backup backend.

### Backup flow

<img src="diagrams/backup-flow.svg" alt="Backup flow: the operator selects a volume, with Automatic as the default mode, ops-dras validates and queues the task, and the worker claims it. Full mode creates a full backup. Incremental and Automatic look for an available parent: if there is one, an incremental backup is created; if not, Automatic creates a full backup and Incremental fails. The worker then polls Cinder and records the result.">

### Restore flow

#### Request the restore

1. Pick an available recovery point and choose a destination cluster. For an
   overwrite, confirm the selected volume. It must be available and large enough
   when both volume sizes are known.
2. For a cross-cluster restore, the worker exports and imports the backup record
   and saves the destination backup ID before requesting the restore. The worker
   records that it is about to submit the Cinder restore POST, then sends it once.
   After acceptance, it saves the destination volume ID and `restore_requested_at`.
3. Transient errors during preparation and definite retryable rejections such as
   HTTP `429` use the task retry budget. If the response is lost, Cinder returns
   an ambiguous error, or acceptance cannot be saved, the worker avoids sending
   the restore again. A task with a saved acceptance resumes monitoring.
   A task that may have been submitted without a saved acceptance ends as
   **Result unknown**, including old active restores that may already have sent
   the request before an upgrade.

A restore cannot be cancelled after submission starts. Protection blocks an
equivalent request while it is active. If the previous equivalent request ended
as **Result unknown**, inspect the destination volumes and Cinder restore state
first. To request another restore, return to the selected recovery point and
confirm that you checked OpenStack when prompted. An overwrite retry keeps the
original destination volume and still requires overwrite confirmation. The
history entry remains protected from deletion until a confirmed retry replaces
its duplicate-protection key.

#### Monitor the result

<img src="diagrams/restore-monitoring.svg" alt="Restore monitoring: the worker polls the destination volume and backup in stage waiting_restore. It waits and polls again while Cinder is still restoring, and waits with backoff after a temporary error without using an attempt. The task ends as succeeded when volume and backup are both available, as Result unknown (stage=unverified) when the result is unclear, or as failed when Cinder reports an explicit failure. When the result is unknown, the operator checks OpenStack before retrying.">

The worker polls the destination volume and backup until both are available or
until Cinder reports an explicit failure. Temporary polling errors are retried
with capped backoff and do not consume `TASK_MAX_ATTEMPTS`. Five consecutive HTTP
`401` failures end monitoring as **Result unknown**. A successful volume and
backup poll resets that counter.

`RESTORE_POLL_TIMEOUT` (default `7200` seconds) is measured from
`restore_requested_at`, including worker downtime. On resume, the worker grants
at least `OPENSTACK_TIMEOUT + 3 * BACKUP_POLL_INTERVAL`, capped by the configured
poll timeout. A database error while saving a progress message does not stop
polling. The terminal result and its audit event commit together. Persistent
errors saving completion return the task to monitoring. If PostgreSQL also
cannot save the requeue, another claim can recover the task after its owning
database session releases the lock.

### Worker concurrency

- Each worker runs one backup and one restore concurrently. A restore can
  monitor Cinder for hours while the worker processes backups.
- With PostgreSQL, workers claim tasks independently. Each claim holds a
  PostgreSQL session lock. A worker can recover a running task after the owning
  session disconnects. Delayed writes from older claims cannot change the
  recovered task or its terminal result.
- With SQLite, run a single worker process. It recovers interrupted jobs when
  it starts.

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
