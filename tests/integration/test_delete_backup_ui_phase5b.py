"""Phase 5B UI integration tests: Delete Backup modal, origin labels, RBAC, and PR #35 follow-ups."""
from datetime import datetime
import json
import re
import time
from unittest.mock import patch

from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest

from app import db
from app.db.schema import backup_schedules, retention_deletions, retention_policies, tasks
from app.routes import backup_catalog as catalog_routes
from app.routes.backup_catalog import clear_live_status_cache
from app.services.backup_deletion import DeletionResult
from app.services.openstack import OpenStackError
from tests.conftest import csrf_token, set_task_fields

UUID_ELIGIBLE = "11111111-1111-4111-8111-111111111111"
UUID_SIBLING = "22222222-2222-4222-8222-222222222222"
UUID_POLICY = "33333333-3333-4333-8333-333333333333"
UUID_PARENT = "44444444-4444-4444-8444-444444444444"
UUID_CHILD = "55555555-5555-4555-8555-555555555555"
UUID_LAST = "66666666-6666-4666-8666-666666666666"
UUID_MANUAL_DEL = "77777777-7777-4777-8777-777777777777"
UUID_RET_DEL = "88888888-8888-4888-8888-888888888888"
UUID_MANUAL_PEND = "99999999-9999-4999-8999-999999999999"
UUID_RET_PEND = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
UUID_TRANSITION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
UUID_CINDER_ERR = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client, "/login")
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def _create_cluster(name):
    return db.create_cluster(
        name=name,
        auth_url=f"https://{name}.example.com:5000/v3",
        auth_method="password",
        username="u",
        password="secret-password",
        project_name="proj",
        project_id="proj-1",
        user_domain="Default",
        project_domain="Default",
        region="RegionOne",
        verify_ssl=True,
    )


def _create_backup(
    cluster_id,
    vol_name,
    *,
    vol_id=None,
    backup_id=None,
    status="succeeded",
    stage="succeeded",
    backup_mode="full",
    is_incremental=False,
    parent_backup_id=None,
    schedule_id=None,
    created_at=None,
    finished_at=None,
):
    tid, _ = db.create_task(
        task_type="backup",
        volume_id=vol_id or f"vol-{vol_name}",
        volume_name=vol_name,
        source_cluster_id=cluster_id,
        backup_mode=backup_mode,
        created_by="admin",
    )
    fields = {
        "status": status,
        "stage": stage,
        "source_backup_id": backup_id,
        "is_incremental": is_incremental,
        "parent_backup_id": parent_backup_id,
        "schedule_id": schedule_id,
    }
    if created_at is not None:
        fields["created_at"] = created_at
    if finished_at is not None:
        fields["finished_at"] = finished_at
        fields["updated_at"] = finished_at
    set_task_fields(tid, **fields)
    return tid


def _extract_delete_meta(html):
    match = re.search(r'<script type="application/json" id="catalog-delete-meta">(.*?)</script>', html, re.S)
    assert match, "Missing catalog-delete-meta JSON script in detail panel"
    return json.loads(match.group(1))


@pytest.fixture(autouse=True)
def _reset_live_cache():
    clear_live_status_cache()
    yield
    clear_live_status_cache()


def test_single_linear_alembic_head():
    cfg = Config("alembic.ini")
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    assert heads[0] == "20270102_5b_delete_intent"


