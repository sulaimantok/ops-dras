# Repository Structure

```text
app/                          Flask application, routes, services, templates, and static files
migrations/                   Alembic database migrations
scripts/                      init_env.sh (.env generator), PostgreSQL backup, and legacy SQLite migration
docker/                       Dockerfile and entrypoint
tests/                        Unit and integration tests
docs/                         Guides, screenshots, and diagrams (not copied into the container image)
docs/diagrams/                Excalidraw sources and exported SVG files
docs/templates/               HTTPS reverse proxy templates (Caddy and Nginx)
worker.py                     Persistent database queue worker entrypoint
policy_worker.py              Scheduler, retention, and notification worker entrypoint
wsgi.py                       Gunicorn/Flask entrypoint
config.py                     Environment-backed application configuration
docker-compose.yml            Development Compose stack (builds from source)
docker-compose.quickstart.yml Quick-start Compose stack (GHCR image, localhost bind)
docker-compose.ca.yml         Optional Compose override for read-only private CA mounting
THIRD_PARTY_NOTICES           Third-party runtime package and bundled library notices
third_party_licenses/         Verbatim upstream license and copyright texts for bundled libraries
```

Runtime data and deployment state are intentionally excluded from the
repository.
