# Operations and Protection

## UI responsibilities

```text
Volumes     Cinder inventory and native quick backup action
Backups     Browse recorded backups, check live status, and delete backups (admin)
Protection  Create backups and restore recovery points
Policies    Schedule backups and configure retention and failure alerts
DR Topology Review routes observed in recorded backup and restore tasks
Tasks       Review incidents, queue progress, cancellation, and history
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
for each volume. By default in the unreleased `v0.5.0` candidate, inventory
loads across all configured clusters in parallel using a single shared deadline,
with filters for search (name, UUID, cluster), cluster, state, backup coverage,
bootable flag, and sorting. When one cluster fails, healthy clusters remain
visible alongside sanitized per-cluster errors and **Retry cluster** / **Retry
all** controls. An interactive React + TypeScript view of the same inventory is
served statically from `/app/volumes` (backed by `/api/v1/volumes`, with zero
Node runtime container).

Note on cluster access: `ops-dras` does not store per-user cluster ACLs. All
authenticated users can view registered clusters and volume inventory; RBAC
restricts write actions (`viewer` read-only, `operator` backup/restore/schedules,
`admin` cluster CRUD, policies, notifications, users, and manual backup delete).

![Cinder volume inventory with backup mode selection and backup actions](images/volumes.png)

## Protection workspace

The Protection page is the primary workspace for creating backups and
restoring recovery points. The Restore tab shows the recovery points next to a
Restore plan panel, and the Back up tab lists the volumes of one cluster.

<img src="diagrams/operations-console.svg" alt="Restore checks target status and capacity, DR Topology shows observed routes, and Incident Monitoring shows persisted task details and a local checklist.">

The destination picker shows blocked targets, including volumes in use,
volumes that are too small, and volumes whose size cannot be verified.
DR Topology draws observed routes from task records. Use **Tasks** to investigate
an incident. Its verification checklist stays in the current browser.

## Backup policies (v0.3.0)

Open **Backup Policies** from the **Protection** navigation. Backup policies
and `policy_worker.py` require PostgreSQL; the policy worker runs alongside the
normal backup and restore worker. On SQLite, the Backup Policies screen is
read-only and policy write endpoints (`POST /backup-policies/...`) return HTTP
`409`.

1. As an operator or admin, create a paused schedule with the source cluster,
   the OpenStack volume UUID and display name, the backup mode, and a
   five-field UTC cron expression. For example, `0 2 * * *` runs daily at
   02:00 UTC. Enable the schedule when ready. Pausing leaves already queued
   tasks alone. A delayed worker queues the latest due slot only. If another
   schedule or a manual backup is already queued or running for the same cluster
   and volume, the due schedule waits without advancing its next run and queues
   its latest due slot once that backup finishes. If the active backup belongs
   to the same schedule, that schedule skips the duplicate slot and advances
   to the next one.
2. As an admin, create a retention policy and attach it to a schedule. Leave
   either the age or copy limit blank to use only the other. With both set,
   either limit can make an available backup eligible. The age is measured from
   task completion. The copy limit counts available, policy-owned copies from
   newest to oldest. Retention keeps each schedule's newest available backup
   and its dependency chain, even after a long pause or repeated backup
   failures. Lowering limits can affect older runs. Detach the policy to stop
   scheduling future expirations.
3. Review the policy worker's preview logs while `RETENTION_DELETE_ENABLED=0`.
   Once automatic deletion is explicitly enabled, Cinder must confirm a backup
   is available and has no dependent backups before the worker requests ordinary
   deletion. A missing dependency flag blocks deletion. Manual backups,
   untracked backups, active operations, and unresolved restores are protected.
   Preview logs identify eligible backups by cluster, task, and backup ID.
   An expiration marker hides the point from recovery and volume coverage
   while Cinder confirms the result. Disabling deletion stops new DELETE
   requests and continues reconciliation. Cinder HTTP 404 marks `deleted_at`
   only after `list_backups_strict` for that volume succeeds without redirects
   from the recorded scope and omits the backup ID. A restore request withdraws
   an unsent retention intent (`attempted_at` and `deleted_at` still `NULL`)
   under the cluster lock. A confirmed rejection releases the marker. An
   attempted deletion whose status still shows `available` stays pending until
   terminal absence is proven on the original recorded scope. The original task
   stays in history.
4. As an admin, create a disabled notification channel and enable it when its
   destination is ready. Review deliveries under **Failure notifications**.
   An enable action applies to future terminal failures. Disable an obsolete
   channel and create a replacement when rotating its destination credentials.

Viewers can read schedules. Policy assignment, policy limits, notification
destinations, and channel state require the admin role. Channel configuration
is encrypted at rest and omitted from the page after saving.

### Editing cluster endpoints during pending deletions

While any row in `retention_deletions` has `deleted_at IS NULL` (manual or
retention), the application blocks cluster deletion and OpenStack scope changes
(`auth_url`, `auth_method`, `username`, `app_cred_id`, `project_name`,
`project_id`, `user_domain`, `project_domain`, `region`) under the cluster
advisory lock, regardless of `RETENTION_DELETE_ENABLED`. Non-scope updates such
as `name` or rotating `password`/`app_cred_secret` remain allowed.

Every attempted deletion intent records its resolved `(cinder_endpoint,
project_id)` scope (without credentials). Retry and `policy-worker`
reconciliation keep an intent pending whenever the live client scope differs or
the stored scope is missing, including when the Keystone catalog changes
without changing the stored cluster configuration.

Check pending rows before planning endpoint changes or rollback:

```sql
SELECT COUNT(*) FROM retention_deletions WHERE deleted_at IS NULL;
```

Wait until the count is `0` before changing scope or deleting the cluster (set
`RETENTION_DELETE_ENABLED=0` first to stop new retention intents while existing
rows reconcile), or register a separate cluster entry instead.

### Stuck deletion marker recovery runbook

Use this procedure for any pending deletion marker (`deleted_at IS NULL`) that
cannot clear automatically, including manual intents, retention intents with a
recorded scope, and legacy retention intents with `NULL` scope.

1. **Stop all writers before manual database changes.** Stop the `ops-dras`
   web app, `policy-worker`, and `worker` (or any external scheduler) so no
   process can send or reconcile requests while you inspect and update rows.
2. **List pending markers (read-only).** Open `psql` against PostgreSQL:

   ```bash
   # Quick start
   docker compose -f docker-compose.quickstart.yml exec postgres psql -U ops_dras -d ops_dras
   # Source
   docker compose exec postgres psql -U ops_dras -d ops_dras
   ```

   Note that `retention_deletions` uses composite primary key
   `(cluster_id, backup_id)` with unique integer `task_id` (there is no `id`
   column):

   ```sql
   SELECT task_id, cluster_id, backup_id, origin, actor,
          requested_at, attempted_at, cinder_endpoint, project_id
   FROM retention_deletions
   WHERE deleted_at IS NULL
   ORDER BY requested_at, task_id;
   ```

3. **Verify evidence before changing any row.**
   - Identify the exact original `(cinder_endpoint, project_id)` scope. For
     `NULL`-scope rows, never assume the current cluster configuration matches
     the original scope without external proof (for example Keystone/Cinder
     logs or change records).
   - Confirm the terminal backup state in OpenStack Cinder on that original
     scope, and confirm no `DELETE` request is in flight or queued at the
     gateway or proxy. If Cinder reports `error_deleting`, leave the marker in
     place until OpenStack resolves the backup state.
   - Never resend `DELETE` automatically while a marker is pending.
4. **Update exactly one row inside a transaction.** Replace `<task_id>`,
   `<cluster_id>`, and `<backup_id>` with values from step 2 (copy `backup_id`
   exactly as shown in step 2, inside single quotes). Run the statement without
   `COMMIT;` first and verify `UPDATE 1` or `DELETE 1`; run `ROLLBACK;` if
   the row count is anything else.

   If the backup is proven permanently absent on the original scope:

   ```sql
   BEGIN;
   UPDATE retention_deletions
   SET deleted_at = timezone('utc', now())
   WHERE task_id = <task_id>
     AND cluster_id = <cluster_id>
     AND backup_id = '<backup_id>'
     AND deleted_at IS NULL;
   -- Verify the output is UPDATE 1 before committing; otherwise run ROLLBACK;
   ```

   Then commit:

   ```sql
   COMMIT;
   ```

   If the backup is proven still present (`available`) on the original scope
   with zero queued or in-flight `DELETE` (for example a gateway `503` that
   never reached Cinder):

   ```sql
   BEGIN;
   DELETE FROM retention_deletions
   WHERE task_id = <task_id>
     AND cluster_id = <cluster_id>
     AND backup_id = '<backup_id>'
     AND deleted_at IS NULL;
   -- Verify the output is DELETE 1 before committing; otherwise run ROLLBACK;
   ```

   Then commit:

   ```sql
   COMMIT;
   ```

   If the backup should be kept, set `RETENTION_DELETE_ENABLED=0` in `.env` and
   recreate the containers with `docker compose up -d` (`restart` and `start`
   do not reload `.env`). For quick-start, use
   `docker compose -f docker-compose.quickstart.yml --profile backup-policies up -d`.
   To start only the web app, add `ops-dras` at the end of the command. To keep
   automatic deletion enabled for other schedules, start only the web app, set
   the schedule's retention policy to **No policy** in **Policies**, then start
   `policy-worker`. Pausing the schedule does not stop retention.

5. **Record the intervention before restarting writers.** Record the ticket or
   incident ID, operator name, supporting OpenStack evidence, timestamp, and
   exact SQL executed with row count in your operator audit records (and in
   `audit_logs` where policy requires). If the backup should be kept, confirm
   `RETENTION_DELETE_ENABLED=0` or the schedule shows **No policy**, then
   restart writers and confirm normal reconciliation.

### Upgrade and recovery for legacy `NULL`-scope retention markers

Before upgrading from `v0.3.0` (`20270101_08`) or `4B`
(`20270102_4b_user_account_center`):

1. While still on `v0.3.0` (or `4B`), set `RETENTION_DELETE_ENABLED=0` in
   `.env` and recreate `policy-worker` with `docker compose up -d` (add
   `-f docker-compose.quickstart.yml --profile backup-policies` for
   quick-start) to stop new retention deletion attempts.
2. Keep `policy-worker` running until
   `SELECT COUNT(*) FROM retention_deletions WHERE deleted_at IS NULL;` returns
   `0` before stopping all writers, backing up the database, and upgrading. If
   a marker does not clear (for example, when Cinder reports `error_deleting`),
   resolve the backup state in OpenStack first. The runbook query in step 2
   above requires the `v0.4.0` schema (the `origin` column does not exist in
   `v0.3.0`). After the upgrade is healthy, restore your previous
   `RETENTION_DELETE_ENABLED` value and run `up -d` again.
3. Legacy rows migrated to `20270102_5b_delete_intent` keep `cinder_endpoint`
   and `project_id` as `NULL` because their original resolved scope was not
   recorded. Do not retroactively backfill scope from current cluster settings
   without external proof.
4. For any `NULL`-scope marker that remains pending after upgrade, follow the
   [Stuck deletion marker recovery runbook](#stuck-deletion-marker-recovery-runbook)
   above with proof of both the original scope and terminal outcome.

Pre-release development databases already stamped with an earlier draft of
`20270102_5b_delete_intent` are unsupported. Supported upgrades start from
released `v0.3.0` or `4B`.

### Manual Delete Backup (UI modal and API)

The admin-only **Delete Backup** button and confirmation modal are available
from the `/backups` catalog detail panel (`app/templates/backup_catalog.html`
and `app/templates/partials/backup_catalog_detail.html`). They are distinct
from `Remove from history` (`POST /tasks/<task_id>/delete`, with legacy alias
`POST /backups/<task_id>/delete`), which deletes only local task rows.

- **Route:** `POST /backups/<int:cluster_id>/<backup_id>/delete`
  - Non-UUID `<backup_id>` values reach the handler and return JSON `400`
    (`invalid_backup_id`).
  - `<int:cluster_id>` matches non-negative integers only: `0` reaches the
    handler and returns JSON `400` (`invalid_cluster_id`); negative or
    non-numeric cluster path segments return Flask routing `404`.
- **No time-based clear endpoint:** time-based or `GET available` marker
  withdrawal is intentionally not exposed. Elapsed time and a single `GET`
  returning `available` cannot prove that an ambiguous or delayed `DELETE` will
  not still execute in Cinder. Keep pending markers intact (both manual and
  attempted retention) until reconciliation confirms absence on the original
  `(cinder_endpoint, project_id)` scope.
- **Access & ordering:** unauthenticated or expired sessions return JSON `401`
  (`{"error": "session_expired"}`) before CSRF validation. Authenticated
  requests enforce CSRF via the `csrf_token` form field or `X-CSRF-Token`
  header (`400 invalid_csrf`), then re-verify both `session_version` and the
  live PostgreSQL admin role under a `users` row share lock (`401
  session_expired` if rotated mid-request, `403 admin_required` if not admin).
  Direct calls to the destructive service entry point also require a valid
  integer `expected_session_version >= 1` and fail closed otherwise.
  Reverse-proxy handling of duplicate `X-CSRF-Token` headers is
  deployment-dependent and should be verified on the target ingress.
- **Database requirement:** PostgreSQL only. On SQLite, the endpoint fails
  closed with HTTP `503` (`locking_unavailable`) without contacting OpenStack.
- **JSON responses:**
  - `200`: `{"status": "deleted", "reason": "verified_absent"}` (only after
    `get_backup()` returns `404` and a complete, non-paginated
    `list_backups_strict(volume_id)` response from the exact normalized
    `(cinder_endpoint, project_id)` scope omits the ID; evidential GETs disable
    HTTP redirects (`allow_redirects=False`) and reject `3xx`, pagination in
    both `backups_links` and `backup_links`, explicit `null` for `count`,
    `backups_links`, or `backup_links`, missing/invalid `rel`, and invalid or
    truncated `count`)
  - `202`: `{"status": "unverified", "reason": "result_unknown"}` (asynchronous
    delete still in progress, timeout, `5xx`, redirect, scope drift or unknown
    scope, or unexpected failure; ambiguous `DELETE` failures always return
    `202` on the initial request, and retries reconcile without resending
    `DELETE`. Note that gateway `4xx` replay behavior and real 5-second request
    timeout behavior depend on the target OpenStack gateway and lab.)
  - `400`: invalid or missing CSRF token, malformed JSON, cluster ID `0` or
    out of PostgreSQL `int4` range, non-UUID backup ID, or `confirm_backup_id`
    mismatch
  - `401`: unauthenticated, expired, or mid-request revoked session
    (`{"error": "session_expired"}`)
  - `403`: non-admin role (`{"status": "blocked", "reason": "admin_required"}`)
  - `409`: safety guard blocked (`backup_not_recorded`, `backup_not_verified`,
    `volume_unknown`, `restore_in_progress`, `cluster_busy`, `deletion_pending`,
    `retention_protected`, `policy_protected`, `last_copy`, `dependent_backup`,
    `cluster_not_found`, `live_status_unknown`, `live_backup_not_safe`) or
    definitive Cinder rejection (`remote_rejected`)
  - `503`: PostgreSQL advisory locking unavailable (`locking_unavailable`)
- **Guards (fail closed):** blocks queued, running, or unverified tasks on the
  cluster; active, queued, or unverified restores referencing the backup
  (normalized UUID comparison); any pending deletion on the cluster; backups on
  a volume with an enabled schedule or attached retention policy; the last
  surviving copy for `(source_cluster_id, volume_id)`, requiring at least one
  other succeeded DB backup (excluding mixed-case duplicates of the target UUID)
  to also be confirmed `available` in Cinder via strict inventory; any local
  child task (normalized `parent_backup_id`) whose deletion is not confirmed
  (`deleted_at IS NOT NULL`); and any live Cinder response where
  `status != "available"`, normalized `id` or `volume_id` mismatches, or
  `has_dependent_backups` is not strictly `False`.
- **Intent durability & serialization:** the manual deletion intent,
  `cinder_endpoint`, `project_id`, and `backup.delete.requested` audit event
  commit on the exact PostgreSQL transaction holding `CLUSTER_OPERATIONS_LOCK`
  before HTTP `DELETE` is sent. A dropped session rolls back without sending
  `DELETE`. Schedule creation, schedule activation, retention policy
  attachment, cluster deletion, and OpenStack scope changes acquire the same
  cluster advisory lock and refuse conflicting mutations while deletion intents
  are pending.
- **Audit trail:** logs `backup.delete.requested`, `backup.delete.blocked`
  (including `session_expired`, `invalid_csrf`, `admin_required`,
  `invalid_json`, `invalid_backup_id`, and `invalid_cluster_id`),
  `backup.delete.succeeded`, `backup.delete.rejected`, and
  `backup.delete.unverified` with static reason codes and no credentials.
  Terminal transitions and `unverified` events are written under the cluster
  lock and emitted at most once per pending intent, including when
  `policy-worker` reconciles an aborted intent.
- **Admission & scheduler interaction:** while a manual deletion intent is
  pending on a cluster (`deleted_at IS NULL`), manual backup admission pauses
  (flashing the conflict message on `/volumes/backup`), scheduled backup scans
  filter that cluster before `LIMIT 50` so other clusters are not starved, and
  restore admission refuses the target backup without withdrawing the manual
  marker. Existing retention intents do not block unrelated manual backup
  admission.
- **Operator recovery for stuck deletion markers:** never resend `DELETE`
  automatically. Follow the
  [Stuck deletion marker recovery runbook](#stuck-deletion-marker-recovery-runbook)
  for manual, retention, and legacy `NULL`-scope markers.
- **Migration rollback:** stop writers (`ops-dras` web app and
  `policy-worker`) before downgrading. Downgrading `20270102_5b_delete_intent`
  to `20270102_4b_user_account_center` is refused while any pending manual
  deletion intent exists. Completed manual intents lose `origin`, `actor`,
  `cinder_endpoint`, and `project_id` attribution after downgrade.

### Notification destinations

- **Webhook:** configure an allowed HTTPS destination on port 443. The JSON
  keys are `task_id`, `operation`, `resource_name`, `timestamp_utc`, and
  `failure_summary`.
- **Slack:** use an incoming webhook URL from `hooks.slack.com` or
  `hooks.slack-gov.com` and allow the hostname in deployment settings.
- **Email:** configure an allowlisted SMTP host, implicit TLS on port 465,
  sender, recipient, and optional SMTP credentials.

Outbound webhook and Slack requests disable HTTP redirects
(`allow_redirects=False`) and ignore environment proxy settings
(`session.trust_env = False`). Only terminal backup and restore failures are
queued for delivery. A failed send is retried at most twice. An interrupted
send can produce a duplicate, so a webhook consumer can deduplicate by task ID.
The task's result stays available whether or not the channel accepts the alert.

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
   for the backup. Choose a new destination volume if either size is unknown.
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
  Cinder backup response. Destination volumes that are not `available`, are
  smaller than the backup, or have an unverified size remain visible as blocked
  targets with a readable reason. Both the UI and server reject undersized
  overwrites and hard-block overwrites when either the source backup size or
  the destination volume size is unknown; in those cases, restore to a new
  volume instead.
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

The Tasks page (`/tasks`) separates operation monitoring into four URL-backed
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
- Live refresh polls `GET /tasks/fragment` every 4 seconds and replaces only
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

In the **Needs attention** and **In progress** tabs, select a task to read its
incident detail. Cross-cluster restore tasks link to their observed route in
**DR Topology**. The **Finished** tab keeps the task history.

### Incremental backup behavior

- **Full** always requests a full Cinder backup.
- **Incremental** requires an `available` parent backup for the same volume;
  otherwise the task fails with `incremental_parent_missing`.
- **Automatic** uses incremental when a parent exists and falls back to full
  when it does not.

Task metadata includes `backup_mode`, `is_incremental`, and
`parent_backup_id`. Actual support depends on the configured Cinder backend.
