"""Parallel cross-cluster volume inventory aggregation with partial-failure isolation."""
import atexit
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from datetime import datetime, timezone
import logging
import math
import os
import threading
import time

from app import db
from app.formatting import format_utc
from app.services.openstack import OpenStackClient, OpenStackError, friendly_cluster_error, parse_size_gib

logger = logging.getLogger(__name__)

VOLUME_FETCH_MAX_WORKERS = 6
VOLUME_FETCH_EXECUTOR_MAX_WORKERS = 12
VOLUME_FETCH_MAX_QUEUED = 12
VOLUME_FETCH_MAX_INFLIGHT = VOLUME_FETCH_EXECUTOR_MAX_WORKERS + VOLUME_FETCH_MAX_QUEUED
VALID_COVERAGE = frozenset({"all", "with_backup", "without_backup"})
VALID_BOOTABLE = frozenset({"all", "true", "false"})
VALID_SORTS = frozenset({
    "name_asc", "name_desc", "size_desc", "size_asc", "cluster_asc", "last_backup_desc",
})


class _InflightSlot:
    __slots__ = ("_released",)

    def __init__(self):
        self._released = False

    def release(self):
        global _inflight_slots
        with _dispatch_cond:
            if self._released:
                return
            self._released = True
            if _inflight_slots > 0:
                _inflight_slots -= 1
            _dispatch_cond.notify_all()


_executor_lock = threading.Lock()
_inventory_executor = None
_dispatch_cond = threading.Condition(threading.Lock())
_inflight_slots = 0
_running_slots = 0
_peak_inflight = 0
_peak_running = 0
_rejected_overload = 0


def _acquire_inflight_slot(deadline, *, max_wait=None):
    """Reserve one global running+queued executor slot before calling executor.submit()."""
    global _inflight_slots, _peak_inflight, _rejected_overload
    cap_deadline = deadline if max_wait is None else min(deadline, time.monotonic() + max_wait)
    with _dispatch_cond:
        while _inflight_slots >= VOLUME_FETCH_MAX_INFLIGHT:
            remaining = cap_deadline - time.monotonic()
            if remaining <= 0:
                if time.monotonic() >= deadline:
                    _rejected_overload += 1
                return None
            _dispatch_cond.wait(timeout=remaining)
        _inflight_slots += 1
        if _inflight_slots > _peak_inflight:
            _peak_inflight = _inflight_slots
        return _InflightSlot()


def get_inventory_executor_stats():
    """Return non-secret metrics for the process-wide bounded inventory executor."""
    with _dispatch_cond:
        return {
            "inflight_slots": _inflight_slots,
            "running_slots": _running_slots,
            "peak_inflight": _peak_inflight,
            "peak_running": _peak_running,
            "rejected_overload": _rejected_overload,
            "max_per_request": VOLUME_FETCH_MAX_WORKERS,
            "max_workers": VOLUME_FETCH_EXECUTOR_MAX_WORKERS,
            "max_queued": VOLUME_FETCH_MAX_QUEUED,
            "max_inflight": VOLUME_FETCH_MAX_INFLIGHT,
        }


def _get_inventory_executor():
    global _inventory_executor
    with _executor_lock:
        if _inventory_executor is None:
            _inventory_executor = ThreadPoolExecutor(
                max_workers=VOLUME_FETCH_EXECUTOR_MAX_WORKERS,
                thread_name_prefix="opsdras-vol-inv",
            )
        return _inventory_executor


def shutdown_inventory_executor(wait=False):
    """Shut down the shared bounded volume inventory executor cleanly."""
    global _inventory_executor
    with _executor_lock:
        executor = _inventory_executor
        _inventory_executor = None
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=True)


