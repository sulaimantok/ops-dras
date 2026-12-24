# Versioning and Releases

ops-dras uses Semantic Versioning and Conventional Commits. Release Please
updates `CHANGELOG.md`, `app/version.py`, and `.release-please-manifest.json`.

```text
fix: ...       PATCH
feat: ...      MINOR
feat!: ...     MAJOR
```

## Release flow

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/release-flow-dark.svg">
  <img src="diagrams/release-flow-light.svg" alt="Release flow: a conventional commit goes into a feature pull request, CI runs checks and a Compose smoke test, and the pull request is merged to main. Release Please opens a release pull request. Merging it creates the tag and GitHub Release, which calls release-image.yml through workflow_call to publish the GHCR image.">
</picture>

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

See the [Contribution Guide](CONTRIBUTING.md)
for the complete contributor and maintainer workflow.
