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


def test_cache_delete_eviction_and_stale_refill_race(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-race")
        t1 = _create_backup(east, "race-vol-1", backup_id=UUID_ELIGIBLE)
        t2 = _create_backup(east, "race-vol-2", backup_id=UUID_SIBLING)

    calls = {"mode": "ok"}

    class FakeClient:
        def __init__(self, _cluster, **_kwargs):
            pass

        def get_backup(self, bid):
            if calls["mode"] == "fail":
                raise OpenStackError("upstream timeout", code="timeout")
            if calls["mode"] == "slow_then_ok":
                # Simulate a failure recorded while this live check was already in flight.
                catalog_routes._record_cluster_failure_cooldown(east, "mid-flight outage", time.monotonic())
                return {"id": bid, "status": "available", "size": 10, "has_dependent_backups": False}
            return {"id": bid, "status": "available", "size": 10, "has_dependent_backups": False}

    with patch("app.routes.backup_catalog.OpenStackClient", side_effect=FakeClient):
        # Warm cache for UUID_ELIGIBLE and confirm key is stored
        warm = client.get(f"/api/backups/live-status?ids={t1}").get_json()
        assert warm["statuses"][str(t1)]["live_status"] == "available"
        assert (east, UUID_ELIGIBLE) in catalog_routes._live_status_cache

        # Failed fresh=1 explicitly evicts (east, UUID_ELIGIBLE) from _live_status_cache
        calls["mode"] = "fail"
        catalog_routes._cluster_last_fresh.clear()
        r_fail = client.get(f"/api/backups/live-status?ids={t1}&fresh=1").get_json()
        assert r_fail["statuses"][str(t1)]["live_status"] == "not_checked"
        assert (east, UUID_ELIGIBLE) not in catalog_routes._live_status_cache

        # Stale refill race: a check started before a newer failure MUST NOT cache success or clear cooldown
        clear_live_status_cache()
        calls["mode"] = "slow_then_ok"
        client.get(f"/api/backups/live-status?ids={t2}&fresh=1")
        assert (east, UUID_SIBLING) not in catalog_routes._live_status_cache
        assert catalog_routes._get_recent_cluster_failure(east, time.monotonic()) == "mid-flight outage"


def test_other_cluster_pending_deletion_and_idless_child_tasks(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-guards")
        t_elig = _create_backup(east, "elig-vol", vol_id="vol-e", backup_id=UUID_ELIGIBLE)
        _create_backup(east, "elig-vol", vol_id="vol-e", backup_id=UUID_SIBLING)
        t_other = _create_backup(east, "other-vol", vol_id="vol-o", backup_id=UUID_LAST)
        t_parent = _create_backup(east, "parent-vol", vol_id="vol-p", backup_id=UUID_PARENT)
        t_idless_fail = _create_backup(
            east, "parent-vol", vol_id="vol-p", backup_id=None,
            status="failed", stage="failed", backup_mode="incremental",
            is_incremental=True, parent_backup_id=UUID_PARENT,
        )
        t_failed_with_id = _create_backup(
            east, "parent-vol", vol_id="vol-p", backup_id=UUID_CHILD,
            status="failed", stage="failed", backup_mode="incremental",
            is_incremental=True, parent_backup_id=UUID_PARENT,
        )

        # Unconfirmed marker on another backup in the same cluster blocks t_elig
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id=UUID_LAST, task_id=t_other,
                origin="manual", actor="admin",
                requested_at=datetime(2027, 1, 2, 5, 0),
                attempted_at=datetime(2027, 1, 2, 5, 0),
            ))
        assert db.get_backup_catalog_detail(t_elig)["other_cluster_pending_deletion"] is True
        assert db.get_backup_catalog_detail(t_other)["other_cluster_pending_deletion"] is False

        # Once other backup deletion is confirmed, other_cluster_pending_deletion clears
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.update().where(
                retention_deletions.c.task_id == t_other,
            ).values(deleted_at=datetime(2027, 1, 2, 5, 2)))
        assert db.get_backup_catalog_detail(t_elig)["other_cluster_pending_deletion"] is False

        # Idless and failed-with-ID child tasks are exposed without inflating Phase 5A child_count
        parent_detail = db.get_backup_catalog_detail(t_parent)
        assert parent_detail["child_count"] == 0
        assert parent_detail["idless_child_tasks"] == [{"id": t_idless_fail, "status": "failed", "stage": "failed"}]
        assert parent_detail["blocking_child_tasks"] == [{
            "id": t_failed_with_id,
            "backup_id": UUID_CHILD,
            "status": "failed",
            "stage": "failed",
        }]

        # Marking the failed-with-ID child as confirmed deleted clears it from blocking_child_tasks
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id=UUID_CHILD, task_id=t_failed_with_id,
                origin="manual", actor="admin",
                requested_at=datetime(2027, 1, 2, 5, 3),
                attempted_at=datetime(2027, 1, 2, 5, 3),
                deleted_at=datetime(2027, 1, 2, 5, 4),
            ))
        assert db.get_backup_catalog_detail(t_parent)["blocking_child_tasks"] == []
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.delete().where(retention_deletions.c.task_id == t_failed_with_id))

    parent_html = client.get(f"/backups?detail={t_parent}").data.decode()
    meta = _extract_delete_meta(parent_html)
    assert meta["idless_child_tasks"] == [{"id": t_idless_fail, "status": "failed", "stage": "failed"}]
    assert meta["blocking_child_tasks"] == [{
        "id": t_failed_with_id,
        "backup_id": UUID_CHILD,
        "status": "failed",
        "stage": "failed",
    }]