def _reset_executor_after_fork():
    global _executor_lock, _inventory_executor, _dispatch_cond
    global _inflight_slots, _running_slots, _peak_inflight, _peak_running, _rejected_overload
    _executor_lock = threading.Lock()
    _inventory_executor = None
    _dispatch_cond = threading.Condition(threading.Lock())
    _inflight_slots = 0
    _running_slots = 0
    _peak_inflight = 0
    _peak_running = 0
    _rejected_overload = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_executor_after_fork)

atexit.register(shutdown_inventory_executor)


def _is_bootable(raw_val):
    if isinstance(raw_val, bool):
        return raw_val
    return str(raw_val or "").strip().lower() == "true"


def _fetch_one_cluster(cluster_cfg, volume_timeout, auth_timeout, *, deadline, client_cls=None):
    cluster_id = cluster_cfg["id"]
    cluster_name = cluster_cfg["name"]
    started = time.perf_counter()
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        timeout_exc = OpenStackError(
            f"[{cluster_name}] timed out after {volume_timeout}s",
            code="timeout",
            retryable=True,
        )
        summary, _detail = friendly_cluster_error(cluster_name, timeout_exc)
        return cluster_id, cluster_name, [], {
            "cluster_id": cluster_id,
            "cluster_name": cluster_name,
            "ok": False,
            "status": "error",
            "volume_count": 0,
            "latency_ms": max(1, round((time.perf_counter() - started) * 1000)),
            "error_code": "timeout",
            "error_summary": summary,
            "fetched_at_utc": fetched_at,
        }
    factory = client_cls if client_cls is not None else OpenStackClient
    client = None
    try:
        client = factory(
            cluster_cfg,
            timeout=volume_timeout,
            deadline=deadline,
            auth_timeout=min(auth_timeout, remaining),
            retry_on_401=False,
        )
        raw_volumes = client.list_volumes()
        latency_ms = max(1, round((time.perf_counter() - started) * 1000))
        return cluster_id, cluster_name, raw_volumes, {
            "cluster_id": cluster_id,
            "cluster_name": cluster_name,
            "ok": True,
            "status": "ok",
            "volume_count": len(raw_volumes),
            "latency_ms": latency_ms,
            "error_code": None,
            "error_summary": None,
            "fetched_at_utc": fetched_at,
        }
    except OpenStackError as exc:
        latency_ms = max(1, round((time.perf_counter() - started) * 1000))
        summary, _detail = friendly_cluster_error(cluster_name, exc)
        return cluster_id, cluster_name, [], {
            "cluster_id": cluster_id,
            "cluster_name": cluster_name,
            "ok": False,
            "status": "error",
            "volume_count": 0,
            "latency_ms": latency_ms,
            "error_code": getattr(exc, "code", "openstack_error"),
            "error_summary": summary,
            "fetched_at_utc": fetched_at,
        }
    except Exception:  # noqa: BLE001
        logger.warning("Unexpected error fetching volumes for cluster %s", cluster_id, exc_info=True)
        latency_ms = max(1, round((time.perf_counter() - started) * 1000))
        return cluster_id, cluster_name, [], {
            "cluster_id": cluster_id,
            "cluster_name": cluster_name,
            "ok": False,
            "status": "error",
            "volume_count": 0,
            "latency_ms": latency_ms,
            "error_code": "unexpected_error",
            "error_summary": f"Could not load data from {cluster_name}.",
            "fetched_at_utc": fetched_at,
        }
    finally:
        if client is not None:
            closer = getattr(client, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass


def _normalize_filters(
    *,
    q="",
    coverage="all",
    state="all",
    bootable="all",
    sort="name_asc",
    page=1,
    per_page=15,
):
    search_q = (q or "").strip()
    cov = (coverage or "all").strip().lower()
    if cov not in VALID_COVERAGE:
        cov = "all"
    st = (state or "all").strip().lower()
    if not st:
        st = "all"
    boot = (bootable or "all").strip().lower()
    if boot not in VALID_BOOTABLE:
        boot = "all"
    sort_key = (sort or "name_asc").strip().lower()
    if sort_key not in VALID_SORTS:
        sort_key = "name_asc"
    page_num = max(1, int(page or 1))
    page_size = max(1, min(100, int(per_page or 15)))
    return search_q, cov, st, boot, sort_key, page_num, page_size


def _sort_items(items, sort_key):
    if sort_key == "name_desc":
        return sorted(items, key=lambda v: ((v["name"] or v["id"]).lower(), v["cluster_name"].lower()), reverse=True)
    if sort_key == "size_desc":
        return sorted(items, key=lambda v: (v["size_gib"] or -1, (v["name"] or v["id"]).lower()), reverse=True)
    if sort_key == "size_asc":
        return sorted(items, key=lambda v: (v["size_gib"] if v["size_gib"] is not None else 10**9, (v["name"] or v["id"]).lower()))
    if sort_key == "cluster_asc":
        return sorted(items, key=lambda v: (v["cluster_name"].lower(), (v["name"] or v["id"]).lower()))
    if sort_key == "last_backup_desc":
        return sorted(
            items,
            key=lambda v: (v["last_succeeded_iso"] or "", (v["name"] or v["id"]).lower()),
            reverse=True,
        )
    return sorted(items, key=lambda v: ((v["name"] or v["id"]).lower(), v["cluster_name"].lower()))


def fetch_volumes_inventory(
    *,
    cluster_id=None,
    q="",
    coverage="all",
    state="all",
    bootable="all",
    sort="name_asc",
    page=1,
    per_page=15,
    volume_timeout=12.0,
    auth_timeout=5.0,
    client_cls=None,
):
    """Fetch live volumes across all configured clusters (or one selected cluster).

    Returns normalized items, coverage counts, available states, per-cluster status
    entries, and partial-failure flags so a single failing cluster never hides healthy ones.
    """
    search_q, cov, st, boot, sort_key, page_num, page_size = _normalize_filters(
        q=q, coverage=coverage, state=state, bootable=bootable, sort=sort, page=page, per_page=per_page,
    )
    now_dt = datetime.now(timezone.utc)
    fetched_at_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    fetched_display = now_dt.strftime("%d %b %Y · %H:%M UTC")

    all_clusters = db.list_clusters()
    empty_result = {
        "clusters": all_clusters,
        "selected_cluster": None,
        "items": [],
        "all_items": [],
        "total_volumes": 0,
        "page": 1,
        "per_page": page_size,
        "total_pages": 1,
        "coverage_counts": {"all": 0, "with_backup": 0, "without_backup": 0},
        "available_states": [],
        "cluster_statuses": [],
        "total_clusters": 0,
        "responded_clusters": 0,
        "failed_clusters": 0,
        "partial": False,
        "all_failed": False,
        "fetched_at_utc": fetched_at_utc,
        "fetched_utc": fetched_display,
        "filters": {
            "cluster_id": cluster_id,
            "q": search_q,
            "coverage": cov,
            "state": st,
            "bootable": boot,
            "sort": sort_key,
        },
        "error": None,
    }
    if not all_clusters:
        empty_result["error"] = (
            "Selected cluster not found."
            if cluster_id is not None
            else "No clusters configured yet. Go to Clusters to add one."
        )
        return empty_result

    if cluster_id is not None:
        selected = next((c for c in all_clusters if c["id"] == cluster_id), None)
        if not selected:
            empty_result["error"] = "Selected cluster not found."
            return empty_result
        target_clusters = [selected]
        empty_result["selected_cluster"] = selected
    else:
        target_clusters = all_clusters

    effective_volume_timeout = max(0.1, float(volume_timeout))
    effective_auth_timeout = min(effective_volume_timeout, max(0.1, float(auth_timeout)))
    inventory_deadline = time.monotonic() + effective_volume_timeout

    def _run_one(cfg):
        return _fetch_one_cluster(
            cfg,
            effective_volume_timeout,
            effective_auth_timeout,
            deadline=inventory_deadline,
            client_cls=client_cls,
        )

    def _run_tracked(cfg, slot):
        global _running_slots, _peak_running
        with _dispatch_cond:
            _running_slots += 1
            if _running_slots > _peak_running:
                _peak_running = _running_slots
        try:
            return _run_one(cfg)
        finally:
            with _dispatch_cond:
                if _running_slots > 0:
                    _running_slots -= 1
            # Release slot only after the worker thread actually exits _run_one.
            slot.release()

    def _timeout_status(cfg, *, code="timeout"):
        exc = OpenStackError(
            f"[{cfg['name']}] timed out after {effective_volume_timeout}s",
            code=code,
            retryable=True,
        )
        summary, _detail = friendly_cluster_error(cfg["name"], exc)
        return {
            "cluster_id": cfg["id"],
            "cluster_name": cfg["name"],
            "ok": False,
            "status": "error",
            "volume_count": 0,
            "latency_ms": max(1, round(effective_volume_timeout * 1000)),
            "error_code": code,
            "error_summary": summary,
            "fetched_at_utc": fetched_at_utc,
        }

    cluster_statuses = []
    combined_items = []
    raw_by_cluster = {}

    if len(target_clusters) == 1:
        cid, cname, raw_vols, status_entry = _run_one(target_clusters[0])
        cluster_statuses.append(status_entry)
        if status_entry["ok"]:
            raw_by_cluster[cid] = (cname, raw_vols)
    else:
        executor = _get_inventory_executor()
        pending_queue = list(target_clusters)
        active_futures = {}

        while pending_queue or active_futures:
            # Dispatch incrementally while respecting both per-request and global running+queued limits.
            while pending_queue and len(active_futures) < VOLUME_FETCH_MAX_WORKERS:
                remaining = inventory_deadline - time.monotonic()
                if remaining <= 0:
                    break
                max_wait = 0.02 if active_futures else remaining
                slot = _acquire_inflight_slot(inventory_deadline, max_wait=max_wait)
                if slot is None:
                    break
                cfg = pending_queue.pop(0)
                try:
                    future = executor.submit(_run_tracked, cfg, slot)
                except Exception:  # noqa: BLE001
                    slot.release()
                    cluster_statuses.append(_timeout_status(cfg, code="executor_unavailable"))
                    continue
                active_futures[future] = (cfg, slot)

            remaining = inventory_deadline - time.monotonic()
            if remaining <= 0:
                break

            if not active_futures:
                if not pending_queue:
                    break
                continue

            wait_timeout = min(remaining, 0.05) if pending_queue else remaining
            done, _not_done = wait_futures(
                list(active_futures.keys()),
                timeout=max(0.001, wait_timeout),
                return_when=FIRST_COMPLETED,
            )
            for future in done:
                cfg, slot = active_futures.pop(future)
                try:
                    cid, cname, raw_vols, status_entry = future.result()
                except Exception:  # noqa: BLE001
                    logger.warning("Unexpected future error for cluster %s", cfg["id"], exc_info=True)
                    cluster_statuses.append(_timeout_status(cfg, code="unexpected_error"))
                else:
                    cluster_statuses.append(status_entry)
                    if status_entry["ok"]:
                        raw_by_cluster[cid] = (cname, raw_vols)

        # On deadline expiry, cancel unstarted futures and keep slots held by still-running tasks.
        for future, (cfg, slot) in list(active_futures.items()):
            if future.cancel():
                slot.release()
            cluster_statuses.append(_timeout_status(cfg, code="timeout"))
        for cfg in pending_queue:
            cluster_statuses.append(_timeout_status(cfg, code="timeout"))

    cluster_statuses.sort(key=lambda s: s["cluster_name"].lower())
    available_states = set()
    backup_stats_by_cluster = {}

    for cid, (cname, raw_vols) in raw_by_cluster.items():
        vol_ids = [v.get("id") for v in raw_vols if isinstance(v, dict) and v.get("id")]
        stats_map = db.backup_stats_for_volumes(cid, vol_ids)
        backup_stats_by_cluster[cid] = stats_map
        for v in raw_vols:
            if not isinstance(v, dict):
                continue
            vid = v.get("id") or ""
            vname = (v.get("name") or "").strip()
            vstatus = (v.get("status") or "unknown").strip().lower()
            available_states.add(vstatus)
            size_gib = parse_size_gib(v)
            bootable_flag = _is_bootable(v.get("bootable"))
            vstats = stats_map.get(vid) or {}
            backup_count = int(vstats.get("count") or 0)
            last_dt = vstats.get("last_succeeded_at")
            last_iso = last_dt.isoformat() if hasattr(last_dt, "isoformat") else (str(last_dt) if last_dt else None)
            combined_items.append({
                "id": vid,
                "name": vname,
                "display_name": vname or "(unnamed)",
                "cluster_id": cid,
                "cluster_name": cname,
                "size": v.get("size"),
                "size_gib": size_gib,
                "status": vstatus,
                "bootable": bootable_flag,
                "backup_count": backup_count,
                "has_backup": backup_count > 0,
                "last_succeeded_at": format_utc(last_dt) if last_dt else None,
                "last_succeeded_raw": last_dt,
                "last_succeeded_iso": last_iso,
                "last_backup_id": vstats.get("last_backup_id"),
            })

    total_clusters = len(cluster_statuses)
    responded_clusters = sum(1 for s in cluster_statuses if s["ok"])
    failed_clusters = total_clusters - responded_clusters
    partial = 0 < failed_clusters < total_clusters
    all_failed = total_clusters > 0 and responded_clusters == 0

    with_backup_count = sum(1 for item in combined_items if item["has_backup"])
    coverage_counts = {
        "all": len(combined_items),
        "with_backup": with_backup_count,
        "without_backup": len(combined_items) - with_backup_count,
    }

    filtered = combined_items
    if search_q:
        q_lower = search_q.lower()
        filtered = [
            item for item in filtered
            if q_lower in item["name"].lower()
            or q_lower in item["id"].lower()
            or q_lower in item["cluster_name"].lower()
        ]
    if cov == "with_backup":
        filtered = [item for item in filtered if item["has_backup"]]
    elif cov == "without_backup":
        filtered = [item for item in filtered if not item["has_backup"]]
    if st != "all":
        filtered = [item for item in filtered if item["status"] == st]
    if boot == "true":
        filtered = [item for item in filtered if item["bootable"]]
    elif boot == "false":
        filtered = [item for item in filtered if not item["bootable"]]

    sorted_items = _sort_items(filtered, sort_key)
    total_volumes = len(sorted_items)
    total_pages = max(1, math.ceil(total_volumes / page_size))
    if page_num > total_pages:
        page_num = total_pages
    start_idx = (page_num - 1) * page_size
    page_items = sorted_items[start_idx : start_idx + page_size]

    error_msg = None
    if all_failed:
        if len(cluster_statuses) == 1:
            error_msg = cluster_statuses[0]["error_summary"]
        else:
            error_msg = f"All {failed_clusters} clusters failed to respond. Retry individual clusters below."

    empty_result.update({
        "items": page_items,
        "all_items": combined_items,
        "backup_stats_by_cluster": backup_stats_by_cluster,
        "total_volumes": total_volumes,
        "page": page_num,
        "per_page": page_size,
        "total_pages": total_pages,
        "coverage_counts": coverage_counts,
        "available_states": sorted(available_states),
        "cluster_statuses": cluster_statuses,
        "total_clusters": total_clusters,
        "responded_clusters": responded_clusters,
        "failed_clusters": failed_clusters,
        "partial": partial,
        "all_failed": all_failed,
        "error": error_msg,
    })
    return empty_result
