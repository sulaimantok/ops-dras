# ops-dras Roadmap

**ops-dras** | Open-source Disaster Recovery & Migration Platform

Open-source backup, disaster recovery, and workload migration orchestration.

Today (`v0.5.1` released baseline, tag `v0.5.1`, commit `dcad19f`), `ops-dras` backs up and restores OpenStack Cinder volumes with Python 3.12, Flask (Jinja2 SSR plus REST `/api/v1` with OpenAPI 3.1 and a static React/TypeScript/Vite view at `/app/volumes`), Gunicorn, SQLAlchemy, Alembic, PostgreSQL 16, and persistent queue and policy workers. It builds on `v0.4.0` (collapsible desktop sidebar, Account Center, cross-cluster Backup Catalog and `/tasks` split, manual Delete Backup UI modal and fail-closed backend, `TRUSTED_PROXIES` rate-limit hardening, and HTTP `3xx` redirect rejection) with `v0.5.0` (#44) adding bounded credential- and CA-isolated HTTP session pooling, default all-cluster Volume Inventory, neutral login, unified **Add channel** modal, `get_client_ip()` audit logging, and `Deletion in progress` vs `Result unknown` separation, and `v0.5.1` (#46) building `frontend-builder` on `BUILDPLATFORM` for multi-arch Docker images.

## Approved Architecture Direction

- **Hybrid architecture (approved):** move incrementally from the released Flask/Jinja2 application to a Hybrid architecture:
  - **UI (gradual):** React, TypeScript, and Vite with Tailwind CSS and shadcn/ui, compiled to static assets served by Flask. No Node.js runtime container is added to Docker Compose.
  - **Control plane & API:** Flask REST API under `/api/v1` with an OpenAPI specification, plus Python workers for authentication, audit logging, provider orchestration, scheduling, retention, and notifications.
  - **Database & queue:** PostgreSQL 16 with SQLAlchemy and Alembic, keeping the PostgreSQL-backed persistent task queue (no Redis or Celery).
  - **Deployment simplicity:** Docker Compose stays focused on core services (`postgres`, `ops-dras`, `worker`, `policy-worker`).
  - **Optional Rust + Tokio transfer engine / agent:** candidate only for measured gaps that remain after exhausting the native-first order (official provider API, native storage features, mature OSS tools), or for an optional static guest-agent binary. It is not required. The HTTP control plane and orchestration stay Python.
- **Confirmed release status and active target:** **`v0.5.0`** (#44) and **`v0.5.1`** (#46) are released; **`v0.6.0`** is the **single active target** for whole OpenStack VM Recovery and approved, time-limited DR boot drills (including boot drill timeout). Post-`v0.6.0` version numbers and dates are **not locked**.

## MVP Goal and Validation Target

- **MVP goal:** an OpenStack operator can schedule backups and prove one critical VM recovers on another cluster, with recorded recovery time.
- **Validation target:** 3 OpenStack operators running `ops-dras` in their own labs.

## Current Baseline (v0.5.1 Released)

Released version `v0.5.1` (`dcad19f`) builds on `v0.5.0` (`abdd32d`, PR #44), `v0.4.0` (`135653f`), and `v0.3.0` (`32f5f7a`). It runs Flask/Jinja2 SSR alongside REST `/api/v1` (OpenAPI 3.1) and the compiled static React/TypeScript/Vite view at `/app/volumes` (no Node.js runtime container), with `frontend-builder` running on `BUILDPLATFORM` (#46). It supports multi-cluster OpenStack configuration (password or Application Credential authentication), bounded credential- and CA-isolated HTTP session pooling, parallel default all-cluster Volume Inventory with shared deadline and partial-failure retry, Full/Incremental/Automatic Cinder volume backups, same-cluster and cross-cluster volume restores (`export_record -> import_record -> restore` over a shared or compatible backup backend), UTC cron backup schedules, incremental-aware retention, redacted failure notifications (webhook, Slack, email), overwrite guards, DR Topology, incident monitoring, cross-cluster Backup Catalog (`/backups`) and `/tasks` split, fail-closed manual Delete Backup UI modal and backend (`Deletion in progress` separated from `Result unknown`), Account Center with `session_version` invalidation, collapsible desktop sidebar, neutral login copy, unified **Add channel** modal, `TRUSTED_PROXIES` rate-limit validation, `get_client_ip()` audit logging, Keystone/Cinder HTTP `3xx` redirect rejection, permanent private CA mounting, Caddy and Nginx HTTPS templates, encrypted cluster secrets, RBAC, CSRF protection, audit logging, retry backoff, and duplicate protection for active tasks.

Historical notes from `v0.2.2` to `v0.2.4`:

- Mocked `_run_restore` integration tests for same-cluster and cross-cluster restore paths (`tests/integration/test_restore_worker.py`, commit `74e8441`).
- CI pytest coverage reporting via `pytest-cov` (`.github/workflows/ci.yml`, commit `74e8441`).
- Apache-2.0 license, third-party notices, and a quick start using published GHCR images.
- Restore completion tracking (`waiting_restore` stage, destination volume and backup status polling, `RESTORE_POLL_TIMEOUT` default `7200`s counted from `restore_requested_at` with resume grace window `OPENSTACK_TIMEOUT + 3 * BACKUP_POLL_INTERVAL`, max 5 consecutive HTTP `401` retries before `restore_auth_failed`, delayed `restore.succeeded` audit log, `task.unverified` for uncertain outcomes, cancel guard after acceptance, and atomic completion writes). At that release: single-worker only (long restores hold the queue up to `RESTORE_POLL_TIMEOUT`), and stop the worker plus finish active restores before `alembic downgrade` below `20261222_04`.
- Restore safety and Protection reliability: server-enforced overwrite confirmation matching `dest_volume_id` with audit logging, restore actions consolidated on Protection (Tasks links to Protection), database-backed recovery-point search/pagination with escaped LIKE wildcards, per-cluster `RECOVERY_CHECK_TIMEOUT` (default `5`s) without retry loops on unreachable clusters, visible `Not found`/`Not checked`/non-available states, deletion protection for succeeded backup tasks, submit-button guard respecting `defaultPrevented` and `pageshow`, string-safe `bootable` label, and live removal of stale task cancel/delete controls.
- Protection and Tasks UI redesign: contrast-safe CSS tokens and reusable Jinja macros, explicit Protection selection with no auto-pick defaults, `target_mode` validation and real cluster failure reasons, `VOLUME_LIST_TIMEOUT` (default `12`s) with auth capped by `RECOVERY_CHECK_TIMEOUT`, Tasks `Overview`/`Needs attention`/`In progress`/`Finished` tabs with superseded failed backup handling, `Result unknown` cards, `dest_volume_name` migration (`20261224_05`), worker-truthful `<ol>` stages, 4s HTML fragment refresh with visibility pause and session-expiry handling, year-aware `fmt_utc`, active nav marker, and accessible flash live regions.

## Target Hybrid Architecture

<img src="diagrams/roadmap-architecture.svg" alt="Target Hybrid architecture: solid boxes show the released v0.5.1 baseline (Operator browser, Flask web app, Flask REST v1 with OpenAPI and static React/TypeScript/Vite UI shipped in v0.5.0, PostgreSQL 16, Worker and Policy Worker, Keystone and Cinder, and failure alerts). Dashed elements show planned OpenStack and conditional work: PostgreSQL storage for VM DR and task state, Nova plus Neutron for VM recovery in v0.6.0, and an optional post-v0.6.0 Rust transfer engine or guest agent only if native-first options leave a measured gap.">

Solid borders and arrows show functionality released in `v0.5.1`. Dashed borders and arrows show planned OpenStack and conditional work. [High-Level Design](high-level-design.md) documents the [current `v0.5.1` workflow](high-level-design.md#current-workflow), the [Hybrid architecture contracts](high-level-design.md#target-hybrid-architecture-approved-direction), and the [target VM recovery workflow](high-level-design.md#target-workflow) separately.

## Roadmap

Only `v0.6.0` is a committed active target. Post-`v0.6.0` sequencing uses provisional labels only; version numbers and dates for those items are not locked.

| Stage | Target | Status | Focus |
| --- | :---: | :---: | --- |
| Automated backups and basics | `v0.3.0` | Released | Backup schedules, retention policies, failure notifications, permanent private CA support, and HTTPS deployment templates |
| Workspace, Account Center, Catalog, safe delete, and security hardening | `v0.4.0` | Released | Collapsible desktop sidebar, Account Center, cross-cluster Backup Catalog and `/tasks` split with async live status, manual Delete Backup UI modal and fail-closed backend, `TRUSTED_PROXIES` rate-limit validation, and Keystone/Cinder HTTP `3xx` redirect rejection |
| Hybrid UI/API foundation, pooling, and four findings | `v0.5.0` | Released | Flask REST `/api/v1` with OpenAPI 3.1, static React/TS/Vite view at `/app/volumes` (Tailwind CSS, shadcn/ui), HTTP connection pooling, and four findings: neutral login, all-cluster inventory, menu consistency, and `Deletion in progress` vs `Result unknown` separation (#44) |
| Multi-arch Docker build fix | `v0.5.1` | Released | Runs Docker `frontend-builder` stage on `BUILDPLATFORM` for multi-arch image builds (#46) |
| OpenStack MVP (VM Recovery & DR Drills) | `v0.6.0` | Active target | Whole OpenStack VM Recovery (boot-from-volume rebuilds) and approved, time-limited DR boot drills, including boot drill timeout |
| Transfer engine / replication (conditional) | `v0.6.x` (proposed, post-`v0.6.0`) | Not locked | Native-first evaluation: keep Cinder Backup for backup/restore; assess RBD Mirror (async Ceph-to-Ceph replication when compatible) and `export-diff`/`import-diff` (planned migration) as the Ceph RBD foundation. Evaluate a Rust + Tokio transfer engine only for measured gaps not met by official provider APIs, native storage, or mature OSS tools |
| Proxmox VE & PBS + migration track | Post-`v0.6.0` (proposed) | Not locked | Proxmox VE and Proxmox Backup Server backup and recovery, paired with the parallel migration track |
| Linux Agent + migration and assurance | Post-`v0.6.0` (proposed) | Not locked | Optional in-guest Linux agent, cross-platform migration workflows, and assurance |
| Harvester HCI | Post-`v0.6.0` (proposed) | Not locked | Harvester HCI backup, recovery, and migration support |
| Apache CloudStack | Post-`v0.6.0` (proposed) | Not locked | Apache CloudStack backup, recovery, and migration support |
| MicroCloud, LXD & Incus | Post-`v0.6.0` (proposed, unversioned) | Not locked | Phased full-platform targets (no version assigned): inventory, backup/restore, DR drills, and migration assessment (source/destination) tracked separately for VMs and system containers. MicroCloud uses LXD for workloads (evaluate storage/network per deployment); covers LXD standalone/cluster; Incus requires separate API and capability validation |
| VMware Exit (one-way migration, source-only) | `v0.7.x`–`v0.9.x` (proposed) | Not locked | One-way migration from VMware as source only, with assessment starting after the Ceph RBD `v0.6.x` foundation: OpenStack (`v0.7.x`), Proxmox VE (`v0.8.x`), Harvester HCI and Apache CloudStack (`v0.9.x`). No VMware destinations and no native VMware backup, restore, or DR; not currently supported |
| Production Readiness | `v1.0.0` | Not locked | Operational hardening, stability validation, and production readiness milestones |
| Deferred | Demand-driven | Deferred | `3-2-1-1-0` compliance scorecard and premature provider refactoring before a second provider is started |

### Now

- Record an end-to-end Cinder backup, restore, volume inventory, and manual deletion check on `v0.5.1` in an isolated OpenStack lab. Use a disposable source volume with known test data, verify the restored volume contents, and record elapsed time and cleanup.
- Plan and implement `v0.6.0` whole OpenStack VM Recovery and timed DR boot drills.

### v0.3.0 (released): Scheduled Backups, Retention, Alerts, Private CA, and HTTPS

- UTC cron schedules create one backup task per schedule, volume, and slot. If another schedule or manual backup is active on that cluster and volume, the due schedule waits and runs its latest slot afterward; an active backup from the same schedule skips the duplicate slot.
- Age and copy limits apply to scheduled backups with an assigned policy. Retention preserves manual backups and each schedule's newest available backup and chain.
- Webhook, Slack, and email alerts report failed or unverified backup and restore tasks using redacted summaries.
- Backup Policies sits alongside the Restore, DR Topology, and Incident Monitoring views. See the [policy worker design](high-level-design.md#protect-v030).
- Permanent private CA support (`docker-compose.ca.yml` read-only mount and `REQUESTS_CA_BUNDLE` validation in `OpenStackClient`) that survives container rebuilds without disabling TLS verification.
- HTTPS reverse-proxy deployment templates (`docs/templates/Caddyfile.example` and `docs/templates/nginx.conf.example`) with `SESSION_COOKIE_SECURE=1`.

### v0.4.0 (released)

All `v0.4.0` features and security fixes are released at tag `v0.4.0` (`135653f`) on the Flask/Jinja2 baseline:

- Collapsible desktop sidebar and tooltip rail with per-user preference (PR #32, polished in PR #34).
- Account Center with profile management, avatar upload, password change, and `session_version` invalidation (PR #34, migration `20270102_4b_user_account_center`).
- Cross-cluster Backup Catalog (`/backups`) split from `/tasks` with server-side filters, created-date sorting, and async live status checks with failure cooldowns (PR #35, follow-ups in PR #38).
- `TRUSTED_PROXIES` right-to-left `X-Forwarded-For` validation for login and account rate limits (PR #36).
- Manual Delete Backup fail-closed backend (PR #37, migration `20270102_5b_delete_intent` from `20270102_4b_user_account_center`): shared `OpenStackClient.delete_backup()`, persisted `(cinder_endpoint, project_id)` scope binding, strict `backups_links`/`backup_links` inventory verification, live sibling proof, shared advisory locking across policy/cluster mutations, single-transaction intent commit, `session_version` re-check, downgrade guard, and absence-verified reconciliation (no time-based clear endpoint).
- Manual Delete Backup admin-only UI modal in the `/backups` catalog detail panel with exact UUID confirmation and side-by-side comparison against `Remove from history`, plus PR #35 catalog follow-ups (PR #38).
- HTTP `3xx` redirect rejection (`allow_redirects=False`) across Keystone authentication and all Cinder requests so credentials and tokens are never forwarded to redirect targets (PR #39).

### v0.5.0 (released): UI/API Foundation, Pooling, and Four Findings

Released at tag `v0.5.0` (`abdd32d`, PR #44):

- Process-wide bounded lease-based credential- and CA-isolated `requests.Session` pooling with an atomic **active + creating + idle** cap (`MAX_POOL_SESSIONS_TOTAL=24`, `MAX_IDLE_SESSIONS_PER_KEY=6`, idle TTL `300s`, non-blocking `release()`, fork-safe reset) paired with a bounded shared inventory executor (`VOLUME_FETCH_EXECUTOR_MAX_WORKERS=12`, `VOLUME_FETCH_MAX_QUEUED=12`, `VOLUME_FETCH_MAX_INFLIGHT=24` reserved before `executor.submit()`).
- Parallel all-cluster default Volume Inventory (`/volumes` and `/api/v1/volumes`) with a single shared deadline, sanitized partial-failure retry, and explicit `cluster_id` validation returning `404 cluster_not_found` even when zero clusters are registered.
- REST `/api/v1` with OpenAPI 3.1 (`/api/v1/openapi.json`), cookie session auth (`401` before CSRF `400`), server-side RBAC, and consistent `get_client_ip()` audit logging.
- Static React + TypeScript + Vite view at `/app/volumes` built with Tailwind CSS (`preflight: false`), shadcn/ui reusable components (`Button`, `Badge`, `Card`, `Alert`, `Input`, `Select`), and `lucide-react` icons pinned by `frontend/package-lock.json` (`npm ci`, no Node.js runtime container).
- Four operational findings: neutral login copy without OpenStack branding, all-cluster default inventory, menu consistency and unified **Add channel** `<dialog>` modal in Backup Policies, and `Deletion in progress` (5s poll on live Cinder `deleting`) separated from `Result unknown`.
- Non-root container user remains a follow-up hardening item.

### v0.5.1 (released): Docker Multi-Arch Build Fix

Released at tag `v0.5.1` (`dcad19f`, PR #46 `2a40f04`):

- Runs the Docker `frontend-builder` stage on `$BUILDPLATFORM` so multi-architecture image builds run frontend compilation natively on the build host.

### v0.6.0 (active target, not yet released): OpenStack VM Recovery and Timed DR Drills

- OpenStack VM-level recovery for boot-from-volume VMs using composite recovery points: Nova metadata (flavor, availability zone, keypair, metadata, tags, config drive), Neutron definitions (ports, subnets, security groups, and rules without copying raw source UUIDs), and Cinder backups per attached volume (distinguishing root `boot_index=0` from data volumes).
- Operator-reviewed mapping of flavor, availability zone, keypair, networks, subnets, ports, and security groups. Missing disks, low quota, invalid mappings, or incompatible backup storage stop the run before anything is created.
- Nine-stage idempotent recovery workflow that persists destination resource IDs after each stage so worker restarts do not create duplicates:
  `queued -> validating_mappings -> restoring_root_volume -> restoring_data_volumes -> creating_security_groups -> creating_ports -> creating_server -> attaching_data_volumes -> validating_server -> succeeded`.
- Recovered VMs are validated as `SHUTOFF` with no floating IP attached. Overwriting an existing root volume requires explicit operator confirmation.
- Boot drill on an isolated network that starts only after operator approval, stops the VM (`os-stop` to `SHUTOFF`) when the configured **boot drill timeout** is reached and marks the drill report as unfinished, records rebuild and boot durations, and cleans up only the resources it created.
- Cross-cluster VM recovery has the same requirement as volume restore: both clusters must use a shared or compatible backup backend.
- Not included: ephemeral disks, moving floating IPs, and automatic failover.

### Hardening and Operator Polish

Considered after 3 OpenStack operators validate the `v0.6.0` workflow in lab environments. These items have no locked release number or date:

- `task_events` append-only history table and structured error columns on `tasks` (`failed_http_status`, `failed_cluster_id`, kept cluster-scoped until a second provider exists).
- `MultiFernet` credential key rotation for `CLUSTER_CREDENTIALS_KEY`.
- Non-root container user in `docker/Dockerfile` and CI dependency hardening (`pip-audit` checks and pinned `requirements.lock`).
- Three-step restore wizard (`1. Select recovery point` -> `2. Map destination and validate` -> `3. Confirm and restore`) with overwrite and consistency warnings.
- Offline Recovery Kit export containing addresses, recovery point metadata, cluster mappings, and manual recovery steps without secrets, gated by admin re-authentication.
- Encrypted configuration snapshot (`config.json`) to rebuild `ops-dras` at a DR site.
- Scheduled recurring DR drills.

### Two Parallel Post-v0.6.0 Tracks (Proposed, Not Locked)

After `v0.6.0`, development follows two parallel tracks without locked dates or version numbers. The backup and native DR platform order stays fixed and excludes **VMware Support** (no VMware destinations and no native VMware backup, restore, or DR): **OpenStack -> Proxmox VE & PBS -> Linux Agent -> Harvester HCI -> Apache CloudStack**.

- **Backup track:**
  1. **Proxmox VE & PBS:** backup and VM recovery across Proxmox VE clusters and Proxmox Backup Server (PBS) with node, storage, and network mapping.
  2. **Linux Agent:** optional in-guest Linux agent for file-level, database, and Docker volume recovery and application-consistent quiescing.
  3. **Harvester HCI:** KubeVirt and Longhorn backup and recovery support.
  4. **Apache CloudStack:** backup and recovery support for CloudStack workloads.
  5. **Production Readiness (`v1.0.0`, target not locked):** operational hardening, long-running stability validation, and runbook verification.
- **Migration track:**
  1. **OpenStack cross-site replication and migration (`v0.6.x` Ceph RBD foundation proposed, not yet available):** keep **backup** (point-in-time recovery via Cinder Backup) separate from **replication** (continuous or periodic async copy). Evaluate **RBD Mirror** for async Ceph-to-Ceph replication when both clusters are compatible, and **`export-diff`/`import-diff`** for planned migration cutovers. Consider a Rust + Tokio transfer engine only for measured gaps not covered by official provider APIs, native storage features, or mature OSS tools.
  2. **Proxmox VE:** bidirectional migration workflows following Proxmox backup readiness.
  3. **Harvester HCI:** source and destination migration using explicit network and storage maps.
  4. **Apache CloudStack:** source and destination migration with isolation and integrity verification.
  5. **Bulk migration and assurance (not locked):** multi-VM waves, automated validation, rollback playbooks, and assurance reporting.

#### VMware Exit (One-Way Migration, Source-Only: Planned, Not Locked)

Only **VMware Support** (VMware as a backup, restore, or DR destination and native VMware backup, restore, or DR) is excluded from `ops-dras`. **VMware Exit** is a separate, planned one-way migration track using **VMware strictly as a source**. It is not currently supported and does not change the [Support Matrix](support-matrix.md).

- **Prerequisite:** assessment starts after the planned Ceph RBD foundation (`v0.6.x`, provisional). Existing backup and migration track priorities remain unchanged.
- **Planned target waves (provisional, not locked):**
  - **VMware -> OpenStack:** `v0.7.x` (proposed)
  - **VMware -> Proxmox VE:** `v0.8.x` (proposed)
  - **VMware -> Harvester HCI and Apache CloudStack:** `v0.9.x` (proposed)
- **Out of scope:** VMware as a destination (including migrating back to VMware), native VMware backup, restore, or DR, and any claim of current VMware support.

#### MicroCloud, LXD, and Incus (Phased Full-Platform Targets: Unversioned, Not Locked)

**MicroCloud**, **LXD**, and **Incus** are added as phased full-platform support targets with **no version numbers or dates assigned**. They do not alter the `v0.6.0` active scope, the planned Ceph RBD `v0.6.x` foundation, the **VMware Exit** routes, or the current [Support Matrix](support-matrix.md).

- **Platform scope and references:**
  - **MicroCloud** ([Canonical MicroCloud documentation](https://canonical.com/microcloud/docs/latest/)): uses **LXD** to run workloads. Actual storage and network backends (such as MicroCeph, MicroOVN, or other configured drivers) must be evaluated per deployment rather than assumed.
  - **LXD (standalone and cluster):** targeted directly for both standalone hosts and LXD clusters, independent of MicroCloud.
  - **Incus** ([Linux Containers Incus introduction](https://linuxcontainers.org/incus/introduction/)): separate platform requiring independent REST API and capability validation (auth, lifecycle, snapshot/backup, storage, and network handling).
- **Phased capability scope (tracked separately for VMs and system containers):**

| Capability | Virtual machines (VMs) | System containers |
| --- | --- | --- |
| Inventory | Discover VM instances, attached disks, storage pools, networks, and cluster/host placement | Discover system container instances, root/custom volumes, storage pools, networks, and cluster/host placement |
| Backup & restore | Backup and restore VM instances and disks with explicit destination storage and network mapping | Backup and restore system container instances and volumes with explicit destination storage and network mapping |
| DR drills | Approved, isolated, time-limited VM boot drills with cleanup and separate rebuild/boot timing | Approved, isolated, time-limited container start drills with cleanup and separate rebuild/start timing |
| Migration assessment (source / destination) | Assess VM export/import, downtime, storage/network mapping, and rollback separately as source and destination | Assess system container export/import, kernel compatibility, storage/network mapping, and rollback separately as source and destination |

- **Explicit non-assumptions:**
  - Do **not** assume container-to-VM or VM-to-container conversion.
  - Do **not** assume interoperability between MicroCloud, LXD, Incus, or other platforms before explicit validation.
  - Do **not** add MicroCloud, LXD, or Incus as additional **VMware Exit** target routes.

*These tracks reflect current direction and may adjust based on lab validation and operator demand. No dates or post-`v0.6.0` version numbers are locked.*

### Deferred Until There Is User Demand

These items are not in active development:

- `3-2-1-1-0` compliance scorecard with active immutability verification.
- `app/providers/` and `app/domains/` refactor, `clusters -> providers` schema migration, `PlatformProvider` capability contracts, and shared contract tests. Do this refactor only when a second platform provider is actually going to be built.
- Unified multi-platform restore UI and other platforms outside the listed roadmap order.

## Security Principles

- Never commit secrets, OpenStack credentials, private certificates, database dumps, or deployment state to the repository.
- Keep cluster credentials encrypted in PostgreSQL and keep database backups separated from `.env`.
- Keep TLS verification enabled; use mounted private CA bundles instead of disabling certificate checks.
- Keep HTTP `3xx` redirects disabled across provider calls and outbound webhooks.
- Exclude secrets from offline recovery exports when that feature is added, and require admin re-authentication before re-downloading them.