def test_backup_catalog_js_delete_safety_behaviors():
    import shutil
    import subprocess
    from pathlib import Path

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node is required to execute backup_catalog.js behavior tests")

    js_path = Path(__file__).resolve().parents[2] / "app" / "static" / "js" / "backup_catalog.js"
    harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeClassList(initial = []) {
  const s = new Set(initial);
  return {
    add(...xs) { xs.forEach((x) => s.add(x)); },
    remove(...xs) { xs.forEach((x) => s.delete(x)); },
    toggle(x, force) { if (force === undefined) { if (s.has(x)) { s.delete(x); return false; } s.add(x); return true; } if (force) s.add(x); else s.delete(x); return force; },
    contains(x) { return s.has(x); },
  };
}

function makeEl(tag, id = "", attrs = {}) {
  const listeners = {};
  const el = {
    tagName: tag.toUpperCase(),
    id,
    value: "",
    textContent: "",
    className: "",
    hidden: false,
    disabled: false,
    open: false,
    title: "",
    href: "",
    action: "",
    content: attrs.content || "",
    dataset: { ...(attrs.dataset || {}) },
    attributes: { ...attrs },
    children: [],
    childNodes: [],
    isConnected: true,
    focused: false,
    classList: makeClassList(attrs.classes || []),
    style: {},
    setAttribute(k, v) { this.attributes[k] = String(v); if (k === "href") this.href = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k); },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    dispatch(type, ev = {}) {
      const event = {
        type, key: "", defaultPrevented: false, target: this,
        preventDefault() { this.defaultPrevented = true; },
        ...ev,
      };
      for (const fn of listeners[type] || []) fn(event);
      return event;
    },
    appendChild(c) { this.children.push(c); this.childNodes.push(c); return c; },
    insertBefore(c) { this.children.unshift(c); this.childNodes.unshift(c); return c; },
    replaceChildren(...cs) {
      this.children = cs.slice();
      this.childNodes = cs.slice();
      this.textContent = cs.map((c) => (typeof c === "string" ? c : c.textContent || "")).join("");
    },
    remove() { this.removed = true; },
    focus() { this.focused = true; doc.activeElement = this; },
    showModal() { this.open = true; this.attributes.open = ""; },
    close() { this.open = false; delete this.attributes.open; this.dispatch("close"); },
    closest() { return null; },
    querySelector(sel) {
      if (sel === "#catalog-delete-meta") return panelMetaEl;
      if (sel === "#catalog-danger-box") return dangerBox;
      if (sel === "#catalog-danger-copy") return dangerCopy;
      if (sel === "[data-delete-open]") return openDeleteBtn;
      if (sel === "[data-delete-cancel]") return closeBtn;
      if (sel === "[data-catalog-close]") return closeBtn;
      if (sel === "#catalog-detail-title") return detailTitle;
      if (sel.startsWith("[data-detail-restore-link=")) return restoreLink;
      if (sel.startsWith("[data-detail-actions=")) return actionsWrap;
      if (sel.startsWith("[data-detail-live-slot=")) return detailLiveSlot;
      if (sel.startsWith("[data-detail-size-slot=")) return detailSizeSlot;
      if (sel.startsWith("[data-detail-checked-slot=")) return detailCheckedSlot;
      if (sel.startsWith("[data-detail-retention-slot=")) return detailRetentionSlot;
      if (sel === 'input[name="csrf_token"]') return csrfInput;
      return null;
    },
    querySelectorAll() { return []; },
  };
  Object.defineProperty(el, "textContent", {
    get() {
      if (this._text !== undefined && this.children.length === 0) return this._text;
      if (this.children.length > 0) return this.children.map((c) => (typeof c === "string" ? c : c.textContent || "")).join("");
      return this._text || "";
    },
    set(v) { this._text = String(v); this.children = []; this.childNodes = []; },
    configurable: true,
  });
  return el;
}

const UUID_A = "11111111-aaaa-4111-8bbb-11111111111c";
const UUID_B = "22222222-bbbb-4222-8ccc-22222222222d";

