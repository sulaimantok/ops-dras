from flask import Blueprint, render_template, request, session

from app import db
from app.routes.backups import _enrich_task_view
from app.security.auth import login_required

bp = Blueprint("topology", __name__)


def _route_sort_key(task):
    if task.get("is_unverified"):
        return (0, -task["id"])
    if task.get("status") == "running":
        return (1, -task["id"])
    if task.get("status") == "queued":
        return (2, -task["id"])
    return (3, -task["id"])


def _build_session_test_summary(route, session_results):
    if not route:
        return None
    src_id = route.get("source_cluster_id")
    dst_id = route.get("dest_cluster_id")
    checked_ids = []
    for cid in (src_id, dst_id):
        if cid is not None and cid not in checked_ids:
            checked_ids.append(cid)
    if not checked_ids:
        return None

    passed = 0
    failed = 0
    tested = 0
    for cid in checked_ids:
        entry = session_results.get(str(cid))
        if isinstance(entry, dict):
            tested += 1
            if entry.get("ok"):
                passed += 1
            else:
                failed += 1

    total = len(checked_ids)
    if tested == 0:
        return {
            "tone": "muted",
            "label": "Session test: not run",
            "detail": "Run connection checks on Clusters. Results live in this browser session only.",
        }
    if passed == total:
        noun = "test" if total == 1 else "tests"
        return {
            "tone": "ok",
            "label": f"Session test: {passed} {noun} passed",
            "detail": "Recorded in your current browser session only (not persisted across users or logins).",
        }
    if failed > 0:
        return {
            "tone": "bad",
            "label": f"Session test: {passed}/{total} passed ({failed} failed)",
            "detail": "Recorded in your current browser session only. Check Clusters to re-test.",
        }
    return {
        "tone": "wait",
        "label": f"Session test: {passed}/{total} passed",
        "detail": "Not all clusters in this route have been tested in this browser session.",
    }


def _build_route_milestones(route):
    src_cluster = route.get("source_cluster_name") or "Source cluster"
    dst_cluster = route.get("dest_cluster_name") or "Destination cluster"
    dest_label = route.get("dest_volume_label") or f"a new volume on {dst_cluster}"

    if route.get("is_unverified"):
        final_title = "Result unknown"
        final_tone = "warn"
        final_detail = (
            f"Outcome could not be verified (stage: {route.get('stage') or 'unverified'}). "
            f"Check {dest_label} on {dst_cluster} in OpenStack before any retry."
        )
    elif route.get("status") == "failed":
        final_title = "Failed"
        final_tone = "bad"
        final_detail = route.get("message") or f"Restore failed at stage {route.get('stage') or 'failed'}."
    elif route.get("status") == "running" or route.get("restore_requested_at") is not None:
        final_title = route.get("progress_label") or "In progress"
        final_tone = "info"
        final_detail = route.get("message") or f"Current recorded stage: {route.get('stage') or route.get('status')}."
    else:
        final_title = "Waiting to start"
        final_tone = "muted"
        final_detail = (
            "Task is queued. Stage timestamps are not stored separately; "
            "only recorded tasks timestamps are shown."
        )

    final_ts = route.get("finished_at") or route.get("updated_at")
    return [
        {
            "key": "queued",
            "title": "Queued",
            "cluster": src_cluster,
            "timestamp": route.get("created_at"),
            "tone": "info" if route.get("created_at") else "muted",
            "detail": f"Restore task #{route['id']} queued in ops-dras database.",
        },
        {
            "key": "started",
            "title": "Worker started",
            "cluster": src_cluster,
            "timestamp": route.get("started_at"),
            "tone": "info" if route.get("started_at") else "muted",
            "detail": (
                f"Worker began processing task #{route['id']}. "
                "Individual export/import timestamps are not stored separately."
                if route.get("started_at")
                else "Not recorded yet."
            ),
        },
        {
            "key": "requested",
            "title": "Restore requested",
            "cluster": dst_cluster,
            "timestamp": route.get("restore_requested_at"),
            "tone": "info" if route.get("restore_requested_at") else "muted",
            "detail": (
                f"Cinder accepted the restore request on {dst_cluster}."
                if route.get("restore_requested_at")
                else "Not recorded yet (or restore request not yet accepted by Cinder)."
            ),
        },
        {
            "key": "current",
            "title": final_title,
            "cluster": dst_cluster,
            "timestamp": final_ts,
            "tone": final_tone,
            "detail": final_detail,
            "is_current": True,
        },
    ]


def _load_enriched_eligible_restore(task_id, cluster_names):
    raw = db.get_task(task_id)
    if not raw or raw.get("task_type") != "restore":
        return None
    # Restores are never superseded (only failed backups can be superseded), so active buckets
    # are exactly status in ('queued', 'running', 'failed').
    if raw.get("status") not in ("queued", "running", "failed"):
        return None
    enriched = dict(raw)
    enriched["source_cluster_name"] = cluster_names.get(raw.get("source_cluster_id"))
    enriched["dest_cluster_name"] = cluster_names.get(raw.get("dest_cluster_id"))
    return _enrich_task_view(enriched)


@bp.route("/topology")
@login_required
def index():
    clusters = db.list_clusters()
    cluster_names = {c["id"]: c["name"] for c in clusters}
    attention_raw = db.list_attention_tasks(limit=25, task_type="restore")
    progress_raw = db.list_in_progress_tasks(limit=25, task_type="restore")

    routes = [_enrich_task_view(t) for t in (attention_raw + progress_raw)]
    routes.sort(key=_route_sort_key)

    requested_task_id = request.args.get("task", type=int)
    selected_route = None
    missing_task_id = None
    if requested_task_id is not None:
        selected_route = next((r for r in routes if r["id"] == requested_task_id), None)
        if selected_route is None:
            selected_route = _load_enriched_eligible_restore(requested_task_id, cluster_names)
            if selected_route is not None:
                routes.append(selected_route)
                routes.sort(key=_route_sort_key)
        if selected_route is None:
            missing_task_id = requested_task_id
    elif routes:
        selected_route = routes[0]

    session_results = session.get("cluster_test_results", {})
    session_test_summary = _build_session_test_summary(selected_route, session_results)
    milestones = _build_route_milestones(selected_route) if selected_route else []

    return render_template(
        "topology.html",
        clusters=clusters,
        routes=routes,
        selected_route=selected_route,
        missing_task_id=missing_task_id,
        session_test_summary=session_test_summary,
        milestones=milestones,
    )
