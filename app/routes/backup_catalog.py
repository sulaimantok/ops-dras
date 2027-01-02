"""Cross-cluster Backup Catalog routes and bounded parallel live-status API."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import logging
import threading
import time
from urllib.parse import urlencode

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for

from app import db
from app.formatting import format_utc
from app.security.auth import get_current_user, login_required
from app.services.openstack import OpenStackClient, OpenStackError, friendly_cluster_error, parse_size_gib

bp = Blueprint("backup_catalog", __name__)
logger = logging.getLogger(__name__)

_LEGACY_TASK_TABS = frozenset({"overview", "attention", "in_progress", "finished"})
_LEGACY_TASK_STATUSES = frozenset({"queued", "running"})
_VALID_TYPES = frozenset({"full", "incremental"})
_VALID_STATUSES = frozenset({"available", "creating", "failed", "unverified", "not_checked", "cancelled"})
_MAX_PG_INT32 = 2_147_483_647

DEFAULT_PER_PAGE = 20
MAX_PER_PAGE = 100
LIVE_STATUS_CACHE_TTL = 15.0
LIVE_STATUS_CACHE_MAX_ENTRIES = 2048
LIVE_STATUS_MAX_WORKERS = 4
FRESH_REFRESH_COOLDOWN = 3.0
LIVE_STATUS_MAX_CONCURRENT_BATCHES = 4

_cache_lock = threading.Lock()
_live_status_cache = {}
_cluster_last_fresh = {}
_cluster_recent_failure = {}
_cluster_last_failure_ts = {}
_live_check_semaphore = threading.BoundedSemaphore(value=LIVE_STATUS_MAX_CONCURRENT_BATCHES)


def clear_live_status_cache():
    """Clear the process-local live-status TTL cache and fresh cooldown state."""
    with _cache_lock:
        _live_status_cache.clear()
        _cluster_last_fresh.clear()
        _cluster_recent_failure.clear()
        _cluster_last_failure_ts.clear()


def _prune_bounded_map(mapping, now_mono, ttl):
    if len(mapping) >= LIVE_STATUS_CACHE_MAX_ENTRIES:
        cutoff = now_mono - ttl
        stale = [k for k, v in mapping.items() if (v[0] if isinstance(v, tuple) else v) <= cutoff]
        for k in stale:
            mapping.pop(k, None)
        while len(mapping) >= LIVE_STATUS_CACHE_MAX_ENTRIES:
            mapping.pop(next(iter(mapping)), None)


def _allow_fresh_for_cluster(cluster_id, now_mono):
    with _cache_lock:
        last = _cluster_last_fresh.get(cluster_id)
        if last is not None and (now_mono - last) < FRESH_REFRESH_COOLDOWN:
            return False
        _prune_bounded_map(_cluster_last_fresh, now_mono, FRESH_REFRESH_COOLDOWN)
        _cluster_last_fresh[cluster_id] = now_mono
        return True


def _record_cluster_failure_cooldown(cluster_id, summary, now_mono):
    with _cache_lock:
        _prune_bounded_map(_cluster_recent_failure, now_mono, FRESH_REFRESH_COOLDOWN)
        _cluster_recent_failure[cluster_id] = (now_mono, summary)
        _prune_bounded_map(_cluster_last_failure_ts, now_mono, LIVE_STATUS_CACHE_TTL)
        _cluster_last_failure_ts[cluster_id] = now_mono
        _prune_bounded_map(_cluster_last_fresh, now_mono, FRESH_REFRESH_COOLDOWN)
        _cluster_last_fresh[cluster_id] = now_mono


def _has_failure_since(cluster_id, started_mono):
    with _cache_lock:
        ts = _cluster_last_failure_ts.get(cluster_id)
        return ts is not None and ts >= started_mono


def _get_recent_cluster_failure(cluster_id, now_mono):
    with _cache_lock:
        entry = _cluster_recent_failure.get(cluster_id)
        if not entry:
            return None
        ts, summary = entry
        if (now_mono - ts) >= FRESH_REFRESH_COOLDOWN:
            _cluster_recent_failure.pop(cluster_id, None)
            return None
        return summary


def _clear_cluster_failure_cooldown(cluster_id, *, if_before=None):
    with _cache_lock:
        if if_before is not None:
            ts = _cluster_last_failure_ts.get(cluster_id)
            if ts is not None and ts >= if_before:
                return False
        _cluster_recent_failure.pop(cluster_id, None)
        return True


def _parse_pg_int(raw):
    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        return None
    try:
        num = int(text)
    except ValueError:
        return None
    return num if 1 <= num <= _MAX_PG_INT32 else None


def _cache_get(key, now_mono):
    with _cache_lock:
        entry = _live_status_cache.get(key)
        if not entry:
            return None
        expires_at, payload = entry
        if expires_at <= now_mono:
            _live_status_cache.pop(key, None)
            return None
        return dict(payload)


def _cache_set(key, payload, now_mono):
    with _cache_lock:
        if len(_live_status_cache) >= LIVE_STATUS_CACHE_MAX_ENTRIES:
            expired = [k for k, (exp, _) in _live_status_cache.items() if exp <= now_mono]
            for k in expired:
                _live_status_cache.pop(k, None)
            while len(_live_status_cache) >= LIVE_STATUS_CACHE_MAX_ENTRIES:
                oldest_key = next(iter(_live_status_cache))
                _live_status_cache.pop(oldest_key, None)
        _live_status_cache[key] = (now_mono + LIVE_STATUS_CACHE_TTL, dict(payload))


def _cache_delete(key):
    with _cache_lock:
        _live_status_cache.pop(key, None)


def _parse_iso_date(raw):
    text = (raw or "").strip()
    if not text:
        return None, None
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return None, f"Ignored invalid UTC date '{text[:20]}' (expected YYYY-MM-DD)."
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except (ValueError, OverflowError):
        return None, f"Ignored invalid UTC date '{text[:20]}' (expected YYYY-MM-DD)."
    return parsed, None


def _parse_catalog_filters():
    cluster_id = _parse_pg_int(request.args.get("cluster_id"))

    search = (request.args.get("q") or "").strip()
    raw_type = (request.args.get("type") or "").strip().lower()
    backup_type = raw_type if raw_type in _VALID_TYPES else ""
    raw_status = (request.args.get("status") or "").strip().lower()
    task_status = raw_status if raw_status in _VALID_STATUSES else ""

    raw_from = (request.args.get("from") or "").strip()
    raw_to = (request.args.get("to") or "").strip()
    date_from, err_from = _parse_iso_date(raw_from)
    date_to, err_to = _parse_iso_date(raw_to)
    warnings = [w for w in (err_from, err_to) if w]

    date_order_invalid = False
    if date_from is not None and date_to is not None and date_from > date_to:
        date_order_invalid = True
        warnings.append("From date must be on or before To date.")

    page = _parse_pg_int(request.args.get("page")) or 1
    per_page = _parse_pg_int(request.args.get("per_page")) or DEFAULT_PER_PAGE
    per_page = max(1, min(MAX_PER_PAGE, per_page))

    detail_id = _parse_pg_int(request.args.get("detail"))

    return {
        "cluster_id": cluster_id,
        "q": search,
        "type": backup_type,
        "status": task_status,
        "from_raw": date_from.isoformat() if date_from else "",
        "to_raw": date_to.isoformat() if date_to else "",
        "date_from": date_from,
        "date_to": date_to,
        "date_order_invalid": date_order_invalid,
        "warnings": warnings,
        "page": page,
        "per_page": per_page,
        "detail_id": detail_id,
    }


def _should_redirect_legacy_tasks():
    raw_tab = (request.args.get("tab") or "").strip().lower()
    if raw_tab in _LEGACY_TASK_TABS:
        return True
    if "task" in request.args and (request.args.get("task") or "").strip():
        return True
    raw_status = (request.args.get("status") or "").strip().lower()
    if raw_status in _LEGACY_TASK_STATUSES:
        return True
    return False


def _serialize_catalog_item(item):
    return {
        "id": item["id"],
        "volume_id": item.get("volume_id"),
        "volume_name": item.get("volume_name"),
        "backup_id": item.get("source_backup_id"),
        "cluster_id": item.get("source_cluster_id"),
        "cluster_name": item.get("source_cluster_name"),
        "type": "incremental" if item["is_incremental_display"] else "full",
        "parent_backup_id": item.get("parent_backup_id"),
        "parent_task_id": item.get("parent_task_id"),
        "child_count": item.get("child_count", 0),
        "status": item.get("status"),
        "stage": item.get("stage"),
        "db_status": item.get("db_status"),
        "db_status_label": item.get("db_status_label"),
        "origin": item.get("origin_label"),
        "schedule_name": item.get("schedule_name"),
        "retention_policy_name": item.get("retention_policy_name"),
        "retention_state": item.get("retention_state"),
        "deletion_origin": item.get("retention_origin"),
        "has_active_restore": bool(item.get("has_active_restore")),
        "created_at": format_utc(item.get("created_at")) if item.get("created_at") else None,
        "finished_at": format_utc(item.get("finished_at") or item.get("updated_at")),
        "can_remove_history": bool(item.get("can_remove_history")),
    }


def _query_catalog(filters):
    if filters["date_order_invalid"]:
        return [], 0, 1, 1
    total = db.count_backup_catalog(
        cluster_id=filters["cluster_id"],
        search=filters["q"] or None,
        backup_type=filters["type"] or None,
        task_status=filters["status"] or None,
        date_from=filters["date_from"],
        date_to=filters["date_to"],
    )
    pages = max(1, (total + filters["per_page"] - 1) // filters["per_page"])
    page = min(filters["page"], pages)
    items = db.list_backup_catalog(
        limit=filters["per_page"],
        offset=(page - 1) * filters["per_page"],
        cluster_id=filters["cluster_id"],
        search=filters["q"] or None,
        backup_type=filters["type"] or None,
        task_status=filters["status"] or None,
        date_from=filters["date_from"],
        date_to=filters["date_to"],
    )
    return items, total, page, pages


@bp.route("/backups")
@login_required
def index():
    if _should_redirect_legacy_tasks():
        qs = urlencode(list(request.args.lists()), doseq=True)
        target = url_for("backups.list_backups")
        return redirect(f"{target}?{qs}" if qs else target, code=302)

    clusters = db.list_cluster_summaries()
    filters = _parse_catalog_filters()
    items, total, page, pages = _query_catalog(filters)

    detail_item = None
    detail_missing = False
    if filters["detail_id"] is not None:
        detail_item = db.get_backup_catalog_detail(filters["detail_id"])
        if detail_item is None:
            detail_missing = True

    # Track page IDs and open panel ID separately so closing an off-page detail removes it from polling.
    # Keep nonterminal deletion markers (pending_delete, deleting) in polling so transitions update live.
    page_live_task_ids = [
        str(item["id"])
        for item in items
        if item.get("status") == "succeeded"
        and item.get("source_backup_id")
        and item.get("source_cluster_id")
        and item.get("retention_state") != "deleted"
    ]
    panel_live_task_id = ""
    if (
        detail_item
        and detail_item.get("status") == "succeeded"
        and detail_item.get("source_backup_id")
        and detail_item.get("source_cluster_id")
        and detail_item.get("retention_state") != "deleted"
    ):
        panel_live_task_id = str(detail_item["id"])

    live_task_ids = list(page_live_task_ids)
    if panel_live_task_id and panel_live_task_id not in live_task_ids and len(live_task_ids) < MAX_PER_PAGE:
        live_task_ids.append(panel_live_task_id)

    current_user = get_current_user()
    role = current_user["role"] if current_user else None
    has_filters = any([
        filters["cluster_id"],
        filters["q"],
        filters["type"],
        filters["status"],
        filters["from_raw"],
        filters["to_raw"],
    ])
    return render_template(
        "backup_catalog.html",
        clusters=clusters,
        items=items,
        total=total,
        page=page,
        pages=pages,
        per_page=filters["per_page"],
        filters=filters,
        has_filters=has_filters,
        detail_item=detail_item,
        detail_missing=detail_missing,
        live_task_ids=",".join(live_task_ids),
        page_live_task_ids=",".join(page_live_task_ids),
        panel_live_task_id=panel_live_task_id,
        is_admin=role == "admin",
        can_act=role in ("admin", "operator"),
        recovery_timeout=int(round(float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5)))),
    )


@bp.route("/api/backups")
@login_required
def api_backups():
    filters = _parse_catalog_filters()
    items, total, page, pages = _query_catalog(filters)
    return jsonify({
        "items": [_serialize_catalog_item(item) for item in items],
        "total": total,
        "page": page,
        "pages": pages,
        "per_page": filters["per_page"],
        "filters": {
            "cluster_id": filters["cluster_id"],
            "q": filters["q"],
            "type": filters["type"] or None,
            "status": filters["status"] or None,
            "from": filters["from_raw"] or None,
            "to": filters["to_raw"] or None,
        },
        "warnings": filters["warnings"],
        "status_source": "db_recorded",
    })


def _check_cluster_backups(cluster, rows, recovery_timeout, fresh):
    """Fetch live Cinder status for one cluster's backup rows using a single shared deadline."""
    results = {}
    cluster_id = cluster["id"]
    cluster_name = cluster["name"]
    cluster_error = None
    now_mono = time.monotonic()
    checked_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    use_fresh = fresh and _allow_fresh_for_cluster(cluster_id, now_mono)
    recent_failure = _get_recent_cluster_failure(cluster_id, now_mono) if (fresh and not use_fresh) else None
    pending = []
    for row in rows:
        backup_id = row["source_backup_id"]
        if not use_fresh:
            if recent_failure is not None:
                results[str(row["id"])] = {
                    "task_id": row["id"],
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": cluster_name,
                    "deletion_status": None,
                    "deletion_origin": None,
                    "live_status": "not_checked",
                    "live_label": "Not checked",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": checked_iso,
                    "cached": False,
                    "note": f"Not checked: {recent_failure}",
                }
                continue
            cached = _cache_get((cluster_id, backup_id), now_mono)
            if cached is not None:
                cached["task_id"] = row["id"]
                cached["deletion_status"] = None
                cached["deletion_origin"] = None
                cached["cached"] = True
                results[str(row["id"])] = cached
                continue
        pending.append(row)

    if not pending:
        if recent_failure is not None:
            return results, {
                "cluster_id": cluster_id,
                "cluster_name": cluster_name,
                "error": recent_failure,
                "count": sum(1 for v in results.values() if v.get("live_status") == "not_checked"),
            }, False
        return results, None, True

    check_started_at = time.monotonic()
    client = OpenStackClient(
        cluster,
        timeout=recovery_timeout,
        deadline=check_started_at + recovery_timeout,
        retry_on_401=False,
    )
    failed_summary = None
    failed_count = 0
    responded = False

    for row in pending:
        task_id = row["id"]
        backup_id = row["source_backup_id"]
        if failed_summary is not None:
            if use_fresh:
                _cache_delete((cluster_id, backup_id))
            failed_count += 1
            results[str(task_id)] = {
                "task_id": task_id,
                "backup_id": backup_id,
                "cluster_id": cluster_id,
                "cluster_name": cluster_name,
                "deletion_status": None,
                "deletion_origin": None,
                "live_status": "not_checked",
                "live_label": "Not checked",
                "size_gib": None,
                "has_dependent_backups": None,
                "checked_at_utc": checked_iso,
                "cached": False,
                "note": f"Not checked: {failed_summary}",
            }
            continue
        try:
            backup = client.get_backup(backup_id)
            responded = True
        except OpenStackError as exc:
            if exc.code == "cinder_http" and exc.http_status == 404:
                responded = True
                entry = {
                    "task_id": task_id,
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": cluster_name,
                    "deletion_status": None,
                    "deletion_origin": None,
                    "live_status": "not_found",
                    "live_label": "Not found",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": checked_iso,
                    "cached": False,
                    "note": "Backup was not found in OpenStack Cinder (404).",
                }
                if not _has_failure_since(cluster_id, check_started_at):
                    _cache_set((cluster_id, backup_id), entry, time.monotonic())
                results[str(task_id)] = entry
            else:
                if use_fresh:
                    _cache_delete((cluster_id, backup_id))
                logger.warning("Live status check failed for backup %s on %s: %s", backup_id, cluster_name, exc)
                summary, _detail = friendly_cluster_error(cluster_name, exc)
                failed_summary = summary
                failed_count += 1
                results[str(task_id)] = {
                    "task_id": task_id,
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": cluster_name,
                    "deletion_status": None,
                    "deletion_origin": None,
                    "live_status": "not_checked",
                    "live_label": "Not checked",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": checked_iso,
                    "cached": False,
                    "note": f"Not checked: {summary}",
                }
            continue

        raw_status = (backup.get("status") or "unknown").strip().lower()
        label = "Deletion in progress" if raw_status == "deleting" else raw_status.replace("_", " ").capitalize()
        has_deps = backup.get("has_dependent_backups")
        entry = {
            "task_id": task_id,
            "backup_id": backup_id,
            "cluster_id": cluster_id,
            "cluster_name": cluster_name,
            "deletion_status": None,
            "deletion_origin": None,
            "live_status": raw_status,
            "live_label": label,
            "size_gib": parse_size_gib(backup),
            "has_dependent_backups": has_deps if isinstance(has_deps, bool) else None,
            "checked_at_utc": checked_iso,
            "cached": False,
            "note": (
                "" if raw_status == "available"
                else (
                    "Cinder reports deletion in progress. Checking again shortly."
                    if raw_status == "deleting"
                    else f"Cinder reports status '{raw_status}'."
                )
            ),
        }
        if not _has_failure_since(cluster_id, check_started_at):
            _cache_set((cluster_id, backup_id), entry, time.monotonic())
        results[str(task_id)] = entry

    if failed_summary is not None:
        _record_cluster_failure_cooldown(cluster_id, failed_summary, time.monotonic())
        cluster_error = {
            "cluster_id": cluster_id,
            "cluster_name": cluster_name,
            "error": failed_summary,
            "count": failed_count,
        }
    elif responded:
        _clear_cluster_failure_cooldown(cluster_id, if_before=check_started_at)
    return results, cluster_error, responded


