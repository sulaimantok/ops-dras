<p align="center">
  <img src="docs/images/logo.svg" alt="ops-dras" width="420">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/sulaimantok/ops-dras" alt="License: Apache-2.0"></a>
  <a href="https://github.com/sulaimantok/ops-dras/releases/latest"><img src="https://img.shields.io/github/v/release/sulaimantok/ops-dras" alt="Latest release"></a>
  <a href="https://github.com/sulaimantok/ops-dras/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/sulaimantok/ops-dras/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status on main"></a>
  <img src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12">
  <a href="https://github.com/sulaimantok/ops-dras/pkgs/container/ops-dras"><img src="https://img.shields.io/badge/image-amd64%20%7C%20arm64-555555?logo=docker&amp;logoColor=white" alt="Container image for amd64 and arm64"></a>
</p>

<p align="center">
  <b>ops-dras: Open-source Disaster Recovery &amp; Migration Platform</b><br>
  Open-source backup, disaster recovery, and workload migration orchestration.<br>
  Available today in <code>v0.5.1</code>: scheduled OpenStack Cinder backups with incremental-aware retention, cross-cluster Backup Catalog and manual Delete Backup, cross-cluster restore guards, all-cluster Volume Inventory with REST <code>/api/v1</code> (OpenAPI 3.1) and a React/TypeScript/Vite view at <code>/app/volumes</code>, credential- and CA-isolated HTTP session pooling, collapsible sidebar, Account Center, RBAC, redacted failure alerts, and proxy/redirect hardening. Full VM recovery, broader migration capabilities, multi-platform support, and a Linux agent are planned and not yet available.
</p>

<p align="center">
  <img src="docs/images/demo.gif" alt="Demo: on Backup and Recovery, select db-primary from region-a, choose region-b as the destination, hit the overwrite block on undersized web-root-standby, confirm db-standby by typing its name, follow live restore stages and DR Topology routes, inspect a Result unknown incident in Tasks, view the succeeded restore, and open Backup Policies" width="840">
</p>

<p align="center">
  <sub>The real app, running against a mock OpenStack API with made-up data. Real restores take longer.</sub>
</p>

## Why ops-dras

Cinder can already back up a volume and restore it on another cluster. Doing it
by hand means exporting a backup record from one cluster, importing it into the
other, starting the restore, and checking until it finishes.

ops-dras does those steps from one page and keeps a record of each run:

- **One place for every cluster.** Pick a volume in one cluster and a
  destination in another. No switching between credential files.
- **Success means finished.** A restore is marked `succeeded` only after Cinder
  reports both the volume and the backup as available. If the result is unclear,
  Tasks shows `Result unknown` and names what to check in OpenStack.
- **Work survives a restart.** Tasks are stored in PostgreSQL. After a worker
  restart, an accepted restore goes back to being monitored.

## How it works today

<img src="docs/diagrams/workflow-current.svg" alt="Current workflow: the operator picks a volume, ops-dras queues an Automatic, Full, or Incremental backup, and Cinder stores it. The backup becomes a recovery point. The operator picks a destination cluster and a new or existing volume. On the same cluster, Cinder restores the volume directly. For another cluster, the backup record is transferred first, and both clusters need compatible backup storage. The task ends with the volume ready, or needs attention when it failed or the result is unknown. Creating and starting a VM from the volume happens outside ops-dras.">

## Features

- **Backups:** Automatic by default, which uses incremental when a parent backup
  exists and full when it does not. You can also choose Full or Incremental.
- **Backup Policies:** UTC cron schedules queue one backup task per schedule,
  volume, and slot. Incremental-aware retention expires old scheduled copies by
  age or count while keeping manual backups and each schedule's newest available
  backup and dependency chain. Redacted failure alerts deliver independently
  over webhook, Slack, or email.
- **Backup Catalog and manual Delete Backup:**
  dedicated cross-cluster `/backups` catalog split from `/tasks` with
  server-side filters, sorting, and async live Cinder checks. The catalog
  detail panel provides an admin-only **Delete Backup** modal backed by
  `POST /backups/<cluster_id>/<backup_id>/delete`, requiring PostgreSQL, exact
  `confirm_backup_id` matching, CSRF (form field or `X-CSRF-Token`), the shared
  cluster advisory lock, live sibling availability proof, scope-bound strict
  inventory confirmation, and fail-closed safety guards. Ambiguous intents stay
  pending until confirmed absent (no time-based clear endpoint). Task history
  removal (`POST /tasks/<task_id>/delete`, with legacy alias
  `POST /backups/<task_id>/delete`) stays local only.
