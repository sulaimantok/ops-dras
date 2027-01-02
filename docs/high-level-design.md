# High-Level Design

**ops-dras** | Open-source Disaster Recovery & Migration Platform

Open-source backup, disaster recovery, and workload migration orchestration.

This page separates the available `v0.3.0` baseline, the `v0.4.0` changes
merged on `main` through `e55b943` (not yet released), and the planned `v0.5.0`
VM recovery target (not yet released). Broader migration capabilities are not
yet available. See the [roadmap](ROADMAP.md) for release scope.

| | Available in `v0.3.0` | Merged on `main` for `v0.4.0` | Planned for `v0.5.0` |
| --- | --- | --- | --- |
| Navigation & account | Fixed sidebar, login/logout | Collapsible desktop sidebar and Account Center | Same |
| Backup | Cinder volumes, manual and scheduled (UTC cron, retention) | Cross-cluster Backup Catalog with async live status; manual Delete Backup UI modal and fail-closed backend | Whole boot-from-volume VM recovery |
| Recovery | One volume at a time, to the same cluster or another one | Same volume restore flows separated from `/tasks` | A whole boot-from-volume VM with its root and data disks, ports, and security groups |
| Proof of recovery | Cinder reports the restored volume and the backup as available | Same | A boot drill on an isolated network, with recorded durations |
| Failure reporting | Tasks page plus redacted webhook, Slack, or email alerts | Same | Boot drill pass/fail and timing report |
| Security & TLS | Permanent private CA mount (`docker-compose.ca.yml`) and Caddy/Nginx HTTPS templates | Same, plus `TRUSTED_PROXIES` rate-limit hardening and HTTP `3xx` redirect rejection on Keystone and Cinder requests | Same |

## Components today

<img src="diagrams/architecture.svg" alt="Architecture: the operator's browser talks to the web app over HTTP. The web app, worker, and policy worker share PostgreSQL. The web app reads inventory and runs checks against OpenStack, the worker runs backups and restores through Keystone and Cinder, and the policy worker handles UTC schedules, checks retention against Cinder, and sends redacted webhook, Slack, or email failure alerts.">

- The **web app** checks access, reads inventory, and saves tasks and policies.
- **PostgreSQL** keeps users, encrypted cluster settings, the task queue,
  backup policies, and the audit log.
- **Worker** runs backup and restore tasks concurrently and saves each stage, so
  an accepted restore goes back to being monitored after a restart.
- **Policy Worker** evaluates UTC backup schedules, enforces incremental-aware
  retention against Cinder, and sends redacted failure alerts.
- **Volume data never passes through ops-dras.** Cinder moves it to and from its
  backup storage.

## Current workflow

<img src="diagrams/workflow-current.svg" alt="Current workflow: the operator picks a volume, ops-dras queues an Automatic, Full, or Incremental backup, and Cinder stores it. The backup becomes a recovery point. The operator picks a destination cluster and a new or existing volume. On the same cluster, Cinder restores the volume directly. For another cluster, the backup record is transferred first, and both clusters need compatible backup storage. The task ends with the volume ready, or needs attention when it failed or the result is unknown. Creating and starting a VM from the volume happens outside ops-dras.">

Restoring to another cluster transfers the backup record, not the data. Both
Cinder services must use the same or a compatible backup backend. This also
applies to the planned VM recovery.

