# Changelog

All notable changes to ops-dras will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/).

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