- **Volume Inventory, REST API v1, and React UI:** `/volumes` and
  `/app/volumes` query all configured clusters in parallel by default through a
  bounded shared executor with a shared deadline, per-cluster partial-failure
  isolation, and retry actions. Versioned REST endpoints under `/api/v1` expose
  an OpenAPI 3.1 contract (`/api/v1/openapi.json`) with cookie session auth
  (`401` before CSRF `400`), server-side RBAC, and `get_client_ip()` audit
  logging. The static React, TypeScript, and Vite view at `/app/volumes` uses
  Tailwind CSS (`preflight: false`) and shadcn/ui components bound to existing
  `style.css` tokens, with no Node.js runtime container.
- **Connection pooling and status clarity:** OpenStack calls reuse a
  process-wide bounded, lease-based `requests.Session` pool isolated by
  SHA-256 credential and CA bundle digests, with `trust_env=False`, cookie
  rejection, and redirects disabled. Backup deletion separates live Cinder
  `deleting` (`Deletion in progress`, 5s polling) from ambiguous timeouts
  (`Result unknown`). Login uses neutral copy without OpenStack branding, and
  Backup Policies uses a unified **Add channel** modal.
- **Restores:** choose a recovery point and destination in the Protection
  workspace. The restore plan shows source, target, and preflight status before
  submission.
- **Overwrite guards:** to replace an existing volume, type its name (or its
  volume ID when unnamed or duplicated). The target must be available and large
  enough for the backup; in-use, undersized, or unknown-size volumes are blocked
  in both the UI and the server.
- **Recovery points:** browse the UTC calendar, search by volume or backup ID,
  and filter by cluster. Points on the current page are checked against source
  Cinder. Deleted backups stay listed without a restore action. If a cluster
  cannot be reached, its backups are marked `Not checked`.
- **DR Topology and incident monitoring:** DR Topology plots observed backup and
  restore routes from stored tasks alongside session-scoped connection tests.
  Tasks separates runs into `Overview`, `Needs attention`, `In progress`, and
  `Finished` with a split incident detail panel, recorded worker stages, and a
  browser-local verification checklist for `Result unknown` restores.
- **Clusters, private CA, and HTTPS templates:** sign in with a password or an
  Application Credential, with cluster secrets encrypted in PostgreSQL. Mount a
  permanent read-only CA bundle with `docker-compose.ca.yml` and terminate TLS
  with the Caddy or Nginx templates in `docs/templates/`.
- **Access and Account Center:** admin, operator, and viewer roles, CSRF
  protection, an audit log, collapsible desktop sidebar with per-user
  preference, and Account Center (profile, avatar upload, password change with
  `session_version` invalidation).
- **Proxy and redirect hardening:**
  `TRUSTED_PROXIES` right-to-left `X-Forwarded-For` validation for login and
  account rate limits, and `allow_redirects=False` on Keystone authentication
  and all Cinder requests so credentials and tokens are never forwarded to
  redirect targets.

## High-level design

The web app checks access and saves tasks and policies. A queue worker picks up
backups and restores, and a policy worker handles UTC schedules, retention
checks, and failure notifications, so long jobs never block the page.

<img src="docs/diagrams/architecture.svg" alt="Architecture: the operator's browser talks to the web app over HTTP. The web app, worker, and policy worker share PostgreSQL. The web app reads inventory and runs checks against OpenStack, the worker runs backups and restores through Keystone and Cinder, and the policy worker handles UTC schedules, checks retention against Cinder, and sends redacted webhook, Slack, or email failure alerts.">

| Component | Responsibility |
| --- | --- |
| Web | Login, RBAC, CSRF, cluster configuration, inventory, policies UI, REST `/api/v1`, task creation, and monitoring |
| PostgreSQL | Persistent users, encrypted cluster configuration, task queue, backup policies, notification deliveries, and audit history |
| Worker | Claims queued jobs, executes backup/restore stages concurrently, retries transient failures, and records results |
| Policy Worker | Evaluates UTC backup schedules, enforces incremental-aware retention against Cinder, and sends redacted failure alerts |
| OpenStack | Keystone authentication and Cinder volume/backup operations |

