"""Versioned REST API v1 and OpenAPI 3.1 contract for the Hybrid UI."""
from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import Conflict

from app import db
from app.formatting import DEFAULT_BACKUP_MODE, format_utc
from app.security.auth import get_current_user, login_required, roles_required
from app.security.csrf import token as csrf_token
from app.security.network import get_client_ip
from app.services.volume_inventory import fetch_volumes_inventory
from app.version import __version__

bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")

VALID_BACKUP_MODES = frozenset({"full", "incremental", "automatic"})


def _serialize_volume_item(item):
    return {
        "id": item["id"],
        "name": item["name"],
        "display_name": item["display_name"],
        "cluster_id": item["cluster_id"],
        "cluster_name": item["cluster_name"],
        "size_gib": item["size_gib"],
        "status": item["status"],
        "bootable": item["bootable"],
        "backup_count": item["backup_count"],
        "has_backup": item["has_backup"],
        "last_succeeded_at": item["last_succeeded_at"],
        "last_succeeded_iso": item["last_succeeded_iso"],
        "last_backup_id": item["last_backup_id"],
    }


def build_openapi_spec():
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "ops-dras API",
            "version": __version__,
            "description": "Versioned control-plane REST API for ops-dras Hybrid UI.",
        },
        "components": {
            "securitySchemes": {
                "sessionCookie": {"type": "apiKey", "in": "cookie", "name": "session"},
                "csrfHeader": {"type": "apiKey", "in": "header", "name": "X-CSRF-Token"},
            },
            "schemas": {
                "ErrorResponse": {
                    "type": "object",
                    "required": ["error"],
                    "properties": {"error": {"type": "string"}},
                },
                "ClusterStatus": {
                    "type": "object",
                    "required": ["cluster_id", "cluster_name", "ok", "status", "volume_count"],
                    "properties": {
                        "cluster_id": {"type": "integer"},
                        "cluster_name": {"type": "string"},
                        "ok": {"type": "boolean"},
                        "status": {"type": "string", "enum": ["ok", "error"]},
                        "volume_count": {"type": "integer"},
                        "latency_ms": {"type": "integer"},
                        "error_code": {"type": ["string", "null"]},
                        "error_summary": {"type": ["string", "null"]},
                        "fetched_at_utc": {"type": "string"},
                    },
                },
                "VolumeItem": {
                    "type": "object",
                    "required": ["id", "cluster_id", "cluster_name", "status", "bootable", "backup_count", "has_backup"],
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "display_name": {"type": "string"},
                        "cluster_id": {"type": "integer"},
                        "cluster_name": {"type": "string"},
                        "size_gib": {"type": ["integer", "null"]},
                        "status": {"type": "string"},
                        "bootable": {"type": "boolean"},
                        "backup_count": {"type": "integer"},
                        "has_backup": {"type": "boolean"},
                        "last_succeeded_at": {"type": ["string", "null"]},
                        "last_succeeded_iso": {"type": ["string", "null"]},
                        "last_backup_id": {"type": ["string", "null"]},
                    },
                },
                "VolumeBackupRequest": {
                    "type": "object",
                    "required": ["cluster_id", "volume_id"],
                    "properties": {
                        "cluster_id": {"type": "integer"},
                        "volume_id": {"type": "string", "minLength": 1},
                        "volume_name": {"type": "string"},
                        "backup_mode": {"type": "string", "enum": ["full", "incremental", "automatic"]},
                    },
                },
            },
        },
        "security": [{"sessionCookie": []}],
        "paths": {
            "/api/v1/openapi.json": {
                "get": {
                    "summary": "Retrieve OpenAPI 3.1 specification",
                    "responses": {"200": {"description": "OpenAPI document"}, "401": {"description": "Session expired"}},
                }
            },
            "/api/v1/session": {
                "get": {
                    "summary": "Current authenticated session metadata and CSRF token",
                    "responses": {"200": {"description": "Session metadata"}, "401": {"description": "Session expired"}},
                }
            },
            "/api/v1/clusters": {
                "get": {
                    "summary": "List registered clusters without secrets",
                    "responses": {"200": {"description": "Cluster list"}, "401": {"description": "Session expired"}},
                }
            },
            "/api/v1/volumes": {
                "get": {
                    "summary": "List volumes across all permitted clusters (or a single cluster)",
                    "parameters": [
                        {"name": "cluster_id", "in": "query", "schema": {"type": "integer"}},
                        {"name": "q", "in": "query", "schema": {"type": "string"}},
                        {"name": "state", "in": "query", "schema": {"type": "string"}},
                        {"name": "coverage", "in": "query", "schema": {"type": "string", "enum": ["all", "with_backup", "without_backup"]}},
                        {"name": "bootable", "in": "query", "schema": {"type": "string", "enum": ["all", "true", "false"]}},
                        {"name": "sort", "in": "query", "schema": {"type": "string", "enum": ["name_asc", "name_desc", "size_desc", "size_asc", "cluster_asc", "last_backup_desc"]}},
                        {"name": "page", "in": "query", "schema": {"type": "integer", "minimum": 1}},
                        {"name": "per_page", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 100}},
                    ],
                    "responses": {
                        "200": {"description": "Aggregated volume inventory"},
                        "400": {"description": "Invalid cluster_id parameter"},
                        "401": {"description": "Session expired"},
                        "404": {"description": "Cluster not found"},
                    },
                }
            },
            "/api/v1/volumes/{cluster_id}/{volume_id}/detail": {
                "get": {
                    "summary": "Recovery points and related restore status for one volume",
                    "parameters": [
                        {"name": "cluster_id", "in": "path", "required": True, "schema": {"type": "integer"}},
                        {"name": "volume_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    ],
                    "responses": {
                        "200": {"description": "Volume drilldown detail"},
                        "401": {"description": "Session expired"},
                        "404": {"description": "Cluster not found"},
                    },
                }
            },
            "/api/v1/volumes/backup": {
                "post": {
                    "summary": "Queue a volume backup task",
                    "security": [{"sessionCookie": [], "csrfHeader": []}],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/VolumeBackupRequest"}}},
                    },
                    "responses": {
                        "202": {"description": "Backup task queued"},
                        "200": {"description": "Equivalent backup task already exists"},
                        "400": {"description": "Invalid request or CSRF token"},
                        "401": {"description": "Session expired"},
                        "403": {"description": "Insufficient role"},
                        "404": {"description": "Cluster not found"},
                        "409": {"description": "Cluster conflict"},
                    },
                }
            },
            "/api/v1/admin/users": {
                "get": {
                    "summary": "List users (admin only)",
                    "responses": {"200": {"description": "User list"}, "401": {"description": "Session expired"}, "403": {"description": "Admin role required"}},
                }
            },
            "/api/v1/admin/audit-logs": {
                "get": {
                    "summary": "List recent audit logs (admin only)",
                    "responses": {"200": {"description": "Audit log entries"}, "401": {"description": "Session expired"}, "403": {"description": "Admin role required"}},
                }
            },
        },
    }


