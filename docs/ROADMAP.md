# ops-dras Roadmap

This document outlines the planned evolution of `ops-dras` (Ops-DRaaS: Operations Disaster Recovery as a Service) from an OpenStack Cinder DR portal (`v0.2.1`) into a multi-platform disaster recovery platform supporting OpenStack, Proxmox VE, and pluggable provider contracts for future platforms such as Kubernetes/Velero, libvirt/KVM, and VMware.

## Vision and Evolution

The repository keeps the `ops-dras` name so release history, SemVer tags, and published container images remain continuous. Rather than rewriting from scratch, the platform evolves incrementally on its existing stack: Python 3.12, Flask, Gunicorn, SQLAlchemy, Alembic, PostgreSQL 16, and the persistent queue worker.

## Two-Layer Protection Architecture

```mermaid
flowchart LR
    ui[Operator Browser / Wizard] --> web[Flask / Gunicorn Web]
    web <--> db[(PostgreSQL 16<br/>providers, tasks, task_events,<br/>recovery points, agents)]
    worker[Persistent Queue Worker] <--> db

    subgraph L1["Layer 1: Platform / Hypervisor DR (Agentless)"]
        os[OpenStack Driver<br/>Keystone, Cinder, Nova, Neutron]
        pve[Proxmox VE Driver<br/>PVE API, vzdump / PBS]
        fut[Future Providers<br/>K8s / libvirt / VMware]
    end

    subgraph L2["Layer 2: In-Guest Plugin (Opt-in)"]
        agent[ops-dras-agent<br/>DB dump, Docker volumes, files, hooks]
        restic[(restic Repo<br/>S3 / R2 / SFTP / rest-server / PBS)]
    end

    worker --> os
    worker --> pve
    worker -.-> fut
    worker -. "enroll / schedule / quiesce" .-> agent
    agent -. "streaming backup" .-> restic
```

### Layer 1: Platform and Hypervisor-Level DR (Agentless)

Layer 1 backs up and restores volumes and virtual machines directly through platform APIs without installing software inside guest operating systems.

- **OpenStack Cinder volume-level DR:** supports Full, Incremental, and Automatic backups, same-cluster restore, and cross-cluster restore (`export_record -> import_record -> restore`, requiring a shared or compatible backup backend).
- **OpenStack VM-level DR (boot-from-volume):** captures composite recovery points combining Nova metadata (flavor, availability zone, keypair, metadata, tags, config drive), Neutron network definitions (ports, subnets, security groups and rules without copying raw source UUIDs), and Cinder backups per attached volume (distinguishing root `boot_index=0` from data volumes). Recovery runs as a 9-stage idempotent composite workflow:
  `queued -> validating_mappings -> restoring_root_volume -> restoring_data_volumes -> creating_security_groups -> creating_ports -> creating_server -> attaching_data_volumes -> validating_server -> succeeded`.
  Each stage persists destination resource IDs so worker restarts avoid duplicates. Recovered VMs default to `SHUTOFF` without floating IPs, and overwriting an existing root volume requires explicit confirmation.
- **Proxmox VE VM-level DR:** uses native `vzdump` and Proxmox Backup Server (PBS) for QEMU/LXC backup and restore with API token authentication and TLS SHA-256 certificate pinning. Cross-node and cross-cluster restores require explicit mapping for destination node, storage, bridge/VLAN, and VMID, with idempotent UPID polling and a default state of `SHUTOFF`.
- **Pluggable provider contract:** new platforms implement a shared `PlatformProvider` interface and only the capability flags they support (`VolumeBackupCapable`, `VMBackupCapable`, `GuestPluginBridge`), verified by shared contract tests. Providers are not forced to expose identical features.

### Layer 2: In-Guest Workload Plugin / Agent (`ops-dras-agent`, Opt-in)

Layer 2 is an optional, lightweight `restic`-based plugin installed only in VMs that need application-level backups or application-consistent snapshots.

