# High-Level Design

**ops-dras** | Open-source Disaster Recovery & Migration Platform

Open-source backup, disaster recovery, and workload migration orchestration.

This page separates the **released `v0.5.1` baseline** (Python 3.12, Flask
Jinja2 SSR plus REST `/api/v1` with OpenAPI 3.1, static React/TypeScript/Vite
UI at `/app/volumes`, Gunicorn, SQLAlchemy, Alembic, PostgreSQL 16) from the
**`v0.6.0` VM recovery and DR drill workflow** (including boot drill timeout).
Broader migration capabilities and multi-provider support are not yet available.
See the [roadmap](ROADMAP.md) for release scope and track ordering.

| | Available in `v0.3.0` | Released in `v0.4.0` (Flask/Jinja2) | Released in `v0.5.0` / `v0.5.1` (Hybrid UI/API) | Active target: `v0.6.0` (VM recovery & DR drill) |
| --- | --- | --- | --- | --- |
| UI & navigation | Fixed sidebar, login/logout | Collapsible desktop sidebar and Account Center (Jinja2 SSR + vanilla JS) | Static React + TypeScript + Vite view at `/app/volumes` (Tailwind CSS `preflight: false`, shadcn/ui) served by Flask, no Node runtime container; neutral login and unified **Add channel** modal | VM recovery wizard and DR drill monitor |
| API & control plane | Server-rendered routes and minimal JSON endpoints | Same, plus `/backups` async live status endpoint | Flask REST `/api/v1` with OpenAPI 3.1, bounded credential- and CA-isolated HTTP session pool, and all-cluster parallel Volume Inventory | VM recovery and drill endpoints |
| Backup | Cinder volumes, manual and scheduled (UTC cron, retention) | Cross-cluster Backup Catalog with async live status; manual Delete Backup UI modal and fail-closed backend | Same | Whole boot-from-volume VM recovery |
| Recovery | One volume at a time, to the same cluster or another one | Same volume restore flows separated from `/tasks` | Same | A whole boot-from-volume VM with its root and data disks, ports, and security groups |
| Proof of recovery | Cinder reports the restored volume and the backup as available | Same | Same | An approved boot drill on an isolated network, with boot drill timeout and recorded durations |
| Failure reporting | Tasks page plus redacted webhook, Slack, or email alerts | Same | `Deletion in progress` (5s poll on live Cinder `deleting`) separated from `Result unknown` | Boot drill pass/fail, timeout, and timing report |
| Data plane | Cinder moves volume data directly | Same | Same (`v0.5.1` builds `frontend-builder` on `BUILDPLATFORM`) | `ops-dras` orchestrates and validates while keeping Cinder Backup for backup/restore; post-`v0.6.0` replication/migration follows native-first order (provider API, native storage, mature OSS tools; Rust transfer engine optional for measured gaps only) |
| Security & TLS | Permanent private CA mount (`docker-compose.ca.yml`) and Caddy/Nginx HTTPS templates | Same, plus `TRUSTED_PROXIES` rate-limit hardening and HTTP `3xx` redirect rejection on Keystone and Cinder requests | Same, plus auth-before-CSRF on `/api/v1`, consistent `get_client_ip()` audit logging, and cookie-rejecting session pool | Non-root container user (follow-up) and OpenAPI schema validation |

## Components today (v0.5.1 released baseline)

<img src="diagrams/architecture.svg" alt="Architecture: the operator's browser talks to the web app over HTTP. The web app, worker, and policy worker share PostgreSQL. The web app reads inventory and runs checks against OpenStack, the worker runs backups and restores through Keystone and Cinder, and the policy worker handles UTC schedules, checks retention against Cinder, and sends redacted webhook, Slack, or email failure alerts.">

- The **web app** (Flask, Jinja2 SSR, REST `/api/v1` with OpenAPI 3.1, static
  React/TS/Vite view at `/app/volumes`, Gunicorn) checks access, reads
  all-cluster inventory via a bounded HTTP session pool, and saves tasks and
  policies.
- **PostgreSQL 16** keeps users, encrypted cluster settings, the task queue,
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
applies to the planned `v0.6.0` VM recovery.