@bp.get("/openapi.json")
@login_required
def openapi_spec():
    return jsonify(build_openapi_spec())


@bp.get("/session")
@login_required
def session_info():
    user = get_current_user()
    username = user["username"]
    return jsonify({
        "user": {
            "id": user["id"],
            "username": username,
            "display_name": user.get("display_name") or username,
            "role": user["role"],
            "initials": user.get("initials") or username[:2].upper(),
            "avatar_tone": user.get("avatar_tone") or "cobalt",
        },
        "csrf_token": csrf_token(),
        "version": __version__,
        "default_backup_mode": DEFAULT_BACKUP_MODE,
    })


@bp.get("/clusters")
@login_required
def list_clusters():
    return jsonify({
        "clusters": [
            {
                "id": c["id"],
                "name": c["name"],
                "region": c.get("region") or "RegionOne",
                "auth_method": c.get("auth_method") or "password",
                "verify_ssl": bool(c.get("verify_ssl")),
            }
            for c in db.list_cluster_summaries()
        ]
    })


@bp.get("/volumes")
@login_required
def list_volumes():
    cluster_id = request.args.get("cluster_id", type=int)
    raw_cluster_id = (request.args.get("cluster_id") or "").strip()
    if raw_cluster_id and cluster_id is None:
        return jsonify({"error": "invalid_cluster_id"}), 400
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 25, type=int)
    volume_timeout = max(0.1, float(current_app.config.get("VOLUME_LIST_TIMEOUT", 12)))
    auth_timeout = min(volume_timeout, max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5))))

    data = fetch_volumes_inventory(
        cluster_id=cluster_id,
        q=request.args.get("q") or "",
        coverage=request.args.get("coverage") or "all",
        state=request.args.get("state") or "all",
        bootable=request.args.get("bootable") or "all",
        sort=request.args.get("sort") or "name_asc",
        page=page or 1,
        per_page=per_page or 25,
        volume_timeout=volume_timeout,
        auth_timeout=auth_timeout,
    )
    if cluster_id is not None and data["selected_cluster"] is None:
        return jsonify({"error": "cluster_not_found"}), 404

    return jsonify({
        "items": [_serialize_volume_item(item) for item in data["items"]],
        "total_volumes": data["total_volumes"],
        "page": data["page"],
        "per_page": data["per_page"],
        "total_pages": data["total_pages"],
        "coverage_counts": data["coverage_counts"],
        "available_states": data["available_states"],
        "cluster_statuses": data["cluster_statuses"],
        "total_clusters": data["total_clusters"],
        "responded_clusters": data["responded_clusters"],
        "failed_clusters": data["failed_clusters"],
        "partial": data["partial"],
        "all_failed": data["all_failed"],
        "fetched_at_utc": data["fetched_at_utc"],
        "filters": data["filters"],
        "error": data["error"],
    })