- **Enrollment and authentication:** single-use scoped enrollment tokens, authenticated HTTPS transport, credential rotation and revocation from the portal, and hashed token storage in the database.
- **Workload targets:** streaming database dumps (`pg_dump` for PostgreSQL, `mysqldump` for MySQL/MariaDB, `mongodump` for MongoDB, and SQLite via `restic --stdin-from-command`), Docker volumes (with optional per-target container pause or stop), and selected host folders.
- **Backup destinations and host limits:** supports S3/S3-compatible storage, Cloudflare R2, SFTP/SSH, `rest-server` (`--append-only`), and isolated local storage, using serial queuing with `nice`, `ionice`, and optional upload/download bandwidth limits.
- **Quiesce coordination:** before Layer 1 takes volume or VM snapshots, `ops-dras` can invoke `pre-freeze` (such as filesystem freeze or database flush) and `post-thaw` hooks on the plugin to produce application-consistent multi-volume snapshots.

## DR Assurance and Operator Experience

- **`3-2-1-1-0` compliance scorecard:** evaluates 3 copies (primary plus at least 2 backup copies), 2 media or storage types, 1 offsite copy, 1 verified immutable copy, and 0 unresolved backup, verification, or drill errors. Immutability is actively verified (for example, confirming delete rejection on S3 Object Lock, R2 bucket lock, `rest-server --append-only`, or permission-separated PBS datastores) rather than recorded as a manual checkbox. Automated `forget` and `prune` operations are never run against immutable storage.
- **Offline Recovery Kit:** printable/text emergency export containing repository/datastore addresses, recovery point metadata, cluster/storage mappings, and recovery steps without storing secrets. Re-downloading requires admin re-authentication.
- **Encrypted configuration snapshot:** automated encrypted export of provider metadata, schedules, and mappings so the `ops-dras` portal can be rebuilt at a DR site.
- **3-step restore wizard:** `1. Select Recovery Point` -> `2. Map Destination & Validate` -> `3. Confirm & Restore`, showing overwrite and consistency warnings before execution.
- **Automated DR drills:** scheduled test restores to isolated targets to confirm backups remain recoverable without affecting production workloads.

## Phased Roadmap

| Phase | Target Version | Focus and Key Deliverables |
| --- | :---: | --- |
| Phase 1: Solid Core & Multi-Platform Refactor | `v0.3.0` | Mocked `_run_restore` integration tests; `task_events` and structured error columns; CI coverage and dependency hardening; `app/providers/` and `app/domains/` modularization; backward-compatible `clusters` to `providers` schema migration; private CA bundle mounting; `MultiFernet` key rotation; HTTPS reverse-proxy template. |
| Phase 2: Proxmox VE & OpenStack VM-Level DR | `v0.4.0` | Proxmox VE provider (`vzdump`/PBS, QEMU/LXC restore, TLS SHA-256 pinning); OpenStack VM-level DR (boot-from-volume, 9-stage idempotent workflow, default `SHUTOFF`); 3-step restore wizard. |
| Phase 3: DR Assurance, Scheduler & Automation | `v0.5.0` | Cron backup scheduler; operational notifications (webhook, Slack, email); `3-2-1-1-0` scorecard with verified immutability; offline Recovery Kit; encrypted configuration snapshot; automated DR drills. |
| Phase 4: In-Guest Plugin & Stabilization | `v0.6.0` - `v1.0.0` | Opt-in `ops-dras-agent` (`restic`-based) with enrollment tokens; streaming database, Docker volume, and host folder backups; `pre-freeze`/`post-thaw` quiesce hooks; unified restore UI; operational and drill stabilization for `v1.0.0`. |
| Post-v1.0: Extensible Providers | `v1.x` | Additional `PlatformProvider` drivers (such as Kubernetes/Velero, libvirt/KVM, and VMware vSphere) added as operational demand requires. |

## Security Principles

- No secrets, credentials, private certificates, or deployment state are committed to the repository.
- Agent tokens are minimally scoped, revocable, time-limited, and stored only as hashes.
- Lifecycle cleanup for immutable storage stays on the storage provider side; workers and agents never run automated prune jobs against immutable destinations.
