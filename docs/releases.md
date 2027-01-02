# Versioning and Releases

ops-dras uses Semantic Versioning and Conventional Commits. Release Please
updates `CHANGELOG.md`, `app/version.py`, and `.release-please-manifest.json`.

```text
fix: ...       PATCH
feat: ...      MINOR
feat!: ...     MAJOR
```

## Release flow

<img src="diagrams/release-flow.svg" alt="Release flow: a conventional commit goes into a feature pull request, CI runs checks and a Compose smoke test, and the pull request is merged to main. Release Please opens a release pull request. Merging it creates the tag and GitHub Release, which calls release-image.yml through workflow_call to publish the GHCR image.">

GitHub Releases created by `github-actions[bot]` with `GITHUB_TOKEN` do not
trigger separate `on: release` workflows. To publish images automatically
without adding a personal access token, `release-please.yml` calls
`release-image.yml` directly via `workflow_call` whenever `release_created` is
`true`, passing the created `tag_name`.

`release-image.yml` keeps top-level permissions at `contents: read` and grants
`packages: write` only to the `image` job that pushes to GHCR. It skips
`release` events authored by `github-actions[bot]` so Release Please never
publishes twice.

## Tag validation and floating tags

`release-image.yml` passes the tag through environment variables (never raw
script interpolation), accepts only `vX.Y.Z` or `vX.Y.Z-prerelease`, checks
out `refs/tags/<tag>` rather than `main`, and verifies the checked-out commit
matches the tag.

For each validated tag, the workflow builds `linux/amd64` and `linux/arm64`
images and pushes to `ghcr.io/sulaimantok/ops-dras`:

- `X.Y.Z` (or `X.Y.Z-prerelease`) is always pushed for the requested tag.
- `sha-<short>` uses the 7-character commit SHA of the checked-out tag.
- `X.Y` is pushed only when the tag is the highest stable patch in that minor
  series (and not a prerelease).
- `latest` is pushed only when the tag is the highest stable non-prerelease
  tag in the repository.

`docker/metadata-action` runs with `flavor: latest=false` so it never attaches
`latest` automatically for non-prerelease `type=semver` entries. `latest` is
emitted only when the explicit `type=raw,value=latest` rule is enabled.

The `image` job uses concurrency group `release-image-publish` with
`cancel-in-progress: false` and computes `latest` and `X.Y` eligibility inside
that job after acquiring the concurrency lock, so overlapping runs cannot move
floating tags backward. Note that GitHub Actions allows at most one running job
and one pending job per concurrency group by default; a third overlapping run
cancels the waiting run even when `cancel-in-progress: false`. Avoid
triggering more than two image publishes at once, and re-run any canceled tag
with `workflow_dispatch`.

Rebuilding an older tag manually does not move `latest` (or a higher patch in
the same `X.Y` series) backward.

## Manual image builds

Rebuild or backfill any existing tag with `workflow_dispatch`:

```bash
gh workflow run release-image.yml -f tag=vX.Y.Z
```

Manual GitHub Releases published by a human account also trigger
`release-image.yml` through the `release: published` event, subject to the
same tag validation and floating-tag checks.

GitHub Release should contain a human-readable body generated from the
changelog. The `.tar.gz` and `.zip` source archives are generated automatically
by GitHub and do not replace release notes.

Normal Release Please operation requires workflow write permissions on the
`release` job (`contents: write`, `pull-requests: write`) and the repository
setting that allows GitHub Actions to create Pull Requests.

Verification:

```bash
gh release view vX.Y.Z
gh run list --limit 10
git status --short --branch
```

## Support Matrix update checklist

Before cutting a release or merging any Pull Request that changes supported
platforms, storage assumptions, backup or restore behavior, agent requirements,
cross-cluster constraints, database requirements, or verification evidence:

- [ ] Update [Support Matrix](support-matrix.md) so the table reflects only
  currently shipped capabilities (never list planned features as supported).
- [ ] Keep **Tested**, **Configuration-dependent**, and **Unverified** statuses
  strictly separated and backed by repository or documented lab evidence.
- [ ] Do not infer direct storage backend support from upstream platform docs.
- [ ] Update the **Source evidence per claim** table when code, test, or config
  references change.
- [ ] Keep the matrix concise without adding Method, API, internal tool, or
  implementation-detail columns.
- [ ] Check synchronization across `README.md`, `docs/high-level-design.md`,
  `docs/ROADMAP.md`, `docs/operations.md`, `docs/diagrams/`, and repository
  About text when release scope or direction changes.

## v0.4.0 upgrade notes reference (from v0.3.0)

Historical upgrade notes for moving from `v0.3.0` to `v0.4.0` (tag `v0.4.0`,
commit `135653f`). The current release is `v0.5.1` (tag `v0.5.1`, commit
`dcad19f`), with multi-arch GHCR images at `ghcr.io/sulaimantok/ops-dras:0.5.1`
and `docker-compose.quickstart.yml` pinned to `0.5.1`.

