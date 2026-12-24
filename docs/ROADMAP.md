# ops-dras Roadmap

`ops-dras` is an OpenStack disaster recovery portal (`v0.2.1`) built with Python 3.12, Flask, Gunicorn, SQLAlchemy, Alembic, PostgreSQL 16, and a persistent queue worker. Near-term releases focus exclusively on OpenStack backup, recovery, and lab validation rather than multi-platform expansion.

## MVP Goal and Validation Target

- **MVP goal:** an OpenStack operator can schedule backups and prove one critical VM recovers on another cluster, with recorded recovery time.
- **Validation target:** 3 OpenStack operators running `ops-dras` in their own labs.

## Current Baseline

Version `v0.2.1` already supports multi-cluster OpenStack configuration (password or Application Credential authentication), Full/Incremental/Automatic Cinder volume backups, same-cluster and cross-cluster volume restores (`export_record -> import_record -> restore` over a shared or compatible backup backend), encrypted cluster secrets, RBAC, CSRF protection, audit logging, retry backoff, and duplicate protection for active tasks.

Merged on `main` after `v0.2.1`:

- Mocked `_run_restore` integration tests for same-cluster and cross-cluster restore paths (`tests/integration/test_restore_worker.py`, commit `74e8441`).
- CI pytest coverage reporting via `pytest-cov` (`.github/workflows/ci.yml`, commit `74e8441`).
- Restore completion tracking (`waiting_restore` stage, destination volume and backup status polling, `RESTORE_POLL_TIMEOUT` default `7200`s counted from `restore_requested_at` with resume grace window `OPENSTACK_TIMEOUT + 3 * BACKUP_POLL_INTERVAL`, max 5 consecutive HTTP `401` retries before `restore_auth_failed`, delayed `restore.succeeded` audit log, `task.unverified` for uncertain outcomes, cancel guard after acceptance, and atomic completion writes). Operational limits: single-worker only (long restores hold the queue up to `RESTORE_POLL_TIMEOUT`), and stop the worker plus finish active restores before `alembic downgrade` below `20261222_04`.
- Restore safety and Protection reliability: server-enforced overwrite confirmation matching `dest_volume_id` with audit logging, restore actions consolidated on Protection (Tasks links to Protection), database-backed recovery-point search/pagination with escaped LIKE wildcards, per-cluster `RECOVERY_CHECK_TIMEOUT` (default `5`s) without retry loops on unreachable clusters, visible `Not found`/`Not checked`/non-available states, deletion protection for succeeded backup tasks, submit-button guard respecting `defaultPrevented` and `pageshow`, string-safe `bootable` label, and live removal of stale task cancel/delete controls.
- Protection and Tasks UI redesign (Stages 1 and 2): `DESIGN.md`, contrast-safe CSS tokens and reusable Jinja macros, explicit Protection selection with no auto-pick defaults, `target_mode` validation and real cluster failure reasons, `VOLUME_LIST_TIMEOUT` (default `12`s) with auth capped by `RECOVERY_CHECK_TIMEOUT`, Tasks `Overview`/`Needs attention`/`In progress`/`Finished` tabs with superseded failed backup handling, `Result unknown` cards, `dest_volume_name` migration (`20261224_05`), worker-truthful `<ol>` stages, 4s HTML fragment refresh with visibility pause and session-expiry handling, year-aware `fmt_utc`, active nav marker, and accessible flash live regions.

## Planned Architecture Through v0.4.0

```mermaid
flowchart LR
    operator[Operator / Browser]
    web[Flask / Gunicorn Web]
    db[(PostgreSQL 16<br/>users, clusters, tasks,<br/>audit log<br/>planned: schedules, VM DR)]
    worker[Persistent Queue Worker]
    cinder[OpenStack Cluster<br/>Keystone + Cinder]
    vm[OpenStack Nova + Neutron<br/>VM metadata, ports, security groups]
    notify[Failure Notifications<br/>Webhook, Slack, email]

    operator -->|HTTP| web
    web <--> db
    worker <--> db
    web -->|Inventory and connection checks| cinder
    worker -->|Current: volume backup and restore| cinder
    worker -.->|Planned v0.4.0: VM recovery| vm
    worker -.->|Planned v0.3.0: failure alerts| notify
```

Solid arrows show functionality that exists today. Dashed arrows show planned OpenStack work for `v0.3.0` and `v0.4.0`.

## Roadmap

