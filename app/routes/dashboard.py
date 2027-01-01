from datetime import datetime, timezone

from flask import Blueprint, g, render_template

from app import db
from app.routes.backups import _enrich_task_view
from app.security.auth import login_required

bp = Blueprint("dashboard", __name__)


@bp.route("/dashboard")
@login_required
def index():
    counts = db.task_tab_counts()
    g.attention_count = int(counts.get("attention", 0))

    stats = db.dashboard_stats()
    unverified_count = db.count_attention_tasks(only_unverified=True)
    failed_only_count = max(0, counts["attention"] - unverified_count)

    shortcut_rows = db.list_attention_tasks(limit=1)
    shortcut_task = _enrich_task_view(shortcut_rows[0]) if shortcut_rows else None

    attention_items = [_enrich_task_view(t) for t in db.list_attention_tasks(limit=4)]
    in_progress_items = [_enrich_task_view(t) for t in db.list_in_progress_tasks(limit=4)]
    route_items = (attention_items + in_progress_items)[:4]

    recent_tasks = [_enrich_task_view(t) for t in db.list_tasks(limit=8)]

    now_utc = datetime.now(timezone.utc)
    activity_30d = db.daily_backup_counts(days=30, now=now_utc)
    activity_totals = {
        30: sum(d["count"] for d in activity_30d),
        14: sum(d["count"] for d in activity_30d[-14:]),
        7: sum(d["count"] for d in activity_30d[-7:]),
    }
    activity_max = max((d["count"] for d in activity_30d), default=0)
    default_day = next((d for d in reversed(activity_30d) if d["count"] > 0), activity_30d[-1] if activity_30d else None)

    last_restore = _enrich_task_view(stats["last_restore"]) if stats.get("last_restore") else None

    return render_template(
        "dashboard.html",
        stats=stats,
        counts=counts,
        unverified_count=unverified_count,
        failed_only_count=failed_only_count,
        shortcut_task=shortcut_task,
        route_items=route_items,
        recent_tasks=recent_tasks,
        last_restore=last_restore,
        activity_30d=activity_30d,
        activity_totals=activity_totals,
        activity_max=activity_max,
        default_day=default_day,
        snapshot_utc=now_utc.strftime("%d %b %Y · %H:%M UTC"),
    )