[Operations and Protection](operations.md#backup-and-restore-details) has the
detailed backup and restore flows.

## Operations workspace

<img src="diagrams/operations-console.svg" alt="The Restore workspace checks target volume status and size. The DR Topology view shows routes observed in stored tasks. Incident Monitoring shows recorded task stages and a browser-local verification checklist.">

Restore preflight follows the same overwrite rules in the UI and on the server.
DR Topology derives routes and timestamps from stored tasks. Connection test
results are scoped to the current session. Incident Monitoring keeps the
verification checklist in the current browser and shows the latest persisted
task state.

## Target Hybrid architecture (approved direction)

<img src="diagrams/roadmap-architecture.svg" alt="Target Hybrid architecture: solid boxes show the released v0.5.1 baseline (Operator browser, Flask web app, Flask REST v1 with OpenAPI and static React/TypeScript/Vite UI shipped in v0.5.0, PostgreSQL 16, Worker and Policy Worker, Keystone and Cinder, and failure alerts). Dashed elements show planned OpenStack and conditional work: PostgreSQL storage for VM DR and task state, Nova plus Neutron for VM recovery in v0.6.0, and an optional post-v0.6.0 Rust transfer engine or guest agent only if native-first options leave a measured gap.">

The owner has approved the **Hybrid architecture** as the target direction.
**`v0.5.0`** (#44) and **`v0.5.1`** (#46) are released, covering the initial
UI/API foundation, HTTP connection pooling, four findings, and the Docker
`BUILDPLATFORM` fix. **`v0.6.0`** is the single active target for OpenStack VM
Recovery and timed DR boot drills (including boot drill timeout). Post-`v0.6.0`
version numbers and dates are not locked.

- **Frontend (gradual, shipped starting `v0.5.0`):** React, TypeScript, and Vite with
  Tailwind CSS and shadcn/ui. Static bundles are produced during multi-stage
  container builds and served by Flask so Docker Compose requires **no Node.js
  runtime container**. No third-party CDNs are required at runtime, keeping
  air-gapped and private-CA deployments self-contained.
- **Control plane & API (Python, shipped starting `v0.5.0`):** Flask REST `/api/v1` with
  an OpenAPI 3.1 specification for predictable request/response schemas and typed
  frontend clients, plus bounded HTTP connection pooling. Python workers handle
  authentication, audit logging, provider API orchestration, scheduling,
  retention, and failure notifications.
- **Database & queue:** PostgreSQL 16 with SQLAlchemy and Alembic migrations.
  Task queueing stays on PostgreSQL (`pg_try_advisory_lock`,
  `FOR UPDATE SKIP LOCKED`, and `claim_token` fencing), keeping Docker Compose
  limited to core services (`postgres`, `ops-dras`, `worker`, `policy-worker`)
  without Redis or Celery.

### Native-first method selection: orchestration, backup, replication, and optional Rust

**`ops-dras` orchestrates and validates** workflows; it does not replace native
storage or provider data movers unnecessarily. When choosing a data-movement
method, follow this order strictly:

1. **Official provider APIs** (for example OpenStack Cinder Backup, Nova, and Neutron APIs).
2. **Native storage capabilities** (for example Ceph RBD Mirror when both Ceph clusters are compatible, PBS remote sync, or Longhorn snapshots/backups).
3. **Mature open-source tools** (for example `rbd export-diff`/`import-diff` for planned Ceph migrations).
4. **Custom Rust + Tokio transfer engine (optional, not required):** considered only for measured requirements that remain unmet by layers 1 through 3.

Keep **backup** and **replication** distinct:
- **Backup** creates point-in-time, retained recovery points independent of live replica state. `ops-dras` keeps **Cinder Backup** for OpenStack volume backup and restore.
- **Replication** maintains asynchronous copies closer to live state for cross-site DR or cutover. **RBD Mirror** is a candidate for asynchronous Ceph-to-Ceph replication when both clusters are compatible, and **`export-diff`/`import-diff`** is an option for planned migration cutovers. Neither integration is available in `v0.5.1`.

| Layer | Technology | Role | Status |
| --- | --- | --- | --- |
| **Backup & restore (`v0.4.0+`)** | OpenStack Cinder Backup API (official API) | Cinder moves volume data directly to/from its backup storage. Cross-cluster restore transfers only metadata records (`export_record -> import_record -> restore`). Data never passes through `ops-dras`. | Released (`v0.5.1` baseline) |
| **Orchestration & validation** | Python 3.12 (Flask REST `/api/v1` + workers) | Authenticates, enforces RBAC/CSRF, records audits, aggregates inventory, evaluates schedules/retention, sends redacted alerts, validates mappings/quotas, and coordinates multi-stage tasks (`backup`, `restore`, `v0.6.0` VM recovery, DR drills). | Released (`v0.5.1` baseline; extended in `v0.6.0`) |
| **Replication & planned migration candidates** | Native storage (RBD Mirror) or mature OSS (`export-diff`/`import-diff`) | Async Ceph-to-Ceph replication (RBD Mirror when compatible) or planned migration delta copy (`export-diff`/`import-diff`), orchestrated and validated by `ops-dras`. | Planned post-`v0.6.0`, **not yet available** |
| **Custom transfer engine (optional)** | Rust + Tokio (isolated worker) | Considered only for measured cross-site disk movement gaps left unmet by official APIs, native storage, and mature OSS tools. Not required for the core platform. | Optional candidate post-`v0.6.0`, not locked |

A separate optional use of Rust + Tokio is a static in-guest agent binary
(`ops-dras-agent`) on the post-`v0.6.0` Backup track (planned, not yet
available). The HTTP control plane and orchestration remain Python.

### Architecture contracts

1. **API and task boundaries:**
   - Synchronous `/api/v1` endpoints serve inventory reads, validation checks,
     and configuration changes with bounded timeouts and HTTP connection
     pooling. All-cluster inventory endpoints fan out in parallel and return
     per-cluster status so one unreachable cluster does not block the rest.
   - Mutating and long-running operations (backups, restores, manual deletions,
     VM recovery, DR drills) persist a task or intent record in PostgreSQL and
     return immediately with a tracking ID (for example HTTP `202`), leaving
     execution to background workers.
2. **Authorization:**
   - Existing server-side session cookies, RBAC (`admin`, `operator`, `viewer`),
     CSRF verification (form field or `X-CSRF-Token`, rejecting duplicate
     headers), and `session_version` revocation remain authoritative across both
     Jinja routes and `/api/v1`.
   - Protected JSON endpoints verify authentication (`401`) before checking
     CSRF. Destructive actions re-verify `session_version` and live database
     role under a row lock.
   - Client IP resolution uses `TRUSTED_PROXIES` right-to-left peeling for both
     rate limiting and audit logs. Provider requests enforce
     `allow_redirects=False` and reject HTTP `3xx` responses.
3. **Progress and state clarity:**
   - Workers persist stage names, UTC timestamps, and resource identifiers in
     PostgreSQL; UI views poll `/api/v1` (or existing HTML fragments during
     transition) with visibility pause and session-expiry handling.
   - UI and API strictly distinguish **`pending`** (queued or actively running,
     with a live lease or ongoing reconciliation) from **`unknown` /
     `unverified`** (outcome ambiguous after timeout, redirect, or interruption;
     requires operator check before retry).
   - Multi-cluster views report partial failure explicitly per cluster and offer
     per-cluster retry.
4. **Retry and idempotency:**
   - Task creation uses unique `idempotency_key` values to prevent duplicate
     submissions.
   - Workers commit write-ahead intent and deterministic tags/markers before
     mutating provider calls, and persist destination resource IDs after each
     stage so restarts resume or reconcile without creating duplicates.
   - Safe read calls may retry transiently within bounded limits; ambiguous
     mutating calls never auto-retry and transition to `unverified` or remain
     pending reconciliation.
   - Worker writes are fenced with `claim_token`. Any future Rust worker using
     PostgreSQL session advisory locks must enforce deterministic lock release
     on drop/error and connection-pool hygiene (`after_release` unlock plus at
     least two connections per active worker if writes use a separate
     connection).
5. **Rollback:**
   - Route and UI changes roll back cleanly by reverting a feature flag or PR
     while keeping legacy endpoints alive during transition.
   - Database migrations stay additive and ship with tested Alembic
     `downgrade()` paths; production upgrades follow `pg_dump` backup and writer
     stop rules.
   - Optional new workers (such as a future transfer worker) run behind Docker
     Compose profiles (`--profile ...`) so disabling them does not disturb core
     services.
   - VM recovery and DR drill cleanup deletes only resources tagged as created
     by that run and reports leftovers without modifying source resources.
6. **Jinja transition (strangler fig):**
   - Existing Jinja2 SSR templates and routes remain functional while `/api/v1`
     and React/TypeScript/Vite static assets roll out page by page.
   - High-state operational views (inventory across all clusters, backup
     catalog, VM recovery wizard, DR drill monitor) move first; shared session
     cookies, CSRF tokens, and navigation consistency (`248px`/`72px` sidebar)
     keep both UI layers coherent.
   - Legacy Jinja templates are retired only after functional, authorization,
     and accessibility parity tests pass. No big-bang UI rewrite is planned.

## Target workflow

Dashed steps in this overview show planned OpenStack VM recovery and DR drill
work for `v0.6.0`. Protection schedules, retention, and failure alerts are
already shipped in `v0.3.0` and `v0.4.0`.

<img src="diagrams/workflow-target.svg" alt="Target workflow. Solid boxes in v0.3.0+ (released) show schedules, volume backups, retention, and redacted failure alerts. Dashed boxes show planned v0.6.0 OpenStack VM recovery and boot drill: the operator picks a recovery point with root and data disks, maps flavor, network, port, and security group, validates quota, mappings, and backup storage, restores root and data disks, prepares security groups and ports, creates the VM, and leaves it SHUTOFF with no floating IP. An optional boot drill runs only after operator approval with a time limit (boot drill timeout), reports boot result and duration, and cleans up drill resources only.">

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
  An ambiguous result stays pending until absence is confirmed on the original
  scope.
- Failed or unverified backup and restore tasks write a delivery row per enabled
  channel in the same transaction as the task result. The notification loop
  claims delivery rows independently and retries up to three total attempts.
  Outbound webhook and Slack requests disable redirects and ignore environment
  proxy settings (`trust_env = False`). Payloads use safe summaries and include
  task ID, operation, resource name, and UTC timestamp. An interrupted send can
  be delivered again after its lease expires.

### Manual delete backup (v0.4.0, released)

- Keystone authentication and all Cinder requests enforce
  `allow_redirects=False` and reject HTTP `3xx` redirects so credentials,
  `X-Auth-Token` headers, and mutating bodies are never forwarded to redirect
  targets. Standard Keystone and Cinder requests raise redirect errors
  (`keystone_auth` with the `3xx` status, or `cinder_redirect`); `delete_backup()` and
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

### Hybrid UI/API foundation (v0.5.0, released)

<img src="diagrams/hybrid-v050-foundation.svg" alt="Hybrid v0.5.0 foundation: Flask serves both Jinja2 SSR views and static React TypeScript Vite Tailwind shadcn/ui assets from /app/app/static/dist alongside versioned REST /api/v1 OpenAPI 3.1 endpoints. Shared volume_inventory fans out across all configured clusters through a bounded shared executor under a single shared deadline, using a process-wide bounded lease-based requests.Session pool isolated by credential and CA SHA-256 digest with redirects disabled and cookies rejected.">

- **Progressive UI (`strangler fig`):** Jinja2 routes remain active alongside
  the compiled React + TypeScript + Vite view served at `/app/volumes` from
  `/app/app/static/dist` (multi-stage Docker build using locked `npm ci`, zero
  Node runtime container). Uses Tailwind CSS (`corePlugins.preflight: false` so
  `/static/css/style.css` remains the sole reset without affecting Jinja2 pages)
  and reusable shadcn/ui components (`Button`, `Badge`, `Card`, `Alert`,
  `Input`, `Select`) plus `lucide-react` icons mapped to existing Cobalt &
  Steel Slate tokens.
- **Versioned REST API (`/api/v1` + OpenAPI 3.1):** cookie session auth
  (`401 session_expired` returned before CSRF `400`), server-side RBAC (`viewer`
  read-only, `operator` backup/restore/schedules, `admin` system and delete
  operations; no per-user cluster ACL table), and consistent `get_client_ip()`
  audit logging. Explicit `cluster_id` filters return `404 cluster_not_found`
  without upstream calls even when zero clusters are registered.
- **Shared cross-cluster inventory (`app/services/volume_inventory.py`):** both
  `/volumes` and `/api/v1/volumes` call `_fetch_one_cluster(...)` through a
  lazily initialized, fork-safe, bounded shared `ThreadPoolExecutor`
  (`VOLUME_FETCH_EXECUTOR_MAX_WORKERS=12`, `VOLUME_FETCH_MAX_QUEUED=12`,
  `VOLUME_FETCH_MAX_INFLIGHT=24` reserved before `executor.submit()`, bounded
  per-request dispatch, `atexit` shutdown) with one shared
  `inventory_deadline` covering auth and Cinder, isolating `OpenStackError` and
  unexpected exceptions per cluster with sanitized errors, keeping slots held
  until running tasks exit, cancelling only unstarted futures on timeout, and
  exposing **Retry cluster** / **Retry all** actions.
- **Process-wide bounded isolated connection pooling (`app/services/openstack.py`):**
  exclusive checkout/checkin (lease) pool enforcing an atomic process-wide
  **total (active + creating + idle)** cap (`MAX_POOL_SESSIONS_TOTAL=24`,
  `MAX_IDLE_SESSIONS_PER_KEY=6`, `SESSION_IDLE_TTL_SECONDS=300`,
  `pool_connections=4`, `pool_maxsize=8`, `pool_block=True`, `max_retries=0`),
  keyed by SHA-256 digest of credential, scope, `verify_ssl`, CA bundle path,
  and CA `os.stat` signature; waits within remaining deadline or raises
  sanitized `pool_exhausted`, `trust_env=False`, cookie rejection policy,
  `allow_redirects=False`, fork-safe reset, non-blocking `release()`,
  non-disruptive clear/eviction (never closes active in-use leases),
  `_LeasedResponse` streaming release-and-evict on `close()`, and eviction on
  TLS/CA/timeout/connection failures.
- **Status clarity & legacy consistency:** neutral login subtitle (no OpenStack
  branding), unified **Add channel** `<dialog>` modal in Backup Policies, and
  live Cinder `deleting` (`Deletion in progress`, 5s fast poll) separated from
  ambiguous network/timeout outcomes (`Result unknown`). Non-root container user
  remains a pending hardening item.

### Rebuild the VM (v0.6.0, active target, not yet released)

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

### Boot drill (v0.6.0, active target, not yet released)

- A drill is separate from recovery and needs its own approval.
- The VM boots only on an isolated network. Production traffic does not change.
- The operator sets a **boot drill timeout**. When it is reached, the VM is
  stopped (`os-stop` to `SHUTOFF`) and the report says the drill did not finish.
- The report lists the time to rebuild the VM and the time to boot separately. A
  service check that was not run is shown as not tested.
- Cleanup removes only resources created by the drill and lists anything left
  behind.

## Outside the v0.6.0 scope

Ephemeral disks, moving floating IPs, switching production traffic, and automatic
failover are not included. Backups of attached volumes do not pause applications.

See [Two Parallel Post-v0.6.0 Tracks](ROADMAP.md#two-parallel-post-v060-tracks-proposed-not-locked)
for planned backup and native DR platform order (OpenStack, Proxmox VE & PBS,
Linux Agent, Harvester HCI, Apache CloudStack; excluding native VMware
Support), the separate migration track including planned one-way **VMware
Exit** (VMware source-only, after the Ceph RBD `v0.6.x` foundation), and
unversioned phased full-platform targets for **MicroCloud**, **LXD**
(standalone/cluster), and **Incus** (separate VM and system container scopes;
not currently supported).