const metaA = {
  task_id: 1, cluster_id: 10, cluster_name: "west", volume_name: "vol-alpha",
  backup_id: UUID_A, delete_url: `/backups/10/${UUID_A}/delete`,
  origin_label: "Manual", is_admin: true, backup_is_verified: true, has_valid_uuid: true,
  has_active_restore: false, is_policy_protected: false, is_last_copy: false,
  child_ids: [], child_count: 0, idless_child_tasks: [], cluster_busy: false,
  retention_state: "", retention_origin: "", other_cluster_pending_deletion: false,
};
const metaB = {
  task_id: 2, cluster_id: 10, cluster_name: "west", volume_name: "vol-beta",
  backup_id: UUID_B, delete_url: `/backups/10/${UUID_B}/delete`,
  origin_label: "Manual", is_admin: true, backup_is_verified: true, has_valid_uuid: true,
  has_active_restore: false, is_policy_protected: false, is_last_copy: false,
  child_ids: [], child_count: 0, idless_child_tasks: [], cluster_busy: false,
  retention_state: "", retention_origin: "", other_cluster_pending_deletion: false,
};

let currentPanelMeta = metaA;
const panelMetaEl = makeEl("script", "catalog-delete-meta");
panelMetaEl.textContent = JSON.stringify(metaA);
const dangerBox = makeEl("div", "catalog-danger-box");
const dangerCopy = makeEl("p", "catalog-danger-copy");
const openDeleteBtn = makeEl("button", "catalog-delete-open-btn");
const closeBtn = makeEl("button");
const detailTitle = makeEl("h2", "catalog-detail-title");
const csrfInput = makeEl("input"); csrfInput.value = "tok-1";
const actionsWrap = makeEl("div");
let restoreLink = makeEl("a");
actionsWrap.insertBefore = (c) => { restoreLink = c; actionsWrap.children.unshift(c); return c; };
const origRestoreRemove = restoreLink.remove;
restoreLink.remove = function() { restoreLink = null; origRestoreRemove.call(this); };

const detailLiveSlot = makeEl("span");
const detailSizeSlot = makeEl("dd");
const detailCheckedSlot = makeEl("dd");
const detailRetentionSlot = makeEl("dd");
detailRetentionSlot.dataset = { baseRetentionLabel: "Manual / unprotected" };

const rowA = makeEl("tr", "", { dataset: { taskId: "1", deletionState: "", recordedLabel: "Recorded", recordedTone: "ok" } });
const rowB = makeEl("tr", "", { dataset: { taskId: "2", deletionState: "", recordedLabel: "Recorded", recordedTone: "ok" } });
const statusSlotA = makeEl("td"); const statusSlotB = makeEl("td");
const sizeSlotA = makeEl("td"); const sizeSlotB = makeEl("td");

const detailPanel = makeEl("aside", "catalog-detail-panel", { dataset: { detailTaskId: "1", liveEligible: "1", deletionState: "", restoreHref: "/protection?tab=restore" } });
const liveBar = makeEl("div", "catalog-live-bar", { dataset: { pageIds: "1,2", panelId: "1" } });
const liveDot = makeEl("span", "catalog-live-dot");
const liveText = makeEl("span", "catalog-live-text");
const refreshBtn = makeEl("button", "catalog-refresh-btn");
const actionBanner = makeEl("div", "catalog-action-banner");
const partialBanner = makeEl("div", "catalog-partial-banner");
const layoutEl = makeEl("div", "catalog-layout");
const detailHost = makeEl("div", "catalog-detail-host");
const deleteDialog = makeEl("dialog", "catalog-delete-dialog");
const deleteTitle = makeEl("h2", "delete-dialog-title");
const deleteSub = makeEl("p", "delete-dialog-sub");
const deleteBanner = makeEl("div", "delete-dialog-banner");
const deleteGuardSection = makeEl("div", "delete-guard-section");
const deleteGuardList = makeEl("ul", "delete-guard-list");
const deleteForm = makeEl("form", "delete-backup-form");
const deleteConfirmField = makeEl("div", "delete-confirm-field");
const deleteConfirmTarget = makeEl("code", "delete-confirm-target");
const deleteConfirmInput = makeEl("input", "delete-confirm-input");
const deleteConfirmSubmit = makeEl("button", "delete-confirm-submit");

const byId = {
  "catalog-live-bar": liveBar, "catalog-live-dot": liveDot, "catalog-live-text": liveText,
  "catalog-refresh-btn": refreshBtn, "catalog-action-banner": actionBanner, "catalog-partial-banner": partialBanner,
  "catalog-layout": layoutEl, "catalog-detail-host": detailHost, "catalog-delete-dialog": deleteDialog,
  "delete-dialog-title": deleteTitle, "delete-dialog-sub": deleteSub, "delete-dialog-banner": deleteBanner,
  "delete-guard-section": deleteGuardSection, "delete-guard-list": deleteGuardList, "delete-backup-form": deleteForm,
  "delete-confirm-field": deleteConfirmField, "delete-confirm-target": deleteConfirmTarget,
  "delete-confirm-input": deleteConfirmInput, "delete-confirm-submit": deleteConfirmSubmit,
  "catalog-detail-panel": detailPanel,
};