See [High-Level Design](docs/high-level-design.md) for the current and target
workflows, the [operations workspace](docs/high-level-design.md#operations-workspace)
and [backup policies](docs/high-level-design.md#protect-v030) designs, and
[Operations and Protection](docs/operations.md) for the backup and restore flows
step by step.

## Quick start

You need Docker with Compose. This runs the published image on
`127.0.0.1:8080`, reachable only from the same machine.

1. Download the Compose file and the secret generator, then create `.env`:

   ```bash
   mkdir ops-dras && cd ops-dras
   curl -fsSLO https://raw.githubusercontent.com/sulaimantok/ops-dras/main/docker-compose.quickstart.yml
   curl -fsSLO https://raw.githubusercontent.com/sulaimantok/ops-dras/main/scripts/init_env.sh
   sh init_env.sh
   ```

   Startup rejects blank, short, default, or example placeholder values for
   `SECRET_KEY` (minimum 32 characters) and, on initial bootstrap when no admin
   account exists, `DEFAULT_ADMIN_PASSWORD` (minimum 12 characters). `init_env.sh`
   generates valid values for a fresh install without `.env`. For an existing
   installation, check that `.env` sets `OPS_DRAS_IMAGE_TAG` to your current
   version before downloading a newer Compose file. Without it, `up -d` upgrades
   to the new default and migrates the database. Follow
   [Prepare for upgrade](docs/deployment.md#prepare-for-upgrade) first.

2. Start PostgreSQL, the web app, and `worker`:

   ```bash
   docker compose -f docker-compose.quickstart.yml up -d
   ```

   The Compose file pins `ghcr.io/sulaimantok/ops-dras:0.5.1` by default via
   `OPS_DRAS_IMAGE_TAG` (not `latest`). Pass `--profile backup-policies` to run
   `policy-worker` alongside `worker`. Building from source with
   `docker-compose.yml` starts `postgres`, `ops-dras`, `worker`, and
   `policy-worker` together. The app runs `alembic upgrade head` before
   Gunicorn starts.

3. Open `http://localhost:8080` and sign in as `admin` with
   `DEFAULT_ADMIN_PASSWORD` from `.env`.

4. Add a cluster under **Clusters**, then create a backup under **Protection**.

[Deployment and Operations](docs/deployment.md) covers health checks, stopping,
upgrading, login problems on `localhost`, HTTPS, and building from source.

## Requirements

- Linux with Docker Engine 24 or newer, on amd64 or arm64.
- At least 2 vCPU, 2 GB RAM, and 10 GB of free disk.
- OpenStack clusters that this host can reach, with **Cinder Backup enabled**.
- An OpenStack user or Application Credential with volume and backup
  permissions.
- HTTPS in front of the portal for any access beyond `localhost`.

Recommended sizes and network rules are in
[Deployment and Operations](docs/deployment.md#requirements).

## Known limits

- **Worker concurrency.** Starting with migration `20270101_06`, each worker
  can run one backup and one restore at the same time. PostgreSQL supports
  multiple worker instances. SQLite supports a single worker process.
- **Cinder Backup is required.** ops-dras calls the Cinder backup API and has no
  storage of its own.
- **Restoring to another cluster needs shared backup storage.** Only the backup
  record is transferred, not the data. Both Cinder services must use the same or
  a compatible backup backend.
- **Volumes only.** It does not recover whole VMs, and it does not pause
  applications before backing up an attached volume.
- **Backup policies require PostgreSQL and a policy worker.** A separate
  `policy-worker` handles scheduling, retention, and alerts. Automatic deletion
  starts disabled (`RETENTION_DELETE_ENABLED=0`). Each schedule keeps its newest
  available backup and its dependency chain. See
  [Backup policies](docs/operations.md#backup-policies-v030).
- **Tested against a mocked OpenStack API.** Try a full backup and restore in
  your own lab before you depend on it.

## Documentation

- [High-Level Design](docs/high-level-design.md)
- [Support Matrix](docs/support-matrix.md)
- [Operations and Protection](docs/operations.md)
- [Deployment and Operations](docs/deployment.md)
- [Versioning and Releases](docs/releases.md)
- [Repository Structure](docs/repository-structure.md)
- [Roadmap](docs/ROADMAP.md)
- [Contribution Guide](docs/CONTRIBUTING.md)

## Roadmap

- **v0.3.0 (released):** Backup Policies in the Protection navigation adds UTC
  schedules, incremental-aware retention, and redacted failure alerts. The
  release also includes overwrite guards, DR Topology, incident monitoring,
  permanent private CA mounting, and Caddy and Nginx HTTPS reverse proxy
  templates.
- **v0.4.0 (released, Flask/Jinja2 baseline):** collapsible desktop sidebar
  (#32), Account Center with avatar upload and `session_version` invalidation
  (#34), cross-cluster Backup Catalog and `/tasks` split with async live status
  (#35, #38), `TRUSTED_PROXIES` rate-limit hardening (#36), fail-closed manual
  Delete Backup backend (#37) and admin-only Delete Backup UI modal (#38), and
  HTTP `3xx` redirect rejection on Keystone and Cinder requests (#39).
- **Approved architecture direction (Hybrid, native-first):** gradual React +
  TypeScript + Vite static UI (Tailwind CSS, shadcn/ui, no Node.js runtime
  container), Flask REST `/api/v1` with OpenAPI, Python workers, and
  PostgreSQL/SQLAlchemy/Alembic. `ops-dras` orchestrates and validates while
  preferring official provider APIs (keeping Cinder Backup for backup/restore),
  native storage features (such as RBD Mirror for compatible Ceph-to-Ceph
  replication), and mature OSS tools (`export-diff`/`import-diff` for planned
  migration). A Rust + Tokio transfer engine is optional and considered only for
  measured gaps still unmet; planned integrations are not yet available.
- **v0.5.0 (released):** Hybrid UI/API foundation (#44) adding a process-wide
  bounded lease-based credential- and CA-isolated `requests.Session` pool with a
  bounded shared inventory executor, default all-cluster Volume Inventory with
  shared deadline and partial-failure retry, REST `/api/v1` with OpenAPI 3.1,
  static React/TS/Vite view at `/app/volumes` using Tailwind CSS
  (`preflight: false`) and shadcn/ui components bound to existing `style.css`
  tokens (non-root container user remains a follow-up), neutral login, unified
  **Add channel** modal, `get_client_ip()` audit logging, and
  `Deletion in progress` vs `Result unknown` separation. See the
  [v0.5.0 foundation design](docs/high-level-design.md#hybrid-uiapi-foundation-v050-released).
- **v0.5.1 (released, current):** builds the Docker `frontend-builder` stage
  on `BUILDPLATFORM` for multi-arch image builds (#46).
- **v0.6.0 (active target, not yet released):** whole OpenStack VM Recovery
  (automatic rebuild of a boot-from-volume VM with its root and data disks,
  ports, and security groups, left `SHUTOFF` with no floating IP) and approved,
  time-limited DR boot drills on an isolated network (including boot drill
  timeout).
- **Post-v0.6.0 tracks (proposed, not locked):** parallel Backup and Migration
  tracks following OpenStack, Proxmox VE & PBS, Linux Agent, Harvester HCI,
  and Apache CloudStack. Native **VMware Support** (destinations and native
  backup/restore/DR) stays excluded; **VMware Exit** is a separate planned
  one-way migration track (VMware source-only, assessment after the Ceph RBD
  `v0.6.x` foundation: OpenStack `v0.7.x`, Proxmox VE `v0.8.x`, Harvester HCI
  and Apache CloudStack `v0.9.x`). **MicroCloud**, **LXD**
  (standalone/cluster), and **Incus** are planned unversioned phased
  full-platform targets (separate VM and system container scopes; no assumed
  container-to-VM conversion, interoperability, or extra VMware Exit routes).
  No post-`v0.6.0` version numbers or dates are locked, and none of these
  planned items are currently supported.

See the [target Hybrid architecture](docs/high-level-design.md#target-hybrid-architecture-approved-direction),
the [target workflow](docs/high-level-design.md#target-workflow), and the
[full roadmap](docs/ROADMAP.md).

## Contributing

Bug reports and pull requests are welcome. Start with the
[Contribution Guide](docs/CONTRIBUTING.md) for local setup, tests, and commit
style. Reports from people running ops-dras in an OpenStack lab are especially
useful right now.

Runtime data such as `.env`, PostgreSQL backups, local databases, caches, and
OpenTofu deployment state are intentionally excluded from the repository.

## License

Copyright 2026 Sulaiman (Sulaiman Al Farisi)

ops-dras is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for the full text, [NOTICE](NOTICE) for attribution details, and [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES) for bundled Python runtime package notices.
