# High-Level Design

This page describes the `v0.3.0` baseline and the `v0.4.0` plan. See the
[roadmap](ROADMAP.md) for release scope.

| | Available in `v0.3.0` | Planned for `v0.4.0` |
| --- | --- | --- |
| Backup | Cinder volumes, manual and scheduled (UTC cron, retention) | Whole boot-from-volume VM recovery |
| Recovery | One volume at a time, to the same cluster or another one | A whole boot-from-volume VM with its root and data disks, ports, and security groups |
| Proof of recovery | Cinder reports the restored volume and the backup as available | A boot drill on an isolated network, with recorded durations |
| Failure reporting | Tasks page plus redacted webhook, Slack, or email alerts | Boot drill pass/fail and timing report |
| TLS | Permanent private CA mount (`docker-compose.ca.yml`) and Caddy/Nginx HTTPS templates | Same |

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

<img src="diagrams/workflow-target.svg" alt="Target workflow. In v0.3.0, a schedule starts volume backups, retention prunes them by age or count, and failures send an alert by webhook, Slack, or email. In v0.4.0, the operator picks a recovery point with root and data disks and maps the flavor, network, port, and security group. ops-dras validates quota, mappings, and backup storage, and stops before creating anything if there is an issue. It then restores the root disk and the data disks, prepares security groups and ports, creates the VM from the root volume, and attaches the data disks. The rebuilt VM is SHUTOFF with no floating IP. A boot drill runs only if the operator approves it and sets a time limit: the VM boots on an isolated network, ops-dras reports the boot result and duration, and then cleans up only the drill resources. Backing up volumes is the only step that works today.">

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

### Rebuild the VM (v0.4.0)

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

### Boot drill (v0.4.0)

- A drill is separate from recovery and needs its own approval.
- The VM boots only on an isolated network. Production traffic does not change.
- The operator sets a time limit. When it is reached, the VM is stopped and the
  report says the drill did not finish.
- The report lists the time to rebuild the VM and the time to boot separately. A
  service check that was not run is shown as not tested.
- Cleanup removes only resources created by the drill and lists anything left
  behind.

## Outside the v0.4.0 scope

Ephemeral disks, moving floating IPs, switching production traffic, and automatic
failover are not included. Backups of attached volumes do not pause applications.

See [Long-term direction](ROADMAP.md#long-term-direction) for ideas beyond
`v0.4.0`.