const docListeners = {};
const doc = {
  hidden: false, activeElement: null,
  getElementById(id) { return byId[id] || null; },
  createElement(t) { return makeEl(t); },
  createTextNode(t) { return { textContent: String(t) }; },
  addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  dispatch(type, ev) { for (const fn of docListeners[type] || []) fn(ev); },
  querySelector(sel) {
    if (sel === 'meta[name="csrf-token"]') return { content: "csrf-tok" };
    if (sel === '.catalog-row[data-task-id="1"]') return rowA;
    if (sel === '.catalog-row[data-task-id="2"]') return rowB;
    if (sel === '[data-status-slot="1"]') return statusSlotA;
    if (sel === '[data-status-slot="2"]') return statusSlotB;
    if (sel === '[data-size-slot="1"]') return sizeSlotA;
    if (sel === '[data-size-slot="2"]') return sizeSlotB;
    if (sel === '[data-detail-live-slot="1"]') return detailLiveSlot;
    if (sel === '[data-detail-size-slot="1"]') return detailSizeSlot;
    if (sel === '[data-detail-checked-slot="1"]') return detailCheckedSlot;
    if (sel === '[data-detail-retention-slot="1"]') return detailRetentionSlot;
    return null;
  },
  querySelectorAll() { return []; },
};