def test_delete_backup_modal_markup_rbac_and_guard_metadata(app, client):
    with app.app_context():
        db.create_user("ops_user", "operator-pass-123", "operator")
        db.create_user("view_user", "viewer-pass-1234", "viewer")
        east = _create_cluster("east-prod")

        with db.db_cursor() as conn:
            pol_id = conn.execute(
                retention_policies.insert().values(name="Nightly 7d", max_age_days=7, max_copies=None)
            ).inserted_primary_key[0]
            sched_id = conn.execute(
                backup_schedules.insert().values(
                    name="Prod Nightly",
                    cluster_id=east,
                    volume_id="vol-policy",
                    volume_name="policy-db",
                    cron_utc="0 3 * * *",
                    backup_mode="full",
                    enabled=True,
                    next_run_at=datetime(2027, 1, 3, 3, 0),
                    retention_policy_id=pol_id,
                )
            ).inserted_primary_key[0]

        t_eligible = _create_backup(east, "billing-worker", vol_id="vol-bill", backup_id=UUID_ELIGIBLE)
        _create_backup(east, "billing-worker", vol_id="vol-bill", backup_id=UUID_SIBLING)
        # Manual copy sitting on a policy-protected volume MUST be flagged policy-protected!
        t_policy_manual = _create_backup(east, "policy-db", vol_id="vol-policy", backup_id=UUID_POLICY, schedule_id=None)
        _create_backup(east, "policy-db", vol_id="vol-policy", backup_id="33333333-3333-4333-8333-333333333334", schedule_id=sched_id)
        t_parent = _create_backup(east, "chain-db", vol_id="vol-chain", backup_id=UUID_PARENT)
        _create_backup(
            east, "chain-db", vol_id="vol-chain", backup_id=UUID_CHILD,
            backup_mode="incremental", is_incremental=True, parent_backup_id=UUID_PARENT,
        )
        t_last = _create_backup(east, "solo-db", vol_id="vol-solo", backup_id=UUID_LAST)
        t_failed = _create_backup(east, "broken-db", vol_id="vol-brk", backup_id=None, status="failed", stage="failed")

    # Admin sees dialog, Delete Backup button, separated contrast cards, and accurate guard metadata
    _login(client, "admin", "test-password")
    elig_html = client.get(f"/backups?detail={t_eligible}").data.decode()
    assert 'id="catalog-delete-dialog"' in elig_html
    assert 'id="catalog-delete-open-btn"' in elig_html
    assert 'id="delete-confirm-input"' in elig_html
    assert 'id="delete-confirm-submit" disabled' in elig_html
    assert "planned for Phase 5B" not in elig_html
    assert "Remove from history" in elig_html
    assert "Delete Backup" in elig_html
    assert "catalog-filter-detail" in elig_html

    meta_elig = _extract_delete_meta(elig_html)
    assert meta_elig["backup_id"] == UUID_ELIGIBLE
    assert meta_elig["delete_url"] == f"/backups/{east}/{UUID_ELIGIBLE}/delete"
    assert meta_elig["is_admin"] is True
    assert meta_elig["backup_is_verified"] is True
    assert meta_elig["has_valid_uuid"] is True
    assert meta_elig["is_policy_protected"] is False
    assert meta_elig["is_last_copy"] is False
    assert meta_elig["child_count"] == 0
    assert meta_elig["has_active_restore"] is False
    assert meta_elig["cluster_busy"] is False
    assert meta_elig["other_cluster_pending_deletion"] is False

    # Manual backup on a scheduled volume reports policy_protected=True
    meta_pol = _extract_delete_meta(client.get(f"/backups?detail={t_policy_manual}").data.decode())
    assert meta_pol["is_policy_protected"] is True

    # Parent backup reports child IDs for dependency guard
    meta_par = _extract_delete_meta(client.get(f"/backups?detail={t_parent}").data.decode())
    assert meta_par["child_count"] == 1
    assert meta_par["child_ids"] == [UUID_CHILD]

    # Solo backup reports is_last_copy=True
    meta_last = _extract_delete_meta(client.get(f"/backups?detail={t_last}").data.decode())
    assert meta_last["is_last_copy"] is True

    # Failed backup shows Remove from history (strictly separated) and NO Delete Backup button
    fail_html = client.get(f"/backups?detail={t_failed}").data.decode()
    assert "Remove from history" in fail_html
    assert "does NOT delete the backup in OpenStack Cinder" in fail_html
    assert 'id="catalog-delete-open-btn"' not in fail_html

    # Operator & viewer NEVER get the delete modal or active Delete Backup button
    for uname, pwd in (("ops_user", "operator-pass-123"), ("view_user", "viewer-pass-1234")):
        c = app.test_client()
        _login(c, uname, pwd)
        html = c.get(f"/backups?detail={t_eligible}").data.decode()
        assert "Only administrators can delete OpenStack Cinder backups." in html
        assert 'id="catalog-delete-dialog"' not in html
        assert 'id="catalog-delete-open-btn"' not in html