[Operations and Protection](operations.md#backup-and-restore-details) has the
detailed backup and restore flows.

## Operations workspace

<img src="diagrams/operations-console.svg" alt="The Restore workspace checks target volume status and size. The DR Topology view shows routes observed in stored tasks. Incident Monitoring shows recorded task stages and a browser-local verification checklist.">

Restore preflight follows the same overwrite rules in the UI and on the server.
DR Topology derives routes and timestamps from stored tasks. Connection test
results are scoped to the current session. Incident Monitoring keeps the
verification checklist in the current browser and shows the latest persisted
task state.

## Target workflow

Dashed steps in this overview describe the target from the published baseline.
The dedicated policy diagram below shows the `v0.3.0` implementation.

<img src="diagrams/workflow-target.svg" alt="Target workflow. In v0.3.0, a schedule starts volume backups, retention prunes them by age or count, and failures send an alert by webhook, Slack, or email. In v0.5.0, the operator picks a recovery point with root and data disks and maps the flavor, network, port, and security group. ops-dras validates quota, mappings, and backup storage, and stops before creating anything if there is an issue. It then restores the root disk and the data disks, prepares security groups and ports, creates the VM from the root volume, and attaches the data disks. The rebuilt VM is SHUTOFF with no floating IP. A boot drill runs only if the operator approves it and sets a time limit: the VM boots on an isolated network, ops-dras reports the boot result and duration, and then cleans up only the drill resources. Backing up volumes is the only step that works today.">

### Protect (v0.3.0)

<img src="diagrams/backup-policies.svg" alt="A policy worker writes one backup task for the newest due UTC slot. Retention rechecks expired scheduled leaves against Cinder and defers during active operations. A failed or unverified task writes a redacted event for each enabled channel, which the policy worker sends independently.">

- The policy worker uses croniter 8.0.1 for five-field cron parsing and UTC slot
  calculation. The pinned release supports Python 3.12 and publishes build
  provenance. PostgreSQL serializes schedule scans with an advisory lock and enforces a
  unique task per schedule, volume, and UTC slot. Each transaction queues a task
  and advances its schedule together. A restart coalesces missed runs to the
  newest due slot. If another schedule or a manual backup is active on that
  cluster and volume, the due schedule waits without advancing its next run and
  runs its newest due slot afterward; deferred schedules are filtered before
  `LIMIT 50`. If the active backup belongs to the same schedule, the scheduler
  advances the clock and skips the duplicate slot.
- Retention counts available copies owned by each schedule. Age or copy limits
  identify candidates. The worker compares local parent links against Cinder
  inventory and requires Cinder to affirm that the candidate has no dependent
  backups. Manual backups and each schedule's newest available backup and
  dependency chain are protected. Cinder inventory and detail reads run outside
  the cluster advisory lock. The worker verifies the local snapshot and checks
  active tasks under the lock before submitting a bounded DELETE. An attempt
  marker commits before the request. Preview mode reconciles existing markers
  and never submits a DELETE. An HTTP 404 sets `deleted_at` only when
  `list_backups` for that volume succeeds and omits the backup ID. A restore
  request withdraws any unsent intent (`attempted_at` and `deleted_at` still
  `NULL`) under the cluster lock. A definitive rejection withdraws the marker.
  An ambiguous result requires a fresh available observation after a one-minute
  settle interval before restores can resume.
- Failed or unverified backup and restore tasks write a delivery row per enabled
  channel in the same transaction as the task result. The notification loop
  claims delivery rows independently and retries up to three total attempts.
  Outbound webhook and Slack requests disable redirects and ignore environment
  proxy settings (`trust_env = False`). Payloads use safe summaries and include
  task ID, operation, resource name, and UTC timestamp. An interrupted send can
  be delivered again after its lease expires.

### Manual delete backup (v0.4.0, merged on main)

- Keystone authentication and all Cinder requests enforce
  `allow_redirects=False` and reject HTTP `3xx` redirects so credentials,
  `X-Auth-Token` headers, and mutating bodies are never forwarded to redirect
  targets. Standard Keystone and Cinder requests raise redirect errors
  (`keystone_redirect` / `cinder_redirect`); `delete_backup()` and
  `restore_backup()` treat `3xx` responses as ambiguous/unknown rather than
  retrying or following them.
- `OpenStackClient.delete_backup()` provides a single streaming, non-redirected,
  non-retried `DELETE /backups/<uuid>` call bounded to 5 seconds, shared by
  automated retention and manual deletion. `OpenStackClient.get_backup()` and
  `OpenStackClient.list_backups_strict()` reject `3xx` responses so redirected
  `404` or empty list payloads cannot prove absence. `list_backups_strict()`
  requires an explicit `backups` array, rejects explicit `null` or pagination
  links (`rel: next`) and invalid metadata in both `backups_links` and
  `backup_links`, rejects explicit `null`, non-integer, or truncated `count`,
  and validates every entry's `id` and `volume_id`.
- `app/services/backup_safety.py` shares `CLUSTER_OPERATIONS_LOCK`,
  `lock_cluster_operations()`, `normalize_backup_id()`,
  `find_deletion_marker()`, `is_leaf()`, `cluster_busy()`,
  `pending_deletion()`, `has_pending_deletion_for_cluster()`, and
  `pending_manual_deletion_for_volume()` so backup admission, restores
  (including legacy mixed-case UUID rows), retention, manual deletions,
  schedule/policy updates, and cluster scope or delete mutations serialize on
  PostgreSQL.
- Migration `20270102_5b_delete_intent` (from `20270102_4b_user_account_center`)
  adds `origin` (`retention` or `manual`), `actor`, `cinder_endpoint`, and
  `project_id` to `retention_deletions` (without credentials) and refuses
  downgrade while any manual intent is still pending. Pre-release dev DBs
  stamped with an earlier draft of `20270102_5b_delete_intent` are unsupported.
  Stop writers before downgrade; completed manual intents lose those
  attributes after downgrade.
- `POST /backups/<int:cluster_id>/<backup_id>/delete` returns JSON `401` before
  CSRF for expired sessions, enforces CSRF (form field or `X-CSRF-Token`),
  re-verifies `session_version` (requiring a valid integer `>= 1` on direct
  service calls) and live database admin role under a `users` row share lock,
  verifies at least one other succeeded backup for `(cluster_id, volume_id)`
  (normalized UUIDs) is confirmed `available` in Cinder, commits deletion
  intent and normalized `(cinder_endpoint, project_id)` scope (lowercased
  scheme/host, default ports stripped, path case and non-default ports
  preserved) on the lock-holding transaction before sending HTTP `DELETE`, and
  returns `200` only after remote absence is confirmed (`404` plus complete
  `list_backups_strict(volume_id)` matching the persisted scope across
  requests, including warm clients). Ambiguous `5xx`, timeout, redirect, scope
  drift/unknown, or asynchronous pending results return `202` and keep the
  marker pending without resending `DELETE`. Gateway `4xx` replay behavior,
  real 5-second timeouts, and reverse-proxy duplicate `X-CSRF-Token` handling
  remain deployment/lab-dependent.
- Time- or `GET available`-based withdrawal is intentionally disabled for all
  attempted markers (manual and retention) so delayed `DELETE` requests cannot
  delete a newly restored backup. Only never-attempted retention plans can be
  withdrawn.
- Terminal transitions and `unverified` audits are written under the cluster
  lock and emitted at most once per pending intent, including from
  `policy-worker`.
- Scheduler scans exclude clusters with pending manual intents before
  `LIMIT 50`, and existing retention intents no longer block unrelated manual
  backup admission.
- The admin-only **Delete Backup** modal is available from the `/backups`
  catalog detail panel and submits to `POST /backups/<cluster_id>/<backup_id>/delete`
  after exact UUID confirmation. `Remove from history`
  (`POST /tasks/<task_id>/delete`, with legacy alias
  `POST /backups/<task_id>/delete`) remains a local database operation.

### Rebuild the VM (v0.5.0, not yet released)

1. **Pick** a recovery point that covers the root disk and every data disk. Each
   disk shows its backup time, because the disks may not be from the same moment.
2. **Map** the destination flavor, availability zone, keypair, networks, subnets,
   ports, and security groups. Differences in security group rules are shown for
   review.
3. **Validate** quota, disk coverage, mappings, and access to compatible backup
   storage. Any issue stops the run before anything is created.
4. **Restore** the root volume, then the data volumes.
5. **Create** the security groups and ports, then the VM from its root volume, and
   attach the data disks in order.
6. **Check** disks, ports, security groups, and power state. The run succeeds only
   when the VM is `SHUTOFF` with no floating IP.

Creating a server can start it. It must therefore be isolated from the moment it
is created and stopped before the run ends. If the environment cannot meet that
rule, validation blocks the run.

ops-dras saves each destination resource ID. After a restart it continues with
the same resources. If it cannot tell whether a request succeeded, it stops and
asks the operator to check instead of creating a second VM.

### Boot drill (v0.5.0, not yet released)

- A drill is separate from recovery and needs its own approval.
- The VM boots only on an isolated network. Production traffic does not change.
- The operator sets a time limit. When it is reached, the VM is stopped and the
  report says the drill did not finish.
- The report lists the time to rebuild the VM and the time to boot separately. A
  service check that was not run is shown as not tested.
- Cleanup removes only resources created by the drill and lists anything left
  behind.

## Outside the v0.5.0 scope

Ephemeral disks, moving floating IPs, switching production traffic, and automatic
failover are not included. Backups of attached volumes do not pause applications.

See [Post-v0.5.0 public roadmap](ROADMAP.md#post-v050-public-roadmap) for
planned tracks beyond `v0.5.0`.