@bp.route("/api/backups/live-status")
@login_required
def live_status():
    raw_ids = request.args.get("ids", "")
    parsed_ids = []
    for part in raw_ids.split(","):
        num = _parse_pg_int(part)
        if num is not None:
            parsed_ids.append(num)
        if len(parsed_ids) >= MAX_PER_PAGE:
            break

    now_utc = datetime.now(timezone.utc)
    if not parsed_ids:
        return jsonify({
            "statuses": {},
            "freshness_utc": now_utc.strftime("%H:%M UTC"),
            "freshness_iso": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "responded_clusters": 0,
            "total_clusters": 0,
            "cluster_errors": [],
        })

    if not _live_check_semaphore.acquire(timeout=0.5):
        return jsonify({
            "error": "live_status_busy",
            "message": "Live status checks are busy. Showing database-recorded status; try again shortly.",
        }), 429

    try:
        fresh = request.args.get("fresh", "").strip().lower() in {"1", "true", "yes"}
        rows = db.list_backup_catalog_by_ids(parsed_ids)
        clusters, decrypt_errors = db.list_clusters_tolerant()
        recovery_timeout = max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5)))

        grouped = {}
        statuses = {}
        missing_cluster_errors = {}

        for row in rows:
            task_id = row["id"]
            backup_id = row.get("source_backup_id")
            cluster_id = row.get("source_cluster_id")
            deletion_origin = row.get("deletion_origin")
            is_manual = deletion_origin == "manual"
            if row.get("deletion_deleted_at") is not None:
                statuses[str(task_id)] = {
                    "task_id": task_id,
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": row.get("source_cluster_name") or "",
                    "deletion_status": "deleted",
                    "deletion_origin": deletion_origin or "retention",
                    "live_status": "deleted",
                    "live_label": "Deleted manually" if is_manual else "Deleted by retention",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "cached": False,
                    "note": (
                        "Backup was deleted manually and verified absent."
                        if is_manual
                        else "Backup has a recorded deletion marker."
                    ),
                }
                continue
            if row.get("deletion_attempted_at") is not None:
                statuses[str(task_id)] = {
                    "task_id": task_id,
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": row.get("source_cluster_name") or "",
                    "deletion_status": "deleting",
                    "deletion_origin": deletion_origin or "retention",
                    "live_status": "deleting",
                    "live_label": "Pending manual deletion" if is_manual else "Deletion attempted",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "cached": False,
                    "note": (
                        "Manual deletion was attempted. Result is unverified; verify in OpenStack Cinder."
                        if is_manual
                        else "Deletion was attempted for this backup."
                    ),
                }
                continue
            if row.get("deletion_requested_at") is not None:
                statuses[str(task_id)] = {
                    "task_id": task_id,
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": row.get("source_cluster_name") or "",
                    "deletion_status": "pending_delete",
                    "deletion_origin": deletion_origin or "retention",
                    "live_status": "deleting",
                    "live_label": "Pending manual deletion" if is_manual else "Pending deletion",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "cached": False,
                    "note": (
                        "Manual deletion is pending verification."
                        if is_manual
                        else "Backup is queued for deletion."
                    ),
                }
                continue
            if row.get("status") != "succeeded" or not backup_id:
                continue
            if cluster_id in decrypt_errors:
                cname = row.get("source_cluster_name") or f"Cluster #{cluster_id}"
                err_msg = decrypt_errors[cluster_id]
                statuses[str(task_id)] = {
                    "task_id": task_id,
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": cname,
                    "deletion_status": None,
                    "deletion_origin": None,
                    "live_status": "not_checked",
                    "live_label": "Not checked",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "cached": False,
                    "note": f"Not checked: {err_msg}",
                }
                err = missing_cluster_errors.setdefault(cluster_id, {
                    "cluster_id": cluster_id,
                    "cluster_name": cname,
                    "error": err_msg,
                    "count": 0,
                })
                err["count"] += 1
                continue
            cluster = clusters.get(cluster_id)
            if not cluster:
                cname = row.get("source_cluster_name") or "Removed cluster"
                statuses[str(task_id)] = {
                    "task_id": task_id,
                    "backup_id": backup_id,
                    "cluster_id": cluster_id,
                    "cluster_name": cname,
                    "deletion_status": None,
                    "deletion_origin": None,
                    "live_status": "not_checked",
                    "live_label": "Not checked",
                    "size_gib": None,
                    "has_dependent_backups": None,
                    "checked_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "cached": False,
                    "note": "Source cluster configuration is unavailable.",
                }
                key = cluster_id if cluster_id is not None else "missing"
                err = missing_cluster_errors.setdefault(key, {
                    "cluster_id": cluster_id,
                    "cluster_name": cname,
                    "error": f"{cname} configuration is unavailable.",
                    "count": 0,
                })
                err["count"] += 1
                continue
            grouped.setdefault(cluster_id, []).append(row)

        total_clusters = len(grouped) + len(missing_cluster_errors)
        responded_clusters = 0
        cluster_errors = list(missing_cluster_errors.values())

        if grouped:
            max_workers = min(len(grouped), LIVE_STATUS_MAX_WORKERS)
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(
                        _check_cluster_backups,
                        clusters[cid],
                        c_rows,
                        recovery_timeout,
                        fresh,
                    ): cid
                    for cid, c_rows in grouped.items()
                }
                for future in as_completed(futures):
                    cid = futures[future]
                    try:
                        c_results, c_error, c_responded = future.result()
                    except Exception:  # noqa: BLE001
                        logger.warning("Unexpected error checking live status for cluster %s", cid, exc_info=True)
                        cname = clusters[cid]["name"]
                        c_rows = grouped[cid]
                        c_responded = False
                        c_error = {
                            "cluster_id": cid,
                            "cluster_name": cname,
                            "error": f"Could not check {cname}.",
                            "count": len(c_rows),
                        }
                        c_results = {
                            str(r["id"]): {
                                "task_id": r["id"],
                                "backup_id": r["source_backup_id"],
                                "cluster_id": cid,
                                "cluster_name": cname,
                                "deletion_status": None,
                                "deletion_origin": None,
                                "live_status": "not_checked",
                                "live_label": "Not checked",
                                "size_gib": None,
                                "has_dependent_backups": None,
                                "checked_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "cached": False,
                                "note": f"Not checked: Could not check {cname}.",
                            }
                            for r in c_rows
                        }
                    statuses.update(c_results)
                    if c_error is not None:
                        cluster_errors.append(c_error)
                    if c_responded and c_error is None:
                        responded_clusters += 1

        cluster_errors.sort(key=lambda e: (e.get("cluster_name") or "").lower())
        return jsonify({
            "statuses": statuses,
            "freshness_utc": now_utc.strftime("%H:%M UTC"),
            "freshness_iso": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "responded_clusters": responded_clusters,
            "total_clusters": total_clusters,
            "cluster_errors": cluster_errors,
        })
    finally:
        _live_check_semaphore.release()