function switchDetail(meta) {
  currentPanelMeta = meta;
  panelMetaEl.textContent = JSON.stringify(meta);
  detailPanel.dataset.detailTaskId = String(meta.task_id);
  detailPanel.dataset.deletionState = meta.retention_state || "";
  detailPanel.dataset.liveEligible = "1";
  openDeleteBtn.disabled = false;
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

let fetchImpl = async () => ({ status: 200, ok: true, redirected: false, headers: { get: () => "application/json" }, json: async () => ({ statuses: {}, total_clusters: 0, responded_clusters: 0, cluster_errors: [] }) });
const fetchCalls = [];

const ctx = {
  document: doc,
  window: { setTimeout: () => 1, clearTimeout() {}, history: { replaceState() {} }, innerWidth: 1440 },
  CSS: { escape: (s) => String(s) },
  URLSearchParams, URL, AbortController,
  DOMParser: class {
    parseFromString() {
      return { getElementById: () => ({ childNodes: [] }) };
    }
  },
  fetch: (url, opts) => { fetchCalls.push({ url, opts }); return fetchImpl(url, opts); },
  setTimeout: () => 1, clearTimeout() {},
  console,
};
ctx.window.document = doc;
vm.runInNewContext(code, ctx);

const flush = () => new Promise((r) => setImmediate(r));
const mkResp = (status, body, contentType = "application/json", redirected = false) => ({
  status, ok: status >= 200 && status < 300, redirected,
  headers: { get: (k) => (k.toLowerCase() === "content-type" ? contentType : "") },
  json: async () => (typeof body === "string" ? JSON.parse(body) : body),
});

async function clickOpenDelete() {
  doc.dispatch("click", { target: { closest: (s) => (s === "[data-delete-open]" ? openDeleteBtn : null) }, preventDefault() {} });
}
async function pressEscape() {
  doc.dispatch("keydown", { key: "Escape", defaultPrevented: false, preventDefault() {} });
}

(async () => {
  await flush();

  // Test 6: Exact UUID gating (case-sensitive)
  switchDetail(metaA);
  await clickOpenDelete();
  deleteConfirmInput.value = UUID_A.toUpperCase();
  deleteConfirmInput.dispatch("input");
  assert.strictEqual(deleteConfirmSubmit.disabled, true, "uppercase UUID must keep submit disabled");
  deleteConfirmInput.value = UUID_A;
  deleteConfirmInput.dispatch("input");
  assert.strictEqual(deleteConfirmSubmit.disabled, false, "exact UUID must enable submit");

  // Test 1: Blocker #1 — Submit A, Escape, open B, submit B, then A's 200 arrives
  const dA = deferred();
  const dB = deferred();
  fetchImpl = (url) => {
    if (url.includes(UUID_A)) return dA.promise;
    if (url.includes(UUID_B)) return dB.promise;
    return Promise.resolve(mkResp(200, { statuses: {}, total_clusters: 0, responded_clusters: 0, cluster_errors: [] }));
  };
  deleteForm.dispatch("submit"); // submit A
  await flush();
  await pressEscape();
  switchDetail(metaB);
  await clickOpenDelete();
  deleteConfirmInput.value = UUID_B;
  deleteConfirmInput.dispatch("input");
  deleteForm.dispatch("submit"); // submit B
  await flush();
  assert.strictEqual(deleteConfirmSubmit.textContent, "Deleting…");

  // A resolves 200 while B is open and in flight
  dA.resolve(mkResp(200, { status: "deleted", reason: "verified_absent" }));
  await flush(); await flush();
  assert.ok(actionBanner.textContent.includes("vol-alpha") && actionBanner.textContent.includes(UUID_A), "banner must name A");
  assert.ok(!actionBanner.textContent.includes("vol-beta"), "banner must NOT name B");
  assert.strictEqual(deleteTitle.textContent, "Delete Backup in OpenStack Cinder", "B dialog title untouched");
  assert.strictEqual(deleteConfirmSubmit.textContent, "Deleting…", "B button stays Deleting...");
  assert.strictEqual(deleteConfirmSubmit.disabled, true, "B submit stays disabled while in flight");
  assert.ok(statusSlotA.textContent.includes("Deleted manually"), "row A marked Deleted manually");
  assert.ok(!statusSlotB.textContent.includes("Deleted"), "row B untouched");

  // Reopening B while in flight shows Already in Progress
  await pressEscape();
  await clickOpenDelete();
  assert.strictEqual(deleteTitle.textContent, "Deletion Already in Progress");
  assert.strictEqual(deleteConfirmSubmit.disabled, true);

  // Resolve B with 401 session expired -> hides Deleting... button!
  dB.resolve(mkResp(401, { error: "session_expired" }));
  await flush(); await flush();
  assert.strictEqual(deleteConfirmSubmit.hidden, true, "401 must hide Deleting... button");
  assert.strictEqual(deleteTitle.textContent, "Session Expired");
  await pressEscape();

  // Helper to isolate document & element listeners cleanly per scenario
  function runIsolated(fn, opts = {}) {
    const localListeners = {};
    const localForm = makeEl("form", "delete-backup-form");
    const localInput = makeEl("input", "delete-confirm-input");
    const localSubmit = makeEl("button", "delete-confirm-submit");
    const localDialog = makeEl("dialog", "catalog-delete-dialog");
    const localLiveBar = makeEl("div", "catalog-live-bar", { dataset: { pageIds: opts.pageIds !== undefined ? opts.pageIds : "1,2", panelId: opts.panelId !== undefined ? opts.panelId : "1" } });
    const localRefresh = makeEl("button", "catalog-refresh-btn");
    const localById = {
      ...byId,
      "delete-backup-form": localForm,
      "delete-confirm-input": localInput,
      "delete-confirm-submit": localSubmit,
      "catalog-delete-dialog": localDialog,
      "catalog-live-bar": localLiveBar,
      "catalog-refresh-btn": localRefresh,
    };
    const localDoc = {
      ...doc,
      addEventListener(type, fn) { (localListeners[type] = localListeners[type] || []).push(fn); },
      dispatch(type, ev) { for (const f of localListeners[type] || []) f(ev); },
      getElementById(id) { return localById[id] || null; },
      importNode(n) { return n; },
    };
    const localDateNow = opts.nowFn || Date.now;
    const localWin = {
      setTimeout: opts.setTimeoutFn || (() => 1), clearTimeout() {},
      history: { replaceState() {} },
      location: { href: "http://127.0.0.1/backups?detail=1" },
      innerWidth: 1440,
      document: localDoc,
    };
    const localCtx = {
      ...ctx,
      document: localDoc,
      window: localWin,
      Date: class FakeDate extends Date { static now() { return localDateNow(); } },
    };
    // Reset visual fixtures
    actionBanner.textContent = ""; actionBanner.hidden = true;
    deleteBanner.textContent = ""; deleteBanner.className = "";
    deleteTitle.textContent = "";
    deleteGuardSection.hidden = false;
    rowA.dataset.deletionState = ""; statusSlotA.textContent = "";
    rowB.dataset.deletionState = ""; statusSlotB.textContent = "";
    detailPanel.dataset.deletionState = "";
    detailPanel.dataset.liveEligible = "1";
    restoreLink = makeEl("a");
    restoreLink.textContent = "Restore backup";
    restoreLink.remove = function() { restoreLink = null; this.removed = true; };
    switchDetail(metaA);
    vm.runInNewContext(code, localCtx);
    return fn({
      doc: localDoc, form: localForm, input: localInput, submit: localSubmit,
      dialog: localDialog, liveBar: localLiveBar, refreshBtn: localRefresh,
      open: () => localDoc.dispatch("click", { target: { closest: (s) => (s === "[data-delete-open]" ? openDeleteBtn : null) }, preventDefault() {} }),
      esc: () => localDoc.dispatch("keydown", { key: "Escape", defaultPrevented: false, preventDefault() {} }),
      refresh: () => localRefresh.dispatch("click"),
    });
  }

  // Test 2: Blocker #2 — 200 text/html, 200 redirected, and 200 {status:"unverified"} -> Result unknown
  for (const bad200 of [
    mkResp(200, "<html>login</html>", "text/html", false),
    mkResp(200, { status: "deleted" }, "application/json", true),
    mkResp(200, { status: "unverified" }, "application/json", false),
  ]) {
    await runIsolated(async (h) => {
      await flush();
      let polledAfter = 0;
      fetchImpl = (url) => {
        if (url.includes("/delete")) return Promise.resolve(bad200);
        polledAfter++;
        return Promise.resolve(mkResp(200, { statuses: {}, total_clusters: 0, responded_clusters: 0, cluster_errors: [] }));
      };
      h.open();
      h.input.value = UUID_A; h.input.dispatch("input");
      h.form.dispatch("submit");
      await flush(); await flush();
      assert.strictEqual(deleteBanner.className, "delete-dialog-banner is-warn", "non-verified 200 must be amber warn");
      assert.ok(deleteBanner.textContent.includes("Result unknown"), "must say Result unknown");
      assert.strictEqual(h.input.value, "", "must clear UUID input");
      assert.ok(deleteGuardSection.hidden, "must hide stale guard list");
      assert.ok(polledAfter >= 1, "must trigger live status re-check");
      h.esc();
    });
  }

  // Test 3: Blocker #3 — 500/502/504 HTML -> Result unknown (NOT rejected), clears UUID, re-checks
  for (const st of [500, 502, 504]) {
    await runIsolated(async (h) => {
      await flush();
      let polledAfter = 0;
      fetchImpl = (url) => {
        if (url.includes("/delete")) return Promise.resolve(mkResp(st, "<h1>Bad Gateway</h1>", "text/html", false));
        polledAfter++;
        return Promise.resolve(mkResp(200, { statuses: {}, total_clusters: 0, responded_clusters: 0, cluster_errors: [] }));
      };
      h.open();
      h.input.value = UUID_A; h.input.dispatch("input");
      h.form.dispatch("submit");
      await flush(); await flush();
      assert.strictEqual(deleteBanner.className, "delete-dialog-banner is-warn", `HTTP ${st} must be amber warn`);
      assert.ok(!deleteBanner.textContent.toLowerCase().includes("rejected"), `HTTP ${st} must NOT say rejected`);
      assert.strictEqual(h.input.value, "", `HTTP ${st} must clear UUID input`);
      assert.ok(polledAfter >= 1, `HTTP ${st} must trigger live status re-check`);
      h.esc();
    });
  }

  // Test 4: Blocker #4 — Closed dialog + network failure surfaces actionBanner naming A & reopening A keeps Result unknown
  await runIsolated(async (h) => {
    await flush();
    const netFail = deferred();
    fetchImpl = (url) => {
      if (url.includes("/delete")) return netFail.promise;
      return Promise.resolve(mkResp(200, { statuses: { "1": { task_id: 1, live_status: "not_checked", live_label: "Not checked", deletion_status: null, deletion_origin: null } }, total_clusters: 1, responded_clusters: 0, cluster_errors: [] }));
    };
    h.open();
    h.input.value = UUID_A; h.input.dispatch("input");
    h.form.dispatch("submit");
    await flush();
    h.esc();
    netFail.reject(new Error("ECONNRESET"));
    await flush(); await flush();
    assert.strictEqual(actionBanner.hidden, false, "closed dialog network failure must show banner");
    assert.ok(actionBanner.textContent.includes("vol-alpha") && actionBanner.textContent.includes(UUID_A), "banner must name A");
    h.open();
    assert.strictEqual(deleteTitle.textContent, "Deletion Result Unknown", "reopening A must NOT show All safety checks passed");
    h.esc();
  });

  // Test 5: Blocker #5 + Finding #1 — Genuine stale in-flight poll race, post-200 polling resume,
  //         and fresh detail reopen keeping Deleted manually (never reverting to stale lastPayload)
  {
    const stalePoll = deferred();
    let pollIdx = 0;
    const pollUrls = [];
    fetchImpl = (url) => {
      if (url.includes("/delete")) return Promise.resolve(mkResp(200, { status: "deleted", reason: "verified_absent" }));
      if (url.includes("/api/backups/live-status")) {
        pollIdx++;
        pollUrls.push(url);
        if (pollIdx === 1) return stalePoll.promise;
        return Promise.resolve(mkResp(200, {
          statuses: {
            "1": { task_id: 1, live_status: "deleted", live_label: "Deleted manually", deletion_status: "deleted", deletion_origin: "manual" },
            "2": { task_id: 2, live_status: "available", live_label: "Available", deletion_status: null, deletion_origin: null, size_gib: 32 },
          },
          total_clusters: 1, responded_clusters: 1, cluster_errors: [],
        }));
      }
      // Detail HTML reload returns fresh server HTML stub
      return Promise.resolve({
        status: 200, ok: true, redirected: false,
        headers: { get: () => "text/html" },
        text: async () => "<div>detail</div>",
      });
    };
    await runIsolated(async (h) => {
      // Initial poll MUST already be in flight before delete submits
      assert.strictEqual(pollIdx, 1, "initial poll must be started before delete");
      assert.strictEqual(h.refreshBtn.textContent, "Checking…", "initial poll sets Checking...");
      h.open();
      h.input.value = UUID_A; h.input.dispatch("input");
      h.form.dispatch("submit");
      await flush(); await flush();
      assert.ok(statusSlotA.textContent.includes("Deleted manually"));
      // Post-200 delete MUST trigger follow-up live poll for remaining ID 2 and reset Checking...
      assert.ok(pollIdx >= 2, "200 delete must resume polling for remaining backups");
      assert.ok(pollUrls[pollUrls.length - 1].includes("ids=2"), "follow-up poll must include remaining backup 2");
      assert.strictEqual(h.refreshBtn.textContent, "Refresh status", "refresh button must reset from Checking...");
      // Resolve stale poll started BEFORE delete with Available -> must NOT revert A
      stalePoll.resolve(mkResp(200, {
        statuses: { "1": { task_id: 1, live_status: "available", live_label: "Available", deletion_status: null, deletion_origin: null, size_gib: 64 } },
        total_clusters: 1, responded_clusters: 1, cluster_errors: [],
      }));
      await flush(); await flush();
      assert.ok(statusSlotA.textContent.includes("Deleted manually"), "stale poll must NOT revert A to Available");
      assert.strictEqual(restoreLink, null, "deleted backup must not regain Restore link");
      // Reopen detail via AJAX loadDetail with stale HTML stub (Recorded (DB), liveEligible="1")
      // -> must issue a fresh live status check (not stamp stale Available) and keep Deleted manually
      const pollsBeforeReopen = pollIdx;
      detailLiveSlot.textContent = "Recorded (DB)";
      detailPanel.dataset.liveEligible = "1";
      const linkA = makeEl("a", "", { dataset: { detailLink: "1" }, href: "/backups?detail=1" });
      h.doc.dispatch("click", { target: { closest: (s) => (s === "a[data-detail-link]" ? linkA : null) }, preventDefault() {} });
      await flush(); await flush(); await flush(); await flush(); await flush();
      assert.ok(pollIdx > pollsBeforeReopen, "reopening detail must trigger a fresh live status check");
      assert.ok(detailLiveSlot.textContent.includes("Deleted manually"), "reopened detail must keep Deleted manually");
      assert.strictEqual(restoreLink, null, "reopened detail must not show Restore link");
      h.esc();
    });
  }

  // Test 5b: Single-row 200 delete resets Checking... cleanly when zero live IDs remain
  {
    const singlePoll = deferred();
    fetchImpl = (url) => {
      if (url.includes("/delete")) return Promise.resolve(mkResp(200, { status: "deleted", reason: "verified_absent" }));
      return singlePoll.promise;
    };
    await runIsolated(async (h) => {
      assert.strictEqual(h.refreshBtn.textContent, "Checking…");
      h.open();
      h.input.value = UUID_A; h.input.dispatch("input");
      h.form.dispatch("submit");
      await flush(); await flush();
      assert.strictEqual(h.refreshBtn.textContent, "Refresh status", "single-row 200 delete must clear Checking...");
      assert.strictEqual(h.refreshBtn.disabled, true, "refresh button disabled when zero live IDs remain");
      h.esc();
    }, { pageIds: "1", panelId: "1" });
  }

  // Test 8: Findings #3, #4, #5, #6 —
  //  - #3: B's 200 banner does NOT overwrite A's active Result unknown warning
  //  - #4: reopening in-flight A then receiving 409 resets activeDeleteHardBlocked = false
  //  - #5: blocking_child_tasks blocks modal guard checklist
  //  - #6: network Result unknown held for 30s despite immediate available poll, clears after 30s
  {
    let fakeNow = 1000000;
    const d409 = deferred();
    const dB200 = deferred();
    let pollResp = { statuses: { "1": { task_id: 1, live_status: "available", live_label: "Available", deletion_status: null, deletion_origin: null, size_gib: 64 } }, total_clusters: 1, responded_clusters: 1, cluster_errors: [] };
    fetchImpl = (url) => {
      if (url.includes(UUID_A)) return d409.promise;
      if (url.includes(UUID_B)) return dB200.promise;
      return Promise.resolve(mkResp(200, pollResp));
    };
    await runIsolated(async (h) => {
      await flush();
      // #4: Submit A, Escape, reopen A while in flight, resolve A with 409 -> retyping UUID enables submit
      h.open();
      h.input.value = UUID_A; h.input.dispatch("input");
      h.form.dispatch("submit");
      await flush();
      h.esc();
      h.open();
      assert.strictEqual(deleteTitle.textContent, "Deletion Already in Progress");
      d409.resolve(mkResp(409, { status: "blocked", reason: "cluster_busy" }));
      await flush(); await flush();
      assert.strictEqual(deleteTitle.textContent, "Delete Backup Blocked");
      h.input.value = UUID_A; h.input.dispatch("input");
      assert.strictEqual(h.submit.disabled, false, "409 after reopening in-flight A must reset hard-block flag");
      h.esc();

      // #3 & #6: Trigger network error for A (uncertain warning), confirm immediate available poll holds it for 30s,
      //          then B resolves 200 -> A's uncertain warning MUST remain visible in actionBanner!
      fetchImpl = (url) => {
        if (url.includes(UUID_A)) return Promise.reject(new Error("ECONNRESET"));
        if (url.includes(UUID_B)) return dB200.promise;
        return Promise.resolve(mkResp(200, pollResp));
      };
      h.open();
      h.input.value = UUID_A; h.input.dispatch("input");
      h.form.dispatch("submit");
      await flush(); await flush();
      h.esc();
      assert.ok(actionBanner.textContent.includes(UUID_A) && actionBanner.textContent.includes("Result unknown"));

      // Immediate available poll at t+1s MUST keep Result unknown warning in clientOutcomeMap
      fakeNow += 1000;
      h.refresh();
      await flush(); await flush();
      h.open();
      assert.strictEqual(deleteTitle.textContent, "Deletion Result Unknown", "must hold Result unknown for 30s on available poll");
      h.esc();

      // B resolves 200 -> A's uncertain warning banner stays visible alongside B
      switchDetail(metaB);
      h.open();
      h.input.value = UUID_B; h.input.dispatch("input");
      h.form.dispatch("submit");
      dB200.resolve(mkResp(200, { status: "deleted", reason: "verified_absent" }));
      await flush(); await flush();
      assert.ok(actionBanner.textContent.includes(UUID_A) && actionBanner.textContent.includes("Result unknown"), "B banner must NOT overwrite A uncertain warning");
      assert.ok(actionBanner.textContent.includes(UUID_B) && actionBanner.textContent.includes("Deleted manually"), "B result must also appear in banner");
      assert.ok(actionBanner.className.includes("is-warn"), "banner stays amber while an uncertain warning is active");
      h.esc();

      // After 30s hold elapses, available poll clears Result unknown outcome
      switchDetail(metaA);
      fakeNow += 31000;
      h.refresh();
      await flush(); await flush();
      h.open();
      assert.strictEqual(deleteTitle.textContent, "Delete Backup in OpenStack Cinder", "after 30s hold, available poll clears Result unknown");
      h.esc();

      // #5: blocking_child_tasks blocks the modal checklist
      switchDetail({
        ...metaA,
        task_id: 99,
        blocking_child_tasks: [{ id: 77, backup_id: "33333333-3333-4333-8333-333333333333", status: "failed", stage: "failed" }],
      });
      h.open();
      assert.strictEqual(deleteTitle.textContent, "Delete Backup Blocked", "non-deleted failed child with backup_id must block parent");
      assert.ok(deleteGuardList.textContent.includes("33333333-3333-4333-8333-333333333333"));
      h.esc();
    }, { nowFn: () => fakeNow });
  }

  // Test 6b: 202 never treated as success & withdrawal restores Restore link
  await runIsolated(async (h) => {
    let pollMode = "pending";
    fetchImpl = (url) => {
      if (url.includes("/delete")) return Promise.resolve(mkResp(202, { status: "unverified", reason: "result_unknown" }));
      if (pollMode === "withdrawn") {
        return Promise.resolve(mkResp(200, { statuses: { "1": { task_id: 1, live_status: "available", live_label: "Available", deletion_status: null, deletion_origin: null, size_gib: 64 } }, total_clusters: 1, responded_clusters: 1, cluster_errors: [] }));
      }
      return Promise.resolve(mkResp(200, { statuses: { "1": { task_id: 1, live_status: "deleting", live_label: "Pending manual deletion", deletion_status: "deleting", deletion_origin: "manual" } }, total_clusters: 1, responded_clusters: 1, cluster_errors: [] }));
    };
    await flush();
    h.open();
    h.input.value = UUID_A; h.input.dispatch("input");
    h.form.dispatch("submit");
    await flush(); await flush();
    assert.strictEqual(deleteBanner.className, "delete-dialog-banner is-warn", "202 must be amber warn");
    assert.strictEqual(restoreLink, null, "202 must remove Restore link");
    assert.ok(deleteGuardSection.hidden, "202 must hide stale guard list");
    // Now simulate server withdrawing the marker and refreshing live status
    pollMode = "withdrawn";
    h.refresh();
    await flush(); await flush();
    assert.ok(restoreLink && restoreLink.textContent === "Restore backup", "withdrawal must restore Restore backup link");
    h.esc();
  });

  // Test 7: 100-row cap + off-page panel_id keeps panel_id and reports deferral note
  await runIsolated(async (h) => {
    const ids100 = Array.from({ length: 100 }, (_, i) => String(i + 1)).join(",");
    h.liveBar.dataset.pageIds = ids100;
    h.liveBar.dataset.panelId = "999";
    detailPanel.dataset.detailTaskId = "999";
    detailPanel.dataset.liveEligible = "1";
    let lastPolledUrl = "";
    fetchImpl = (url) => {
      lastPolledUrl = url;
      return Promise.resolve(mkResp(200, { statuses: {}, total_clusters: 1, responded_clusters: 1, cluster_errors: [] }));
    };
    const cCap = {
      ...ctx,
      document: h.doc,
      window: { setTimeout: () => 1, clearTimeout() {}, history: { replaceState() {} }, location: { href: "http://127.0.0.1/backups?detail=999" }, innerWidth: 1440, document: h.doc },
    };
    vm.runInNewContext(code, cCap);
    await flush(); await flush();
    assert.ok(lastPolledUrl.includes("999"), "off-page panel_id 999 must be included at 100-row cap");
    assert.ok(liveText.textContent.includes("1 row deferred"), "must display explicit deferral note");
  });

  console.log("JS_BEHAVIOR_OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
    result = subprocess.run([node_bin, "-e", harness, str(js_path)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"JS behavior test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert "JS_BEHAVIOR_OK" in result.stdout