def test_origin_aware_deletion_labels_ssr_and_api(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        t_man_del = _create_backup(east, "man-del-vol", backup_id=UUID_MANUAL_DEL)
        t_ret_del = _create_backup(east, "ret-del-vol", backup_id=UUID_RET_DEL)
        t_man_pend = _create_backup(east, "man-pend-vol", backup_id=UUID_MANUAL_PEND)
        t_ret_pend = _create_backup(east, "ret-pend-vol", backup_id=UUID_RET_PEND)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id=UUID_MANUAL_DEL, task_id=t_man_del,
                origin="manual", actor="admin",
                requested_at=datetime(2027, 1, 2, 1, 0),
                attempted_at=datetime(2027, 1, 2, 1, 0),
                deleted_at=datetime(2027, 1, 2, 1, 1),
            ))
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id=UUID_RET_DEL, task_id=t_ret_del,
                origin="retention", actor="retention",
                requested_at=datetime(2027, 1, 2, 1, 0),
                attempted_at=datetime(2027, 1, 2, 1, 0),
                deleted_at=datetime(2027, 1, 2, 1, 1),
            ))
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id=UUID_MANUAL_PEND, task_id=t_man_pend,
                origin="manual", actor="admin",
                requested_at=datetime(2027, 1, 2, 2, 0),
                attempted_at=datetime(2027, 1, 2, 2, 0),
            ))
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id=UUID_RET_PEND, task_id=t_ret_pend,
                origin="retention", actor="retention",
                requested_at=datetime(2027, 1, 2, 2, 0),
            ))

    # Detail SSR: manual deleted never says "Deleted by retention"
    man_del_html = client.get(f"/backups?detail={t_man_del}").data.decode()
    man_del_panel = man_del_html.split('id="catalog-detail-panel"', 1)[1].split("</aside>", 1)[0]
    assert "Deleted manually" in man_del_panel
    assert "Deleted by retention" not in man_del_panel
    assert "data-detail-restore-link" not in man_del_panel

    ret_del_html = client.get(f"/backups?detail={t_ret_del}").data.decode()
    ret_del_panel = ret_del_html.split('id="catalog-detail-panel"', 1)[1].split("</aside>", 1)[0]
    assert "Deleted by retention" in ret_del_panel

    # Pending manual deletion keeps row in polling list and uses manual wording
    man_pend_html = client.get(f"/backups?detail={t_man_pend}").data.decode()
    man_pend_panel = man_pend_html.split('id="catalog-detail-panel"', 1)[1].split("</aside>", 1)[0]
    assert "Pending manual deletion" in man_pend_panel
    assert "Pending retention delete" not in man_pend_panel
    assert "Deleted by retention" not in man_pend_panel
    page_ids_attr = man_pend_html.split('data-page-ids="', 1)[1].split('"', 1)[0].split(",")
    assert str(t_man_pend) in page_ids_attr
    assert str(t_ret_pend) in page_ids_attr
    assert str(t_man_del) not in page_ids_attr
    assert str(t_ret_del) not in page_ids_attr
    assert 'id="catalog-delete-open-btn" data-delete-open disabled' in man_pend_html

    # /api/backups exposes deletion_origin
    api_items = {i["id"]: i for i in client.get("/api/backups").get_json()["items"]}
    assert api_items[t_man_del]["deletion_origin"] == "manual"
    assert api_items[t_man_del]["db_status_label"] == "Deleted manually"
    assert api_items[t_ret_del]["deletion_origin"] == "retention"
    assert api_items[t_ret_del]["db_status_label"] == "Deleted by retention"
    assert api_items[t_man_pend]["deletion_origin"] == "manual"
    assert api_items[t_man_pend]["db_status_label"] == "Pending manual deletion"

    # /api/backups/live-status emits explicit deletion_status and deletion_origin
    live = client.get(f"/api/backups/live-status?ids={t_man_del},{t_ret_del},{t_man_pend},{t_ret_pend}").get_json()
    assert live["statuses"][str(t_man_del)]["deletion_status"] == "deleted"
    assert live["statuses"][str(t_man_del)]["deletion_origin"] == "manual"
    assert live["statuses"][str(t_man_del)]["live_label"] == "Deleted manually"
    assert live["statuses"][str(t_ret_del)]["deletion_status"] == "deleted"
    assert live["statuses"][str(t_ret_del)]["deletion_origin"] == "retention"
    assert live["statuses"][str(t_ret_del)]["live_label"] == "Deleted by retention"
    assert live["statuses"][str(t_man_pend)]["deletion_status"] == "deleting"
    assert live["statuses"][str(t_man_pend)]["deletion_origin"] == "manual"
    assert live["statuses"][str(t_man_pend)]["live_label"] == "Pending manual deletion"
    assert live["statuses"][str(t_ret_pend)]["deletion_status"] == "pending_delete"
    assert live["statuses"][str(t_ret_pend)]["deletion_origin"] == "retention"
    assert live["statuses"][str(t_ret_pend)]["live_label"] == "Pending deletion"