Before upgrading from `v0.3.0` to `v0.4.0` or later, review the mandatory
upgrade notes in [Prepare for upgrade](deployment.md#prepare-for-upgrade):

- **Final non-redirect URLs:** Keystone Auth URLs (in Clusters) and Cinder
  block storage endpoints in the service catalog must use final URLs because
  `v0.4.0` no longer follows HTTP `3xx` redirects.
- **Reverse-proxy rate limits:** deployments behind Nginx, Caddy, or another
  proxy must set `TRUSTED_PROXIES` to the exact proxy peer IP(s) and recreate
  containers with `docker compose up -d`.
- **Database migrations and pending deletions:** Alembic upgrades from `v0.3.0`
  (`20270101_08`) through `20270102_4b_user_account_center` to
  `20270102_5b_delete_intent`. While still on `v0.3.0`, set
  `RETENTION_DELETE_ENABLED=0` and recreate `policy-worker` with `up -d`. Keep
  it running until
  `SELECT COUNT(*) FROM retention_deletions WHERE deleted_at IS NULL;` returns
  `0`. Then stop all writers, back up the database with `pg_dump` (confirm the
  file is not empty and keep it with a copy of `.env`), and upgrade. See
  [Upgrade and recovery for legacy `NULL`-scope retention markers](operations.md#upgrade-and-recovery-for-legacy-null-scope-retention-markers).
- **Rollback to `v0.3.0`:** stop writers and run
  `alembic downgrade 20270101_08` while still on `v0.4.0` before returning to
  `0.3.0` (the downgrade is refused while a manual deletion is pending and
  removes Account Center profiles, avatars, preferences, and deletion
  attribution). See [Prepare for upgrade](deployment.md#prepare-for-upgrade)
  for exact Compose commands.

## v0.5.0 release notes (released)

Released at tag `v0.5.0` (`abdd32d`, PR #44):

- **Process-wide bounded isolated HTTP pooling:** `OpenStackClient` leases
  `requests.Session` instances from a process-wide pool enforcing an atomic
  **active + creating + idle** cap (max `24` total, max `6` idle per
  credential/CA key, idle TTL `300s`, fork-safe reset, non-blocking `release()`,
  `HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=0,
  pool_block=True)`), isolated by SHA-256 digest of credentials,
  project/region, `verify_ssl`, CA bundle path, and CA file stat signature.
  Waiters respect the remaining deadline or raise sanitized `pool_exhausted`;
  sessions are never shared concurrently across threads, disable `trust_env`,
  reject cookies, enforce `allow_redirects=False`, never close active leases
  during eviction/clear, release streaming responses on `_LeasedResponse.close()`,
  and evict on TLS/CA/timeout/connection errors.
- **Cross-cluster Volume Inventory & bounded executor:** `/volumes` and
  `GET /api/v1/volumes` default to all configured clusters with full filters
  (`q`, `cluster_id`, `state`, `coverage`, `bootable`, `sort`), partial-failure
  isolation, per-cluster retry, sanitized non-`OpenStackError` handling, a
  lazily initialized fork-safe shared executor
  (`VOLUME_FETCH_EXECUTOR_MAX_WORKERS=12`, `VOLUME_FETCH_MAX_QUEUED=12`,
  `VOLUME_FETCH_MAX_INFLIGHT=24` reserved before `executor.submit()` with
  bounded per-request dispatch), and a single shared inventory deadline across
  auth and Cinder.
- **REST API v1 & OpenAPI 3.1:** adds `/api/v1/openapi.json`, `/api/v1/session`,
  `/api/v1/clusters`, `/api/v1/volumes`,
  `/api/v1/volumes/<cluster_id>/<volume_id>/detail`,
  `POST /api/v1/volumes/backup`, `/api/v1/admin/users`, and
  `/api/v1/admin/audit-logs` with auth-before-CSRF (`401` before `400`) and
  server-side RBAC.
- **Progressive Hybrid UI (`/app/volumes`):** React + TypeScript + Vite source
  under `frontend/` using Tailwind CSS (`corePlugins.preflight: false`),
  reusable shadcn/ui components (`Button`, `Badge`, `Card`, `Alert`, `Input`,
  `Select`), and `lucide-react` icons pinned by `frontend/package-lock.json`,
  compiled in a multi-stage Docker build (`npm ci`) to `/app/app/static/dist`
  (no Node runtime container, no external CDN).
- **UI consistency & safety polish:** neutral login subtitle without OpenStack
  branding, unified **Add channel** `<dialog>` modal in Backup Policies (with
  `<noscript>` fallback), consistent spacing across Clusters/Admin/Policies,
  consistent `get_client_ip()` audit logging, and `Deletion in progress` (5s
  fast poll on live Cinder `deleting`) separated from `Result unknown`.
- **Deferred:** whole VM Recovery and timed DR boot drills are deferred to
  `v0.6.0`. No new Alembic migrations are introduced in `v0.5.0`.

## v0.5.1 release notes (current release)

Released at tag `v0.5.1` (`dcad19f`, PR #46 `2a40f04`), with multi-arch GHCR
images at `ghcr.io/sulaimantok/ops-dras:0.5.1` and
`docker-compose.quickstart.yml` pinned to `0.5.1`:

- **Docker multi-arch build fix:** runs the `frontend-builder` stage on
  `$BUILDPLATFORM` so frontend compilation executes natively on the build host.
- **Database:** no new Alembic migrations beyond `20270102_5b_delete_intent`.
  Rolling back to `v0.4.0` requires setting `OPS_DRAS_IMAGE_TAG=0.4.0` (no
  schema downgrade required).

See the [Contribution Guide](CONTRIBUTING.md)
for the complete contributor and maintainer workflow.
