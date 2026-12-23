# ops-dras

OpenStack Disaster Recovery as a Service portal for orchestrating Cinder
volume backups and restores across one or more OpenStack clusters.

## High-level design

ops-dras separates interactive requests from long-running OpenStack
operations. The Flask web application validates access and stores a task in
PostgreSQL; a dedicated worker claims that task and calls Keystone/Cinder.

```mermaid
flowchart LR
    operator[Operator / Browser]
    web[Flask / Gunicorn Web<br/>Auth, RBAC, CSRF, UI]
    database[(PostgreSQL 16<br/>Users, clusters, tasks, audit log)]
    worker[Persistent Worker<br/>Retry and task stages]
    openstack[OpenStack Cluster<br/>Keystone + Cinder]

    operator -->|HTTP| web
    web <-->|Configuration and task records| database
    worker <-->|Claim and update tasks| database
    web -->|Inventory and connection checks| openstack
    worker -->|Backup and restore APIs| openstack
```

| Component | Responsibility |
| --- | --- |
| Web | Login, RBAC, CSRF, cluster configuration, inventory, task creation, and monitoring |
| PostgreSQL | Persistent users, encrypted cluster configuration, task queue, and audit history |
| Worker | Claims queued jobs, executes backup/restore stages, retries transient failures, and records results |
| OpenStack | Keystone authentication and Cinder volume/backup operations |

## About the application

ops-dras provides:

- Multi-cluster OpenStack configuration with password or Application Credential authentication.
- Native Cinder volume inventory and quick backup actions.
- Full, Incremental, and Automatic backup modes.
- Same-cluster and cross-cluster volume restore.
- Protection workflow for creating backups and restoring verified recovery points.
- Tasks workflow for queue progress, errors, cancellation, and history.
- Encrypted cluster secrets, RBAC, CSRF protection, audit logging, retry, and idempotency.

Cross-cluster restore transfers backup metadata, not backup payload data. The
source and destination Cinder services must access a compatible or shared
backup backend.

### Operations dashboard

The dashboard summarizes registered clusters, active tasks, successful and
failed operations, and recent backup/restore activity.

![ops-dras operations dashboard showing cluster and task summaries](docs/images/dashboard.png)

## Requirements

| | Minimum | Recommended |
| --- | --- | --- |
| vCPU | 2 | 4 |
| RAM | 2 GB | 4 GB |
| Disk | 10 GB free | 20 GB+ |
| OS | Linux with Docker Engine 24+ | same |
| Architecture | amd64 or arm64 | same |
| Network | Outbound HTTPS to Keystone/Cinder; inbound port `8080` or TLS proxy | Restrict inbound CIDRs and use HTTPS |

OpenStack clusters must be reachable and have Cinder Backup enabled. For
cross-cluster restore, both clusters must access compatible backup storage.
The configured OpenStack user or Application Credential needs volume and
backup permissions.

## Quick start

This quick start runs the published GHCR image on `localhost` only
(`127.0.0.1:8080`). Network or remote access requires HTTPS in front of the
portal.

1. Download the quick-start Compose file and secret generator:

   ```bash
   mkdir ops-dras && cd ops-dras
   curl -fsSLO https://raw.githubusercontent.com/sulaimantok/ops-dras/main/docker-compose.quickstart.yml
   curl -fsSLO https://raw.githubusercontent.com/sulaimantok/ops-dras/main/scripts/init_env.sh
   ```

2. Create `.env` with random secrets (no Python required on the host):

   ```bash
   sh init_env.sh
   ```

   `init_env.sh` uses `openssl` (falling back to `/dev/urandom`), writes `.env`
   with mode `0600`, refuses to overwrite an existing `.env`, and prints no
   secret values.

3. Start PostgreSQL, the web app, and the worker:

   ```bash
   docker compose -f docker-compose.quickstart.yml up -d
   ```

   The Compose file pins `ghcr.io/sulaimantok/ops-dras:0.2.2` by default via
   `OPS_DRAS_IMAGE_TAG` (not `latest`). The app runs `alembic upgrade head`
   before Gunicorn starts.

4. Sign in at `http://localhost:8080` using `DEFAULT_ADMIN_USERNAME` (`admin`)
   and `DEFAULT_ADMIN_PASSWORD` from `.env`:

   - Add OpenStack clusters from **Clusters**.
   - Use **Protection** to create backups or restore recovery points.
   - Use **Volumes** for inventory and native quick actions.
   - Use **Tasks** to monitor operations.

   `SESSION_COOKIE_SECURE` defaults to `1`. Current browsers accept this cookie
   on `localhost`. If login returns `400 "Invalid or missing CSRF token"` (for
   example, in older Safari versions), set `SESSION_COOKIE_SECURE=0` in `.env`
   for localhost-only testing and recreate the stack with
   `docker compose -f docker-compose.quickstart.yml up -d`. For remote or
   network access, put ops-dras behind HTTPS and keep
   `SESSION_COOKIE_SECURE=1`.

5. Check readiness:

   ```bash
   curl -fsS http://127.0.0.1:8080/readyz
   ```

   Expect HTTP 200 with `"status":"ready"` and `"database":"ok"`.

6. Stop the stack:

   ```bash
   docker compose -f docker-compose.quickstart.yml down
   ```

   Add `-v` only if you also want to delete the local PostgreSQL and app data
   volumes.

7. Upgrade to a newer published image version:

   Check published image tags on GitHub Releases or GHCR, update
   `OPS_DRAS_IMAGE_TAG=<new-version>` in `.env`, then pull and recreate:

   ```bash
   docker compose -f docker-compose.quickstart.yml pull
   docker compose -f docker-compose.quickstart.yml up -d
   ```

To build and run from source during development, use `docker-compose.yml`
(`docker compose up --build`); see [Deployment and Operations](docs/deployment.md).

## Documentation

- [Operations and Protection](docs/operations.md)
- [Deployment and Operations](docs/deployment.md)
- [Versioning and Releases](docs/releases.md)
- [Repository Structure](docs/repository-structure.md)
- [Roadmap](docs/ROADMAP.md)
- [Contribution Guide](docs/CONTRIBUTING.md)

Runtime data such as `.env`, PostgreSQL backups, local databases, caches, and
OpenTofu deployment state are intentionally excluded from the repository.

## License

Copyright 2026 Sulaiman (Sulaiman Al Farisi)

ops-dras is licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for the full text, [NOTICE](NOTICE) for attribution details, and [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES) for bundled Python runtime package notices.