def test_delete_endpoint_status_codes_csrf_and_rbac(app, client):
    with app.app_context():
        db.create_user("ops_user", "operator-pass-123", "operator")
        east = _create_cluster("east-prod")
        _create_backup(east, "target-vol", backup_id=UUID_ELIGIBLE)

    # Non-admin gets 403 (operator has no delete modal form; read CSRF from meta tag on /backups)
    _login(client, "ops_user", "operator-pass-123")
    ops_html = client.get("/backups").data.decode()
    tok_ops = re.search(r'<meta name="csrf-token" content="([^"]+)"', ops_html).group(1)
    r403 = client.post(
        f"/backups/{east}/{UUID_ELIGIBLE}/delete",
        json={"confirm_backup_id": UUID_ELIGIBLE},
        headers={"X-CSRF-Token": tok_ops},
    )
    assert r403.status_code == 403

    # Admin CSRF checks: missing / duplicate header / mismatch
    client.get("/logout")
    _login(client, "admin", "test-password")
    tok = csrf_token(client, "/backups")
    url = f"/backups/{east}/{UUID_ELIGIBLE}/delete"

    r_missing_csrf = client.post(url, json={"confirm_backup_id": UUID_ELIGIBLE})
    assert r_missing_csrf.status_code == 400
    assert r_missing_csrf.get_json()["reason"] == "invalid_csrf"

    r_dup_csrf = client.post(
        url,
        json={"confirm_backup_id": UUID_ELIGIBLE},
        headers=[("X-CSRF-Token", tok), ("X-CSRF-Token", tok)],
    )
    assert r_dup_csrf.status_code == 400
    assert r_dup_csrf.get_json()["reason"] == "invalid_csrf"

    # cluster_id=0 -> 400, confirmation mismatch -> 400, SQLite -> 503 locking_unavailable
    r_zero = client.post(
        f"/backups/0/{UUID_ELIGIBLE}/delete",
        json={"confirm_backup_id": UUID_ELIGIBLE},
        headers={"X-CSRF-Token": tok},
    )
    assert r_zero.status_code == 400

    r_mismatch = client.post(
        url,
        json={"confirm_backup_id": UUID_SIBLING},
        headers={"X-CSRF-Token": tok},
    )
    assert r_mismatch.status_code == 400
    assert r_mismatch.get_json()["reason"] == "confirmation_mismatch"

    r_503 = client.post(
        url,
        json={"confirm_backup_id": UUID_ELIGIBLE},
        headers={"X-CSRF-Token": tok},
    )
    assert r_503.status_code == 503
    assert r_503.get_json()["reason"] == "locking_unavailable"

    # Verify JSON forwarding for 200, 202, 409, and 401
    for mock_res, expected_status, expected_body in (
        (DeletionResult("deleted", "verified_absent", 200), 200, {"status": "deleted", "reason": "verified_absent"}),
        (DeletionResult("unverified", "result_unknown", 202), 202, {"status": "unverified", "reason": "result_unknown"}),
        (DeletionResult("blocked", "dependent_backup", 409), 409, {"status": "blocked", "reason": "dependent_backup"}),
        (DeletionResult("blocked", "policy_protected", 409), 409, {"status": "blocked", "reason": "policy_protected"}),
        (DeletionResult("blocked", "session_expired", 401), 401, {"error": "session_expired"}),
    ):
        with patch("app.routes.backups.manual_delete_backup", return_value=mock_res):
            resp = client.post(
                url,
                json={"confirm_backup_id": UUID_ELIGIBLE},
                headers={"X-CSRF-Token": tok},
            )
            assert resp.status_code == expected_status
            assert resp.get_json() == expected_body