| Stage | Target | Focus |
| --- | :---: | --- |
| Now | Pre-`v0.3.0` | Apache-2.0 license, ready-to-run GHCR quick start, and real lab restore demo |
| Automated backups and basics | `v0.3.0` | Backup schedules, retention policies, failure notifications, permanent private CA support, and an HTTPS deployment template |
| OpenStack MVP | `v0.4.0` | Whole-VM boot-from-volume recovery and simple timed DR drills |
| Post-MVP hardening and polish | `v0.5.0+` | Operator polish and hardening after validation with 3 OpenStack operators |
| Deferred | Demand-driven | Proxmox VE, in-guest VM agent, `3-2-1-1-0` scorecard, and `app/providers/` refactor |

### Now

- Publish the repository under Apache-2.0 (`LICENSE`, `NOTICE`, and contributor terms).
- Add a ready-to-run quick start using prebuilt GHCR images (`ghcr.io/sulaimantok/ops-dras`).
- Record a real end-to-end backup and restore demo in a lab environment.

### v0.3.0: Scheduled Backups, Retention, Alerts, Private CA, and HTTPS

- Backup schedules using cron policies for OpenStack volumes.
- Backup retention policies that prune expired scheduled backups by age or count.
- Failure notifications via webhook, Slack, or email when backup or restore tasks fail.
- Permanent private CA support (`REQUESTS_CA_BUNDLE` or host CA mount) that survives container rebuilds without disabling TLS verification.
- HTTPS reverse-proxy deployment template with `SESSION_COOKIE_SECURE=1`.

### v0.4.0: OpenStack VM Recovery and Timed DR Drills

- OpenStack VM-level recovery for boot-from-volume VMs using composite recovery points: Nova metadata (flavor, availability zone, keypair, metadata, tags, config drive), Neutron definitions (ports, subnets, security groups, and rules without copying raw source UUIDs), and Cinder backups per attached volume (distinguishing root `boot_index=0` from data volumes).
- Nine-stage idempotent recovery workflow that persists destination resource IDs after each stage so worker restarts do not create duplicates:
  `queued -> validating_mappings -> restoring_root_volume -> restoring_data_volumes -> creating_security_groups -> creating_ports -> creating_server -> attaching_data_volumes -> validating_server -> succeeded`.
- Recovered VMs default to `SHUTOFF` with no floating IP attached. Overwriting an existing root volume requires explicit operator confirmation.
- Simple DR drill to an isolated target that verifies recovery end to end and records recovery duration.

### Post-MVP Hardening and Operator Polish (v0.5.0+)

Planned after 3 OpenStack operators validate the `v0.4.0` workflow in lab environments:

- `task_events` history table and structured error columns on `tasks` (`failed_http_status`, `failed_cluster_id`, kept cluster-scoped until a second provider exists).
- `MultiFernet` credential key rotation for `CLUSTER_CREDENTIALS_KEY`.
- CI dependency hardening (`pip-audit` checks and pinned `requirements.lock`).
- Three-step restore wizard (`1. Select recovery point` -> `2. Map destination and validate` -> `3. Confirm and restore`) with overwrite and consistency warnings.
- Offline Recovery Kit export containing addresses, recovery point metadata, cluster mappings, and manual recovery steps without secrets, gated by admin re-authentication.
- Encrypted configuration snapshot (`config.json`) to rebuild `ops-dras` at a DR site.
- Scheduled recurring DR drills and operational stabilization toward `v1.0.0`.

### Deferred Until There Is User Demand

These items are not in active development and will be revisited only after real OpenStack usage confirms demand:

- Proxmox VE support (`vzdump` and Proxmox Backup Server).
- In-guest VM agent for application-level backups and quiesce hooks.
- `3-2-1-1-0` compliance scorecard with active immutability verification.
- `app/providers/` and `app/domains/` refactor, `clusters -> providers` schema migration, `PlatformProvider` capability contracts, and shared contract tests. Do this refactor only when a second platform provider is actually going to be built.
- Unified multi-platform restore UI and additional platforms (such as Kubernetes/Velero, libvirt/KVM, or VMware vSphere).

## Security Principles

- Never commit secrets, OpenStack credentials, private certificates, database dumps, or deployment state to the repository.
- Keep cluster credentials encrypted in PostgreSQL and keep database backups separated from `.env`.
- Keep TLS verification enabled; use mounted private CA bundles instead of disabling certificate checks.
- Exclude secrets from offline recovery exports when that feature is added, and require admin re-authentication before re-downloading them.
