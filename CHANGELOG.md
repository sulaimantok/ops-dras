# Changelog

All notable changes to ops-dras will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/).

## [0.3.0](https://github.com/sulaimantok/ops-dras/compare/v0.2.4...v0.3.0) (2027-01-01)


### Features

* add backup schedules, retention policies, and failure notifications ([#28](https://github.com/sulaimantok/ops-dras/issues/28)) ([8fc8dcb](https://github.com/sulaimantok/ops-dras/commit/8fc8dcbfd9108bc38f0981a4e3c4f512d59c0d56))
* add permanent private CA mount and HTTPS proxy templates ([#26](https://github.com/sulaimantok/ops-dras/issues/26)) ([f38367a](https://github.com/sulaimantok/ops-dras/commit/f38367acaf8012c113fd479b72f480b590ada597))
* apply Cobalt & Steel Slate shell and Twin-Node Relay brand ([#24](https://github.com/sulaimantok/ops-dras/issues/24)) ([540b585](https://github.com/sulaimantok/ops-dras/commit/540b5857756e25b1b96c56bbd08bc96e9479f178))
* complete Preview 506 restore guards, DR topology, and incident monitoring ([#27](https://github.com/sulaimantok/ops-dras/issues/27)) ([a82efb8](https://github.com/sulaimantok/ops-dras/commit/a82efb8582874fb730c6bdc6421db891c7d762df))
* redesign dashboard, volume inventory, and recovery calendar ([#25](https://github.com/sulaimantok/ops-dras/issues/25)) ([d763ab6](https://github.com/sulaimantok/ops-dras/commit/d763ab6b93229032f03fb2ab8740997be06f51e1))


### Bug Fixes

* make restore submission and worker recovery safe ([#22](https://github.com/sulaimantok/ops-dras/issues/22)) ([ab10f05](https://github.com/sulaimantok/ops-dras/commit/ab10f0500875848c3ea4cc15d72780bd284273a5))
* **security:** load user roles from database and harden startup secrets ([#30](https://github.com/sulaimantok/ops-dras/issues/30)) ([5c0db8b](https://github.com/sulaimantok/ops-dras/commit/5c0db8b3b71946c4aa270bfdd3f407e1fed469cd))


### Upgrade Notes

* **Replace weak `SECRET_KEY` values without regenerating `.env`:** `ops-dras`, `worker`, and `policy-worker` now refuse to start if `SECRET_KEY` is blank, shorter than 32 characters, or set to `change-me-in-production` or `please-change-this-to-a-random-value`. On an existing installation, replace only `SECRET_KEY` in `.env` with output from `openssl rand -hex 32` and keep `CLUSTER_CREDENTIALS_KEY`, `POSTGRES_PASSWORD`, and all other settings intact (do not delete `.env` or rerun `scripts/init_env.sh` on existing deployments). Rotating `SECRET_KEY` signs out active browser sessions.
* **Legacy admin accounts using example passwords:** Existing deployments with an admin account keep starting even when `DEFAULT_ADMIN_PASSWORD` is empty or removed. On every startup, `ops-dras` checks all `role = 'admin'` accounts against documented example passwords (`admin`, `change-me`) and logs a `WARNING` naming any affected account without printing the password or hash. Changing `DEFAULT_ADMIN_PASSWORD` in `.env` does not update stored hashes, and demoting the account is not sufficient. Create a replacement admin in `/admin`, sign in with it, delete the old row with `DELETE FROM users WHERE username = 'admin';` (substituting the logged username if different), confirm the old login fails, and restart to confirm the warning clears. See [docs/deployment.md](https://github.com/sulaimantok/ops-dras/blob/main/docs/deployment.md#replace-a-legacy-admin-password).
* **Unauthenticated `/api/*` responses:** Unauthenticated requests to `/api/*` now return HTTP `401` JSON (`{"error": "session_expired"}`) instead of redirecting with HTTP `302` to `/login`. Roles and deleted accounts are now checked against the database on every request.
* **Do not edit cluster endpoints during pending retention deletions:** Never change a cluster's `auth_url`, `project_id`/`project_name`, or `region` while any row in `retention_deletions` has `deleted_at IS NULL`, regardless of `RETENTION_DELETE_ENABLED` (reconciliation runs even when set to `0`, and repointing can mark live backups on the old target as deleted and unrestorable through `ops-dras`). The UI does not display pending rows; verify with `SELECT COUNT(*) FROM retention_deletions WHERE deleted_at IS NULL;` before editing a cluster. See [docs/operations.md](https://github.com/sulaimantok/ops-dras/blob/main/docs/operations.md#editing-cluster-endpoints-during-retention).

## [0.2.4](https://github.com/sulaimantok/ops-dras/compare/v0.2.3...v0.2.4) (2026-12-24)


### Features

* redesign Protection and Tasks around the restore workflow ([#16](https://github.com/sulaimantok/ops-dras/issues/16)) ([0bd6233](https://github.com/sulaimantok/ops-dras/commit/0bd6233aeec9264f39cf0b9e2c37a46659870bbe))

## [0.2.3](https://github.com/sulaimantok/ops-dras/compare/v0.2.2...v0.2.3) (2026-12-24)


### Bug Fixes

* require confirmation before overwriting a volume on restore ([#14](https://github.com/sulaimantok/ops-dras/issues/14)) ([5f8df9c](https://github.com/sulaimantok/ops-dras/commit/5f8df9cc696503028e8cc7965cf5e4ebc72b2e75))

## [0.2.2](https://github.com/sulaimantok/ops-dras/compare/v0.2.1...v0.2.2) (2026-12-23)


### Features

* add GHCR quick start and automatic image publishing ([#9](https://github.com/sulaimantok/ops-dras/issues/9)) ([3a7cde2](https://github.com/sulaimantok/ops-dras/commit/3a7cde2b3cf59ab2927e8b82ef1ad4e83ac50ffa))


### Bug Fixes

* mark restores succeeded only after Cinder finishes ([#11](https://github.com/sulaimantok/ops-dras/issues/11)) ([d48a567](https://github.com/sulaimantok/ops-dras/commit/d48a567db220cb3fc95889d667238a381e09d6fb))


### Miscellaneous Chores

* ship license texts for bundled libraries ([#12](https://github.com/sulaimantok/ops-dras/issues/12)) ([0cb9127](https://github.com/sulaimantok/ops-dras/commit/0cb9127556eed188b4c9efe83cc4da375619ab05))

## [0.2.1](https://github.com/sulaimantok/ops-dras/compare/v0.2.0...v0.2.1) (2026-10-12)


### Bug Fixes

* add restore overwrite guard, cluster connection inspector, and volume pagination ([#5](https://github.com/sulaimantok/ops-dras/issues/5)) ([999733c](https://github.com/sulaimantok/ops-dras/commit/999733c093034b866971ad85e29cb52705e137e5))

## [0.2.0](https://github.com/sulaimantok/ops-dras/compare/v0.1.0...v0.2.0) (2026-07-31)


### Features

* add incremental backups and protection workflow ([61ced17](https://github.com/sulaimantok/ops-dras/commit/61ced17094b700ac7a9e08dd1956043f7016ce2d))

## [0.1.0] - 2026-07-30

### Added

- Multi-cluster OpenStack Cinder backup and restore orchestration.
- Persistent PostgreSQL task queue with a dedicated worker.
- Same-cluster and cross-cluster restore flows.
- Encrypted cluster credentials, CSRF protection, RBAC, and audit logging.
- Dashboard, task progress, filters, pagination, and administration UI.
- Alembic migrations, PostgreSQL backups, tests, and CI validation.