@patch("app.routes.backup_catalog.OpenStackClient")
def test_pr35_followup_explicit_null_and_transitions(mock_os, app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        t_trans = _create_backup(east, "trans-vol", backup_id=UUID_TRANSITION)
        t_cinder = _create_backup(east, "cinder-vol", backup_id=UUID_CINDER_ERR)

    cinder_state = {UUID_TRANSITION: "available", UUID_CINDER_ERR: "deleting"}

    class FakeClient:
        def __init__(self, _cluster, **_kwargs):
            pass

        def get_backup(self, bid):
            return {
                "id": bid,
                "status": cinder_state[bid],
                "size": 42,
                "has_dependent_backups": False,
            }

    mock_os.side_effect = FakeClient

    # Explicit null deletion_status & deletion_origin even for raw Cinder status "deleting"
    r0 = client.get(f"/api/backups/live-status?ids={t_cinder}&fresh=1").get_json()
    e_c0 = r0["statuses"][str(t_cinder)]
    assert "deletion_status" in e_c0 and e_c0["deletion_status"] is None
    assert "deletion_origin" in e_c0 and e_c0["deletion_origin"] is None
    assert e_c0["live_status"] == "deleting"

    # Cinder deleting -> error_deleting transition (not sticky!)
    cinder_state[UUID_CINDER_ERR] = "error_deleting"
    clear_live_status_cache()
    r_err = client.get(f"/api/backups/live-status?ids={t_cinder}&fresh=1").get_json()
    e_c1 = r_err["statuses"][str(t_cinder)]
    assert e_c1["deletion_status"] is None
    assert e_c1["deletion_origin"] is None
    assert e_c1["live_status"] == "error_deleting"
    assert e_c1["live_label"] == "Error deleting"

    # pending -> attempted -> withdrawn -> available (explicit null)
    with app.app_context(), db.db_cursor() as conn:
        conn.execute(retention_deletions.insert().values(
            cluster_id=east, backup_id=UUID_TRANSITION, task_id=t_trans,
            origin="manual", actor="admin",
            requested_at=datetime(2027, 1, 2, 3, 0),
        ))
    r_pend = client.get(f"/api/backups/live-status?ids={t_trans}").get_json()["statuses"][str(t_trans)]
    assert r_pend["deletion_status"] == "pending_delete"
    assert r_pend["deletion_origin"] == "manual"
    assert r_pend["live_label"] == "Pending manual deletion"

    with app.app_context(), db.db_cursor() as conn:
        conn.execute(retention_deletions.update().where(
            retention_deletions.c.task_id == t_trans,
        ).values(attempted_at=datetime(2027, 1, 2, 3, 1)))
    r_att = client.get(f"/api/backups/live-status?ids={t_trans}").get_json()["statuses"][str(t_trans)]
    assert r_att["deletion_status"] == "deleting"
    assert r_att["deletion_origin"] == "manual"

    # Withdraw marker -> MUST emit explicit null and return Cinder available again!
    with app.app_context(), db.db_cursor() as conn:
        conn.execute(retention_deletions.delete().where(retention_deletions.c.task_id == t_trans))
    r_withdrawn = client.get(f"/api/backups/live-status?ids={t_trans}").get_json()["statuses"][str(t_trans)]
    assert "deletion_status" in r_withdrawn and r_withdrawn["deletion_status"] is None
    assert "deletion_origin" in r_withdrawn and r_withdrawn["deletion_origin"] is None
    assert r_withdrawn["live_status"] == "available"
    assert r_withdrawn["size_gib"] == 42

    # pending -> deleted transition
    with app.app_context(), db.db_cursor() as conn:
        conn.execute(retention_deletions.insert().values(
            cluster_id=east, backup_id=UUID_TRANSITION, task_id=t_trans,
            origin="manual", actor="admin",
            requested_at=datetime(2027, 1, 2, 3, 5),
            attempted_at=datetime(2027, 1, 2, 3, 5),
            deleted_at=datetime(2027, 1, 2, 3, 6),
        ))
    r_del = client.get(f"/api/backups/live-status?ids={t_trans}").get_json()["statuses"][str(t_trans)]
    assert r_del["deletion_status"] == "deleted"
    assert r_del["deletion_origin"] == "manual"
    assert r_del["live_label"] == "Deleted manually"


@patch("app.routes.backup_catalog.OpenStackClient")
def test_pr35_followup_warm_cache_dropped_on_failed_fresh(mock_os, app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        t1 = _create_backup(east, "cache-vol-1", backup_id=UUID_ELIGIBLE)

    mode = {"fail": False, "calls": 0}

    class FakeClient:
        def __init__(self, _cluster, **_kwargs):
            pass

        def get_backup(self, bid):
            mode["calls"] += 1
            if mode["fail"]:
                raise OpenStackError("boom timeout", code="timeout")
            return {"id": bid, "status": "available", "size": 25, "has_dependent_backups": False}

    mock_os.side_effect = FakeClient

    # 1. Warm cache with available
    r_warm = client.get(f"/api/backups/live-status?ids={t1}").get_json()
    assert r_warm["statuses"][str(t1)]["live_status"] == "available"
    assert r_warm["statuses"][str(t1)]["deletion_status"] is None
    assert mode["calls"] == 1

    # 2. Failed fresh=1 MUST evict warm cache entry and report error count 1
    mode["fail"] = True
    catalog_routes._cluster_last_fresh.clear()
    r_fail = client.get(f"/api/backups/live-status?ids={t1}&fresh=1").get_json()
    assert r_fail["statuses"][str(t1)]["live_status"] == "not_checked"
    assert r_fail["statuses"][str(t1)]["deletion_status"] is None
    assert len(r_fail["cluster_errors"]) == 1
    assert r_fail["cluster_errors"][0]["count"] == 1
    assert mode["calls"] == 2

    # 3. Held fresh=1 within 3s cooldown MUST NOT re-serve stale cached "available" with count 0!
    r_held = client.get(f"/api/backups/live-status?ids={t1}&fresh=1").get_json()
    assert r_held["statuses"][str(t1)]["live_status"] == "not_checked"
    assert len(r_held["cluster_errors"]) == 1
    assert r_held["cluster_errors"][0]["count"] == 1
    assert mode["calls"] == 2

    # 4. Recovery after cooldown expires
    mode["fail"] = False
    with catalog_routes._cache_lock:
        catalog_routes._cluster_last_fresh[east] = time.monotonic() - (catalog_routes.FRESH_REFRESH_COOLDOWN + 1.0)
        catalog_routes._cluster_recent_failure[east] = (
            time.monotonic() - (catalog_routes.FRESH_REFRESH_COOLDOWN + 1.0),
            "old",
        )
    r_rec = client.get(f"/api/backups/live-status?ids={t1}&fresh=1").get_json()
    assert r_rec["statuses"][str(t1)]["live_status"] == "available"
    assert r_rec["cluster_errors"] == []
    assert mode["calls"] == 3


def test_pr35_followup_empty_page_with_open_offpage_detail(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        t1 = _create_backup(east, "offpage-vol", backup_id=UUID_ELIGIBLE)

    # Filter matches zero rows, yet detail panel opens an eligible backup -> panel_id set, page_ids empty, Refresh enabled!
    html = client.get(f"/backups?q=does-not-exist-xyz&detail={t1}").data.decode()
    assert 'data-page-ids=""' in html
    assert f'data-panel-id="{t1}"' in html
    assert 'id="catalog-refresh-btn"' in html
    btn_tag = re.search(r'<button[^>]*id="catalog-refresh-btn"[^>]*>', html, re.S).group(0)
    assert "disabled" not in btn_tag


def test_delete_backup_postgres_parity(pg_app):
    with pg_app.app_context():
        east = _create_cluster("pg-east")
        t_elig = _create_backup(east, "pg-elig", vol_id="vol-pg-elig", backup_id=UUID_ELIGIBLE)
        t_sib = _create_backup(east, "pg-elig", vol_id="vol-pg-elig", backup_id=UUID_SIBLING)
        t_last = _create_backup(east, "pg-last", vol_id="vol-pg-last", backup_id=UUID_LAST)
        t_unver = _create_backup(east, "pg-unver", vol_id="vol-pg-unver", backup_id=UUID_PARENT, status="failed", stage="unverified")

        d_elig = db.get_backup_catalog_detail(t_elig)
        assert d_elig["is_last_copy"] is False
        assert d_elig["cluster_busy"] is True  # unverified task on same cluster
        assert d_elig["has_valid_uuid"] is True
        assert d_elig["backup_is_verified"] is True

        # Clear unverified task -> cluster_busy becomes False
        with db.db_cursor() as conn:
            conn.execute(tasks.update().where(tasks.c.id == t_unver).values(stage="failed"))
        assert db.get_backup_catalog_detail(t_elig)["cluster_busy"] is False
        assert db.get_backup_catalog_detail(t_last)["is_last_copy"] is True

        # Manual deleted marker reports "Deleted manually" and origin="manual"
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id=UUID_SIBLING, task_id=t_sib,
                origin="manual", actor="admin",
                requested_at=datetime(2027, 1, 2, 4, 0),
                attempted_at=datetime(2027, 1, 2, 4, 0),
                deleted_at=datetime(2027, 1, 2, 4, 1),
            ))
        # Once sibling is marked deleted, t_elig becomes the last surviving copy!
        assert db.get_backup_catalog_detail(t_elig)["is_last_copy"] is True
        items = {i["source_backup_id"]: i for i in db.list_backup_catalog()}
        assert items[UUID_SIBLING]["retention_origin"] == "manual"
        assert items[UUID_SIBLING]["db_status_label"] == "Deleted manually"
