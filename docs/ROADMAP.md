# ops-dras Roadmap

**ops-dras** | Open-source Disaster Recovery & Migration Platform

Open-source backup, disaster recovery, and workload migration orchestration.

Today (`v0.3.0` released baseline), `ops-dras` backs up and restores OpenStack Cinder volumes with Python 3.12, Flask, Gunicorn, SQLAlchemy, Alembic, PostgreSQL 16, and a persistent queue worker. Phase 4A to 5B are targeted for `v0.4.0` (not yet released; only the Phase 5B manual delete backend API is implemented for review). Whole VM recovery and timed DR drills are targeted for `v0.5.0` (not yet released). Broader migration capabilities and other platforms are planned under [long-term direction](#long-term-direction) and are not yet available. Versions after `v0.5.0` are undecided.

## MVP Goal and Validation Target

- **MVP goal:** an OpenStack operator can schedule backups and prove one critical VM recovers on another cluster, with recorded recovery time.
- **Validation target:** 3 OpenStack operators running `ops-dras` in their own labs.

## Current Baseline

Version `v0.2.4` supports multi-cluster OpenStack configuration (password or Application Credential authentication), Full/Incremental/Automatic Cinder volume backups, same-cluster and cross-cluster volume restores (`export_record -> import_record -> restore` over a shared or compatible backup backend), encrypted cluster secrets, RBAC, CSRF protection, audit logging, retry backoff, and duplicate protection for active tasks.

Added from `v0.2.2` to `v0.2.4`:

- Mocked `_run_restore` integration tests for same-cluster and cross-cluster restore paths (`tests/integration/test_restore_worker.py`, commit `74e8441`).
- CI pytest coverage reporting via `pytest-cov` (`.github/workflows/ci.yml`, commit `74e8441`).
- Apache-2.0 license, third-party notices, and a quick start using published GHCR images.
- Restore completion tracking (`waiting_restore` stage, destination volume and backup status polling, `RESTORE_POLL_TIMEOUT` default `7200`s counted from `restore_requested_at` with resume grace window `OPENSTACK_TIMEOUT + 3 * BACKUP_POLL_INTERVAL`, max 5 consecutive HTTP `401` retries before `restore_auth_failed`, delayed `restore.succeeded` audit log, `task.unverified` for uncertain outcomes, cancel guard after acceptance, and atomic completion writes). At that release: single-worker only (long restores hold the queue up to `RESTORE_POLL_TIMEOUT`), and stop the worker plus finish active restores before `alembic downgrade` below `20261222_04`.
- Restore safety and Protection reliability: server-enforced overwrite confirmation matching `dest_volume_id` with audit logging, restore actions consolidated on Protection (Tasks links to Protection), database-backed recovery-point search/pagination with escaped LIKE wildcards, per-cluster `RECOVERY_CHECK_TIMEOUT` (default `5`s) without retry loops on unreachable clusters, visible `Not found`/`Not checked`/non-available states, deletion protection for succeeded backup tasks, submit-button guard respecting `defaultPrevented` and `pageshow`, string-safe `bootable` label, and live removal of stale task cancel/delete controls.
- Protection and Tasks UI redesign: contrast-safe CSS tokens and reusable Jinja macros, explicit Protection selection with no auto-pick defaults, `target_mode` validation and real cluster failure reasons, `VOLUME_LIST_TIMEOUT` (default `12`s) with auth capped by `RECOVERY_CHECK_TIMEOUT`, Tasks `Overview`/`Needs attention`/`In progress`/`Finished` tabs with superseded failed backup handling, `Result unknown` cards, `dest_volume_name` migration (`20261224_05`), worker-truthful `<ol>` stages, 4s HTML fragment refresh with visibility pause and session-expiry handling, year-aware `fmt_utc`, active nav marker, and accessible flash live regions.

## Planned Architecture Through v0.5.0

<img src="diagrams/roadmap-architecture.svg" alt="Planned architecture: today the web app and worker share PostgreSQL and talk to Keystone and Cinder. Dashed boxes show planned work: failure alerts by webhook, Slack, or email in v0.3.0, and VM recovery through Nova and Neutron in v0.5.0. PostgreSQL will also store schedules and VM recovery data.">

Solid arrows show functionality that exists today. Dashed arrows show planned OpenStack work. [High-Level Design](high-level-design.md) shows the [current](high-level-design.md#current-workflow) and [target](high-level-design.md#target-workflow) workflows separately.

## Roadmap

| Stage | Target | Focus |
| --- | :---: | --- |
| Now | Pre-`v0.3.0` | Restore worker reliability and a real Cinder backup/restore demo |
| Automated backups and basics | `v0.3.0` (released) | Backup schedules, retention policies, failure notifications, permanent private CA support, and an HTTPS deployment template |
| Workspace, Account Center, and safe delete | `v0.4.0` (not yet released) | Phase 4A to 5B: collapsible desktop sidebar, Account Center, Backup Catalog split with async live status, and manual Delete Backup (Phase 5B backend API implemented for review; UI pending) |
| OpenStack MVP | `v0.5.0` (not yet released) | Automatic rebuild of a whole boot-from-volume VM (root and data disks, ports, security groups) and approved, time-limited boot drills |
| Hardening and polish | Not scheduled | Operator polish and hardening after validation with 3 OpenStack operators (version undecided) |
| Long-term direction | Not scheduled | DR and migration between OpenStack sites, VMware to OpenStack, Proxmox VE, and an agent per VM |
| Deferred | Demand-driven | `3-2-1-1-0` scorecard and `app/providers/` refactor |

### Now

- Restore worker hardening: the worker fences Cinder restore submission, recovers abandoned PostgreSQL claims, and keeps the backup queue moving during restore monitoring.
- Record an end-to-end Cinder backup and restore demo in an isolated OpenStack
  lab. Use a disposable source volume with known test data, verify the restored
  volume contents, and record elapsed time and cleanup.

### v0.3.0: Scheduled Backups, Retention, Alerts, Private CA, and HTTPS

- UTC cron schedules create one backup task per schedule, volume, and slot.
  If another schedule or manual backup is active on that cluster and volume, the
  due schedule waits and runs its latest slot afterward; an active backup from
  the same schedule skips the duplicate slot.
- Age and copy limits apply to scheduled backups with an assigned policy. Retention
  preserves manual backups and each schedule's newest available backup and chain.
- Webhook, Slack, and email alerts report failed or unverified backup and restore
  tasks using redacted summaries.
- Backup Policies sits alongside the Restore, DR Topology, and Incident
  Monitoring views.
  See the [policy worker design](high-level-design.md#protect-v030).
- Permanent private CA support (`docker-compose.ca.yml` read-only mount and `REQUESTS_CA_BUNDLE` validation in `OpenStackClient`) that survives container rebuilds without disabling TLS verification.
- HTTPS reverse-proxy deployment templates (`docs/templates/Caddyfile.example` and `docs/templates/nginx.conf.example`) with `SESSION_COOKIE_SECURE=1`.

### v0.4.0 (planned, not yet released): Phase 4A to 5B

- Phase 4A: collapsible desktop sidebar and tooltip rail (merged on `main` via #32).
- Phase 4B: Account Center profile, avatar, password change, and session invalidation (merged on `main` via #34).
- Phase 5A: Backup Catalog split from Tasks with server-side filters and async live status (merged on `main` via #35).
- Phase 5B: manual Delete Backup (`POST /backups/<cluster_id>/<backup_id>/delete`,
  migration `20270102_5b_delete_intent` from `20270102_4b_user_account_center`).
  The backend API is implemented for review with shared
  `OpenStackClient.delete_backup()`, persisted `(cinder_endpoint, project_id)`
  scope binding, strict `backups_links`/`backup_links` inventory verification,
  live sibling proof, shared advisory locking across policy/cluster mutations,
  single-transaction intent commit, `session_version` re-check, downgrade guard,
  and absence-verified reconciliation (no time-based clear endpoint). The
  Phase 5B Delete Backup UI modal remains pending.

### v0.5.0 (planned, not yet released): OpenStack VM Recovery and Timed DR Drills

- OpenStack VM-level recovery for boot-from-volume VMs using composite recovery points: Nova metadata (flavor, availability zone, keypair, metadata, tags, config drive), Neutron definitions (ports, subnets, security groups, and rules without copying raw source UUIDs), and Cinder backups per attached volume (distinguishing root `boot_index=0` from data volumes).
- Operator-reviewed mapping of flavor, availability zone, keypair, networks, subnets, ports, and security groups. Missing disks, low quota, invalid mappings, or incompatible backup storage stop the run before anything is created.
- Nine-stage idempotent recovery workflow that persists destination resource IDs after each stage so worker restarts do not create duplicates:
  `queued -> validating_mappings -> restoring_root_volume -> restoring_data_volumes -> creating_security_groups -> creating_ports -> creating_server -> attaching_data_volumes -> validating_server -> succeeded`.
- Recovered VMs are validated as `SHUTOFF` with no floating IP attached. Overwriting an existing root volume requires explicit operator confirmation.
- Boot drill on an isolated network that starts only after operator approval, stops at a set time limit, records rebuild and boot durations, and cleans up only the resources it created.
- Cross-cluster VM recovery has the same requirement as volume restore: both clusters must use a shared or compatible backup backend.
- Not included: ephemeral disks, moving floating IPs, and automatic failover.

### Hardening and Operator Polish

Considered after 3 OpenStack operators validate the `v0.5.0` workflow in lab environments. These items have no release number yet:

- `task_events` history table and structured error columns on `tasks` (`failed_http_status`, `failed_cluster_id`, kept cluster-scoped until a second provider exists).
- `MultiFernet` credential key rotation for `CLUSTER_CREDENTIALS_KEY`.
- CI dependency hardening (`pip-audit` checks and pinned `requirements.lock`).
- Three-step restore wizard (`1. Select recovery point` -> `2. Map destination and validate` -> `3. Confirm and restore`) with overwrite and consistency warnings.
- Offline Recovery Kit export containing addresses, recovery point metadata, cluster mappings, and manual recovery steps without secrets, gated by admin re-authentication.
- Encrypted configuration snapshot (`config.json`) to rebuild `ops-dras` at a DR site.
- Scheduled recurring DR drills.

### Long-Term Direction

The goal is to protect, move, and recover workloads between sites, and to show proof that recovery works. These are directions, not commitments. They have no release number or date, and the order depends on lab results and user demand.

- **OpenStack to OpenStack:** disaster recovery and planned migration between sites. Switching production over needs operator approval, a verified final copy, and proof that the source can no longer write.
- **VMware to OpenStack:** migration with resource mapping and guest changes made only on a working copy, so the original copy stays intact.
- **Proxmox VE:** backup and VM recovery between clusters, with mapping for nodes, storage, and networks.
- **Agent per VM:** an optional agent inside the guest for file recovery and application-consistent backups.

### Deferred Until There Is User Demand

These items are not in active development:

- `3-2-1-1-0` compliance scorecard with active immutability verification.
- `app/providers/` and `app/domains/` refactor, `clusters -> providers` schema migration, `PlatformProvider` capability contracts, and shared contract tests. Do this refactor only when a second platform provider is actually going to be built.
- Unified multi-platform restore UI and other platforms, such as Kubernetes or libvirt/KVM.

## Security Principles

- Never commit secrets, OpenStack credentials, private certificates, database dumps, or deployment state to the repository.
- Keep cluster credentials encrypted in PostgreSQL and keep database backups separated from `.env`.
- Keep TLS verification enabled; use mounted private CA bundles instead of disabling certificate checks.
- Exclude secrets from offline recovery exports when that feature is added, and require admin re-authentication before re-downloading them.