@bp.get("/volumes/<int:cluster_id>/<volume_id>/detail")
@login_required
def volume_detail(cluster_id, volume_id):
    cluster = db.get_cluster(cluster_id)
    if not cluster:
        return jsonify({"error": "cluster_not_found"}), 404
    vid = (volume_id or "").strip()
    if not vid:
        return jsonify({"error": "invalid_volume_id"}), 400

    recovery_points = db.list_recovery_points_for_volume(cluster_id, vid, limit=5)
    raw_incident = db.related_restore_incident_for_volume(cluster_id, vid)
    incident = None
    if raw_incident:
        is_unverified = raw_incident.get("status") == "failed" and raw_incident.get("stage") == "unverified"
        incident = {
            "id": raw_incident["id"],
            "status": raw_incident.get("status"),
            "stage": raw_incident.get("stage"),
            "is_unverified": is_unverified,
            "state_class": "unknown" if is_unverified else ("pending" if raw_incident.get("status") in ("queued", "running") else "failed"),
            "message": raw_incident.get("message") or "",
        }
    return jsonify({
        "cluster_id": cluster_id,
        "cluster_name": cluster["name"],
        "volume_id": vid,
        "recovery_points": [
            {
                "id": rp["id"],
                "source_backup_id": rp["source_backup_id"],
                "finished_at_utc": format_utc(rp.get("finished_at") or rp.get("updated_at")),
            }
            for rp in recovery_points
        ],
        "incident": incident,
    })


@bp.post("/volumes/backup")
@roles_required("admin", "operator")
def queue_volume_backup():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid_json"}), 400

    raw_cluster_id = payload.get("cluster_id")
    if isinstance(raw_cluster_id, bool) or not isinstance(raw_cluster_id, int) or raw_cluster_id < 1:
        return jsonify({"error": "invalid_cluster_id"}), 400

    volume_id = payload.get("volume_id")
    if not isinstance(volume_id, str) or not volume_id.strip():
        return jsonify({"error": "invalid_volume_id"}), 400
    volume_id = volume_id.strip()

    raw_name = payload.get("volume_name")
    volume_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else volume_id

    backup_mode = payload.get("backup_mode") or DEFAULT_BACKUP_MODE
    if not isinstance(backup_mode, str) or backup_mode not in VALID_BACKUP_MODES:
        return jsonify({"error": "invalid_backup_mode"}), 400

    cluster = db.get_cluster(raw_cluster_id)
    if not cluster:
        return jsonify({"error": "cluster_not_found"}), 404

    actor = get_current_user()["username"]
    try:
        task_id, created = db.create_task(
            task_type="backup",
            volume_id=volume_id,
            volume_name=volume_name,
            source_cluster_id=raw_cluster_id,
            created_by=actor,
            status="queued",
            message="Queued",
            backup_mode=backup_mode,
            idempotency_key=f"backup:{raw_cluster_id}:{volume_id}",
            max_attempts=current_app.config["TASK_MAX_ATTEMPTS"],
        )
    except Conflict as exc:
        return jsonify({"error": "conflict", "detail": exc.description}), 409

    if created:
        db.create_audit_log(actor, "backup.queued", "task", task_id, ip_address=get_client_ip())
        return jsonify({
            "task_id": task_id,
            "created": True,
            "status": "queued",
            "backup_mode": backup_mode,
            "cluster_id": raw_cluster_id,
            "cluster_name": cluster["name"],
            "volume_id": volume_id,
            "volume_name": volume_name,
        }), 202

    return jsonify({
        "task_id": task_id,
        "created": False,
        "status": "queued",
        "message": f"An equivalent backup task already exists (task #{task_id})",
    }), 200


@bp.get("/admin/users")
@roles_required("admin")
def admin_users():
    return jsonify({
        "users": [
            {
                "id": u["id"],
                "username": u["username"],
                "role": u["role"],
                "created_at": format_utc(u.get("created_at")),
            }
            for u in db.list_users()
        ]
    })


@bp.get("/admin/audit-logs")
@roles_required("admin")
def admin_audit_logs():
    return jsonify({"audit_logs": db.list_audit_logs()})
