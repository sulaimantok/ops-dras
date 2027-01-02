"""Phase 5A tests: Option A /backups catalog, /tasks split, async live status, and PR #34 follow-ups."""
from datetime import datetime
import io
from unittest.mock import patch

import pytest

from app import db
from app.db.schema import backup_schedules, clusters as clusters_table, retention_deletions, retention_policies
from app.routes.backup_catalog import clear_live_status_cache
from app.services.openstack import OpenStackError
from tests.conftest import csrf_token, set_task_fields


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client, "/login")
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def _create_cluster(name, auth_url=None):
    return db.create_cluster(
        name=name,
        auth_url=auth_url or f"https://{name}.example.com:5000/v3",
        auth_method="password",
        username="u",
        password="secret-password",
        project_name="proj",
        project_id="",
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
    finished_at=None,
    created_at=None,
    message=None,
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
        "message": message,
    }
    if finished_at is not None:
        fields["finished_at"] = finished_at
        fields["updated_at"] = finished_at
    if created_at is not None:
        fields["created_at"] = created_at
    set_task_fields(tid, **fields)
    return tid


@pytest.fixture(autouse=True)
def _reset_live_cache():
    clear_live_status_cache()
    yield
    clear_live_status_cache()


def test_cross_cluster_catalog_filters_dates_and_pagination(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        west = _create_cluster("west-dr")

        with db.db_cursor() as conn:
            pol_id = conn.execute(
                retention_policies.insert().values(name="Daily 7d", max_age_days=7, max_copies=None)
            ).inserted_primary_key[0]
            sched_id = conn.execute(
                backup_schedules.insert().values(
                    name="Daily DB",
                    cluster_id=east,
                    volume_id="vol-inv",
                    volume_name="inventory-db-01",
                    cron_utc="0 2 * * *",
                    backup_mode="incremental",
                    enabled=True,
                    next_run_at=datetime(2027, 1, 3, 2, 0),
                    retention_policy_id=pol_id,
                )
            ).inserted_primary_key[0]

        full_id = _create_backup(
            east,
            "inventory-db-01",
            vol_id="vol-inv",
            backup_id="bkp-1001",
            backup_mode="full",
            is_incremental=False,
            schedule_id=sched_id,
            created_at=datetime(2026, 12, 30, 1, 50),
            finished_at=datetime(2026, 12, 30, 2, 0),
        )
        inc_id = _create_backup(
            east,
            "inventory-db-01",
            vol_id="vol-inv",
            backup_id="bkp-1002",
            backup_mode="incremental",
            is_incremental=True,
            parent_backup_id="bkp-1001",
            schedule_id=sched_id,
            created_at=datetime(2026, 12, 31, 1, 50),
            finished_at=datetime(2026, 12, 31, 2, 0),
        )
        _create_backup(
            west,
            "billing_worker%02",
            vol_id="vol-bill",
            backup_id="bkp-2001",
            backup_mode="full",
            is_incremental=False,
            created_at=datetime(2026, 12, 20, 3, 50),
            finished_at=datetime(2026, 12, 20, 4, 0),
        )
        _create_backup(
            west,
            "pending-vol",
            vol_id="vol-pend",
            backup_id=None,
            status="running",
            stage="creating_backup",
            finished_at=None,
            created_at=datetime(2027, 1, 1, 1, 0),
        )
        fail_id = _create_backup(
            east,
            "broken-db",
            vol_id="vol-brk",
            backup_id=None,
            status="failed",
            stage="failed",
            created_at=datetime(2026, 12, 28, 2, 50),
            finished_at=datetime(2026, 12, 28, 3, 0),
            message="quota exceeded",
        )
        _create_backup(
            west,
            "unknown-db",
            vol_id="vol-unk",
            backup_id=None,
            status="failed",
            stage="unverified",
            created_at=datetime(2026, 12, 29, 2, 50),
            finished_at=datetime(2026, 12, 29, 3, 0),
            message="timeout",
        )

    # Lands directly on ALL clusters with zero initial selection required
    html = client.get("/backups").data.decode()
    assert "inventory-db-01" in html
    assert "billing_worker%02" in html
    assert "pending-vol" in html
    assert "broken-db" in html
    assert "unknown-db" in html
    assert "Policy: Daily DB" in html
    assert "1 dependent" in html
    assert 'href="/backups" aria-current="page"' in html
    assert 'href="/protection?tab=backup"' in html

    # Combinable JSON filters
    r_cluster = client.get(f"/api/backups?cluster_id={east}&type=incremental")
    assert r_cluster.status_code == 200
    payload = r_cluster.get_json()
    assert payload["total"] == 1
    assert payload["items"][0]["id"] == inc_id
    assert payload["items"][0]["parent_backup_id"] == "bkp-1001"
    assert payload["items"][0]["parent_task_id"] == full_id

    # LIKE wildcard escaping (%02 must be URL-encoded as %2502)
    r_like = client.get("/api/backups?q=billing_worker%2502")
    assert r_like.get_json()["total"] == 1
    assert r_like.get_json()["items"][0]["backup_id"] == "bkp-2001"
    r_like_miss = client.get("/api/backups?q=billingXworker%2502")
    assert r_like_miss.get_json()["total"] == 0

    # Status filter
    assert client.get("/api/backups?status=creating").get_json()["total"] == 1
    assert client.get("/api/backups?status=failed").get_json()["total"] == 1
    assert client.get("/api/backups?status=failed").get_json()["items"][0]["id"] == fail_id
    assert client.get("/api/backups?status=unverified").get_json()["total"] == 1
    assert client.get("/api/backups?status=available").get_json()["total"] == 3

    # UTC date bounds including boundary 9999-12-31 & invalid dates (never 500)
    r_dates = client.get("/api/backups?from=2026-12-30&to=2026-12-31")
    assert r_dates.status_code == 200
    assert {i["id"] for i in r_dates.get_json()["items"]} == {full_id, inc_id}

    r_max = client.get("/backups?from=0001-01-01&to=9999-12-31")
    assert r_max.status_code == 200
    assert "6 matching backups" in r_max.data.decode()

    r_bad = client.get("/backups?from=not-a-date&to=2026-99-99")
    assert r_bad.status_code == 200
    assert "Ignored invalid UTC date" in r_bad.data.decode()

    r_inv = client.get("/api/backups?from=2027-01-01&to=2026-01-01")
    assert r_inv.status_code == 200
    assert r_inv.get_json()["total"] == 0
    assert any("on or before" in w for w in r_inv.get_json()["warnings"])

    # Pagination
    r_p1 = client.get("/backups?per_page=2&page=1")
    assert r_p1.status_code == 200
    assert "Page 1 of 3" in r_p1.data.decode()
    assert client.get("/api/backups?per_page=999").get_json()["per_page"] == 100


def test_option_a_legacy_redirects_and_compat_endpoints(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        fail_id = _create_backup(
            east,
            "legacy-fail",
            backup_id=None,
            status="failed",
            stage="failed",
        )

    # Legacy query params redirect 302 to /tasks preserving all params
    for qs in (
        "tab=attention&q=abc&page=2",
        "tab=in_progress",
        "tab=finished&result=succeeded",
        "tab=overview",
        f"task={fail_id}",
        "status=queued&q=volume",
    ):
        resp = client.get(f"/backups?{qs}", follow_redirects=False)
        assert resp.status_code == 302, qs
        assert resp.headers["Location"].startswith("/tasks?"), resp.headers["Location"]
        assert qs.split("&")[0] in resp.headers["Location"]

    # Compat fragment endpoint still serves HTML + 401 JSON when unauthenticated
    frag = client.get("/backups/fragment?tab=attention")
    assert frag.status_code == 200
    assert b"tasks-fragment-data" in frag.data
    assert b"legacy-fail" in frag.data

    # Legacy POST /backups/<id>/delete still works identically
    token = csrf_token(client, "/tasks")
    del_resp = client.post(
        f"/backups/{fail_id}/delete",
        data={"csrf_token": token, "tab": "attention"},
        follow_redirects=False,
    )
    assert del_resp.status_code == 302
    assert del_resp.headers["Location"].endswith("/tasks?tab=attention")
    with app.app_context():
        assert db.get_task(fail_id) is None

    # Unauthenticated fragment returns 401 JSON on both /tasks/fragment and /backups/fragment
    client.get("/logout")
    for path in ("/tasks/fragment", "/backups/fragment", "/api/backups/live-status?ids=1"):
        unauth = client.get(path)
        assert unauth.status_code == 401, path
        assert unauth.get_json() == {"error": "session_expired"}


@patch("app.routes.backup_catalog.OpenStackClient")
def test_live_status_parallel_partial_failure_cache_and_fresh(mock_os, app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        branch = _create_cluster("branch-01")
        t_east = _create_backup(east, "east-vol", backup_id="bkp-east-1", status="succeeded")
        t_branch_1 = _create_backup(branch, "br-vol-1", backup_id="bkp-br-1", status="succeeded")
        t_branch_2 = _create_backup(branch, "br-vol-2", backup_id="bkp-br-2", status="succeeded")

    call_counts = {"east-prod": 0, "branch-01": 0}

    class FakeClient:
        def __init__(self, cluster, **_kwargs):
            self.cluster = cluster

        def get_backup(self, backup_id):
            name = self.cluster["name"]
            call_counts[name] += 1
            if name == "branch-01":
                raise OpenStackError("secret-token-leak timeout", code="timeout")
            return {
                "id": backup_id,
                "status": "available",
                "size": 80,
                "has_dependent_backups": False,
            }

    mock_os.side_effect = FakeClient
    ids = f"{t_east},{t_branch_1},{t_branch_2}"

    resp = client.get(f"/api/backups/live-status?ids={ids}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["total_clusters"] == 2
    assert data["responded_clusters"] == 1
    assert data["statuses"][str(t_east)]["live_status"] == "available"
    assert data["statuses"][str(t_east)]["size_gib"] == 80
    assert data["statuses"][str(t_east)]["cached"] is False
    # Branch-01 short-circuits after first failure and returns honest not_checked
    assert call_counts["branch-01"] == 1
    assert data["statuses"][str(t_branch_1)]["live_status"] == "not_checked"
    assert data["statuses"][str(t_branch_2)]["live_status"] == "not_checked"
    assert len(data["cluster_errors"]) == 1
    assert data["cluster_errors"][0]["cluster_name"] == "branch-01"
    assert data["cluster_errors"][0]["count"] == 2
    assert "secret-token-leak" not in data["cluster_errors"][0]["error"]

    # Second call hits 15s TTL cache for healthy cluster east-prod
    resp2 = client.get(f"/api/backups/live-status?ids={t_east}")
    assert resp2.status_code == 200
    d2 = resp2.get_json()
    assert d2["statuses"][str(t_east)]["cached"] is True
    assert call_counts["east-prod"] == 1

    # ?fresh=1 bypasses cache once, then 3s cooldown prevents Keystone/Cinder hammering
    resp3 = client.get(f"/api/backups/live-status?ids={t_east}&fresh=1")
    assert resp3.status_code == 200
    d3 = resp3.get_json()
    assert d3["statuses"][str(t_east)]["cached"] is False
    assert call_counts["east-prod"] == 2

    resp4 = client.get(f"/api/backups/live-status?ids={t_east}&fresh=1")
    assert resp4.status_code == 200
    d4 = resp4.get_json()
    assert d4["statuses"][str(t_east)]["cached"] is True
    assert call_counts["east-prod"] == 2


def test_backup_detail_nojs_chain_links_copy_id_and_remove_history(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        full_id = _create_backup(
            east,
            "db-chain",
            vol_id="00000000-0000-4000-8000-000000009999",
            backup_id="bkp-parent-001",
            is_incremental=False,
        )
        inc_id = _create_backup(
            east,
            "db-chain",
            vol_id="00000000-0000-4000-8000-000000009999",
            backup_id="bkp-child-002",
            backup_mode="incremental",
            is_incremental=True,
            parent_backup_id="bkp-parent-001",
        )
        fail_id = _create_backup(
            east,
            "db-failed",
            vol_id="vol-failed",
            backup_id=None,
            status="failed",
            stage="failed",
            message="disk error",
        )

    # Full backup detail shows dependent incremental, Copy ID, Restore link, NO Remove from history action
    full_html = client.get(f"/backups?detail={full_id}").data.decode()
    full_panel = full_html.split('id="catalog-detail-panel"', 1)[1].split("</aside>", 1)[0]
    assert "bkp-parent-001" in full_panel
    assert "bkp-child-002" in full_panel
    assert f"detail={inc_id}" in full_panel
    assert "Copy ID" in full_panel
    assert "Restore backup" in full_panel
    assert "Remove from history" not in full_panel
    assert "planned for Phase 5B" not in full_html
    assert "OpenStack Cinder deletion" in full_panel
    assert "Delete Backup" in full_panel

    # Incremental backup detail links back to parent full backup
    inc_html = client.get(f"/backups?detail={inc_id}").data.decode()
    assert f"detail={full_id}" in inc_html
    assert "Parent backup" in inc_html

    # Failed backup detail shows explicit Remove from history separation copy
    fail_html = client.get(f"/backups?detail={fail_id}").data.decode()
    assert "Remove from history" in fail_html
    assert "does NOT delete the backup in OpenStack Cinder" in fail_html
    assert f'action="/tasks/{fail_id}/delete"' in fail_html


def test_pr34_followup_stripped_password_validator(app, client):
    weak = "a" + " " * 15  # 16 chars raw, 1 non-whitespace char

    with app.app_context():
        with pytest.raises(ValueError, match="non-whitespace"):
            db.create_user("spaces_user", weak, "viewer")
        user_id = db.get_user_by_username("admin")["id"]
        with pytest.raises(ValueError, match="non-whitespace"):
            db.update_user_password(user_id, new_password=weak)
        with pytest.raises(ValueError, match="placeholder"):
            db.create_user("bad_placeholder", "admin       ", "viewer")

    _login(client)
    token = csrf_token(client, "/account?tab=password")
    resp = client.post(
        "/account/password",
        data={
            "csrf_token": token,
            "current_password": "test-password",
            "new_password": weak,
            "confirm_password": weak,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert b"12 non-whitespace characters" in resp.data


def test_pr34_followup_409_conflict_and_scoped_413(app, client):
    _login(client)
    client_b = app.test_client()
    _login(client_b)

    tok_a = csrf_token(client, "/account?tab=password")
    tok_b = csrf_token(client_b, "/account?tab=password")

    # Request 1 succeeds and bumps session_version from 1 -> 2
    first = client.post(
        "/account/password",
        data={
            "csrf_token": tok_a,
            "current_password": "test-password",
            "new_password": "new-strong-password-1",
            "confirm_password": "new-strong-password-1",
        },
        follow_redirects=False,
    )
    assert first.status_code == 302

    # Concurrent stale session gets 409 conflict with reload/sign-in guidance
    with patch("app.routes.account.db.update_user_password", return_value=None):
        conflict = client.post(
            "/account/password",
            data={
                "csrf_token": tok_a,
                "current_password": "new-strong-password-1",
                "new_password": "new-strong-password-2",
                "confirm_password": "new-strong-password-2",
            },
            follow_redirects=False,
        )
    assert conflict.status_code == 409
    assert b"Reload this page or sign in again" in conflict.data
    assert b"Please try again" not in conflict.data

    # Stale client_b is redirected to login on session_version mismatch
    stale = client_b.post(
        "/account/password",
        data={
            "csrf_token": tok_b,
            "current_password": "test-password",
            "new_password": "new-strong-password-3",
            "confirm_password": "new-strong-password-3",
        },
        follow_redirects=False,
    )
    assert stale.status_code == 302
    assert "/login" in stale.headers["Location"]

    # Non-avatar HTML 413 message must NOT claim photo limit
    big = b"x" * (3 * 1024 * 1024 + 512)
    resp_non_avatar = client.post(
        "/account/profile",
        data={"csrf_token": tok_a, "display_name": (io.BytesIO(big), "big.txt")},
        content_type="multipart/form-data",
    )
    assert resp_non_avatar.status_code == 413
    assert b"photo" not in resp_non_avatar.data.lower()
    assert b"Request body is too large" in resp_non_avatar.data


def test_cancelled_status_filter_stays_on_catalog_and_preserves_filters(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        west = _create_cluster("west-dr")
        _create_backup(east, "cancelled-full", backup_id=None, status="cancelled", stage="cancelled", is_incremental=False)
        _create_backup(west, "cancelled-other", backup_id=None, status="cancelled", stage="cancelled", is_incremental=False)
        _create_backup(east, "cancelled-inc", backup_id=None, status="cancelled", stage="cancelled", backup_mode="incremental", is_incremental=True)

    resp = client.get(f"/backups?status=cancelled&cluster_id={east}&type=full", follow_redirects=False)
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "cancelled-full" in html
    assert "cancelled-other" not in html
    assert "cancelled-inc" not in html
    assert "1 matching backup" in html


@patch("app.routes.backup_catalog.OpenStackClient")
def test_keystone_404_short_circuits_as_not_checked_vs_cinder_404(mock_os, app, client):
    _login(client)
    with app.app_context():
        ks_cluster = _create_cluster("keystone-bad")
        cinder_cluster = _create_cluster("cinder-ok")
        t_ks_1 = _create_backup(ks_cluster, "ks-vol-1", backup_id="bkp-ks-1", status="succeeded")
        t_ks_2 = _create_backup(ks_cluster, "ks-vol-2", backup_id="bkp-ks-2", status="succeeded")
        t_cinder_missing = _create_backup(cinder_cluster, "missing-vol", backup_id="bkp-gone", status="succeeded")

    calls = {"keystone-bad": 0, "cinder-ok": 0}

    class FakeClient:
        def __init__(self, cluster, **_kwargs):
            self.cluster = cluster

        def get_backup(self, _bid):
            name = self.cluster["name"]
            calls[name] += 1
            if name == "keystone-bad":
                raise OpenStackError("Keystone endpoint not found", code="keystone_auth", http_status=404)
            raise OpenStackError("Backup not found", code="cinder_http", http_status=404)

    mock_os.side_effect = FakeClient
    resp = client.get(f"/api/backups/live-status?ids={t_ks_1},{t_ks_2},{t_cinder_missing}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert calls["keystone-bad"] == 1
    assert data["statuses"][str(t_ks_1)]["live_status"] == "not_checked"
    assert data["statuses"][str(t_ks_2)]["live_status"] == "not_checked"
    assert data["statuses"][str(t_cinder_missing)]["live_status"] == "not_found"
    assert data["responded_clusters"] == 1
    assert data["total_clusters"] == 2
    assert any(e["cluster_name"] == "keystone-bad" for e in data["cluster_errors"])

    # Second call must NOT serve a cached false not_found for keystone-bad
    resp2 = client.get(f"/api/backups/live-status?ids={t_ks_1},{t_cinder_missing}")
    data2 = resp2.get_json()
    assert data2["statuses"][str(t_ks_1)]["live_status"] == "not_checked"
    assert data2["statuses"][str(t_ks_1)]["cached"] is False
    assert data2["statuses"][str(t_cinder_missing)]["live_status"] == "not_found"
    assert data2["statuses"][str(t_cinder_missing)]["cached"] is True


@patch("app.routes.backup_catalog.OpenStackClient")
def test_undecryptable_cluster_isolated_and_oversized_ids_safe(mock_os, app, client):
    _login(client)
    with app.app_context():
        bad_cid = _create_cluster("broken-secret")
        ok_cid = _create_cluster("healthy-prod")
        t_bad = _create_backup(bad_cid, "bad-vol", backup_id="bkp-bad", status="succeeded")
        t_ok = _create_backup(ok_cid, "ok-vol", backup_id="bkp-ok", status="succeeded")
        with db.db_cursor() as conn:
            conn.execute(
                clusters_table.update()
                .where(clusters_table.c.id == bad_cid)
                .values(password="enc:v1:corrupted-not-valid-fernet")
            )

    class FakeOk:
        def __init__(self, _cluster, **_kwargs):
            pass

        def get_backup(self, bid):
            return {"id": bid, "status": "available", "size": 40, "has_dependent_backups": False}

    mock_os.side_effect = FakeOk

    # /backups page never 500s even with corrupt cluster secret or oversized 64-bit IDs
    page_resp = client.get("/backups?cluster_id=9999999999999&detail=9999999999999&page=9999999999999&per_page=9999999999999")
    assert page_resp.status_code == 200
    assert "healthy-prod" in page_resp.data.decode()

    api_big = client.get("/api/backups/live-status?ids=9999999999999")
    assert api_big.status_code == 200
    assert api_big.get_json()["statuses"] == {}

    # /api/backups/live-status isolates corrupt cluster as not_checked while healthy returns available
    live = client.get(f"/api/backups/live-status?ids={t_bad},{t_ok}")
    assert live.status_code == 200
    ld = live.get_json()
    assert ld["statuses"][str(t_bad)]["live_status"] == "not_checked"
    assert ld["statuses"][str(t_ok)]["live_status"] == "available"
    assert ld["responded_clusters"] == 1
    assert ld["total_clusters"] == 2
    assert any(e["cluster_name"] == "broken-secret" for e in ld["cluster_errors"])


def test_child_counts_exclude_failed_cancelled_deleted_and_created_column_uses_created_at(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        parent_id = _create_backup(
            east, "chain-db", backup_id="bkp-p1", is_incremental=False,
            created_at=datetime(2026, 12, 1, 1, 0),
            finished_at=datetime(2026, 12, 2, 9, 0),
        )
        _create_backup(east, "chain-db", backup_id="bkp-c-ok", is_incremental=True, parent_backup_id="bkp-p1", status="succeeded")
        _create_backup(east, "chain-db", backup_id=None, is_incremental=True, parent_backup_id="bkp-p1", status="failed", stage="failed")
        _create_backup(east, "chain-db", backup_id=None, is_incremental=True, parent_backup_id="bkp-p1", status="cancelled", stage="cancelled")
        del_child = _create_backup(east, "chain-db", backup_id="bkp-c-del", is_incremental=True, parent_backup_id="bkp-p1", status="succeeded")
        with db.db_cursor() as conn:
            conn.execute(
                retention_deletions.insert().values(
                    cluster_id=east,
                    backup_id="bkp-c-del",
                    task_id=del_child,
                    requested_at=datetime(2026, 12, 3, 0, 0),
                    attempted_at=datetime(2026, 12, 3, 0, 1),
                    deleted_at=datetime(2026, 12, 3, 0, 2),
                )
            )
        detail = db.get_backup_catalog_detail(parent_id)
        assert detail["child_count"] == 1
        assert [c["source_backup_id"] for c in detail["child_backups"]] == ["bkp-c-ok"]

        # Unverified backup task copy in /tasks must mention Cinder backup, not restored destination volume
        _create_backup(east, "unk-bk-vol", backup_id=None, status="failed", stage="unverified", message="Lost response")

    # Created (UTC) column displays created_at, not finished_at (year-independent via format_utc)
    from app.formatting import format_utc
    expected_created = format_utc(datetime(2026, 12, 1, 1, 0))
    expected_finished = format_utc(datetime(2026, 12, 2, 9, 0))
    cat_html = client.get("/backups?per_page=2&page=1").data.decode()
    assert "per_page=2" in cat_html
    assert 'name="per_page" value="2"' in cat_html
    parent_row_only = client.get("/backups?q=bkp-p1").data.decode()
    assert expected_created in parent_row_only
    assert expected_finished not in parent_row_only
    assert "1 dependent" in parent_row_only

    # Off-page detail task is tracked separately in data-panel-id (not data-page-ids)
    # while remaining in data-live-ids for initial compatibility.
    offpage_html = client.get(f"/backups?per_page=1&page=1&detail={parent_id}").data.decode()
    assert 'data-live-ids="' in offpage_html
    live_attr = offpage_html.split('data-live-ids="', 1)[1].split('"', 1)[0]
    assert str(parent_id) in live_attr.split(",")
    page_attr = offpage_html.split('data-page-ids="', 1)[1].split('"', 1)[0]
    panel_attr = offpage_html.split('data-panel-id="', 1)[1].split('"', 1)[0]
    assert str(parent_id) not in page_attr.split(",")
    assert panel_attr == str(parent_id)

    # Unverified backup copy on /tasks
    for tab in ("attention", "overview"):
        t_html = client.get(f"/tasks?tab={tab}").data.decode()
        assert "Check the backup in Cinder on" in t_html
        assert "restored destination volume" not in t_html


def test_midnight_created_at_filter_sort_fresh_deletion_markers_and_failure_cooldown(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        auth_bad = _create_cluster("auth-outage")
        # Created 2026-12-01 23:50, finished 2026-12-02 00:10 -> MUST match 2026-12-01, NOT 2026-12-02!
        mid_id = _create_backup(
            east, "midnight-db", backup_id="bkp-mid-1",
            created_at=datetime(2026, 12, 1, 23, 50),
            finished_at=datetime(2026, 12, 2, 0, 10),
        )
        # Newer created_at but earlier finished_at -> MUST sort BEFORE mid_id!
        newer_created_id = _create_backup(
            east, "newer-created", backup_id="bkp-mid-2",
            created_at=datetime(2026, 12, 2, 0, 5),
            finished_at=datetime(2026, 12, 2, 0, 6),
        )
        t_pend = _create_backup(east, "pend-del", backup_id="bkp-pend-del", status="succeeded")
        t_att = _create_backup(east, "att-del", backup_id="bkp-att-del", status="succeeded")
        t_bad = _create_backup(auth_bad, "outage-vol", backup_id="bkp-out-1", status="succeeded")

    assert [i["id"] for i in client.get("/api/backups?from=2026-12-01&to=2026-12-01").get_json()["items"]] == [mid_id]
    assert [i["id"] for i in client.get("/api/backups?from=2026-12-02&to=2026-12-02").get_json()["items"]] == [newer_created_id]
    # Ordering is created_at DESC (newer_created_id first)
    all_mid = [i["id"] for i in client.get("/api/backups?from=2026-12-01&to=2026-12-02").get_json()["items"]]
    assert all_mid == [newer_created_id, mid_id]

    calls = {"east-prod": 0, "auth-outage": 0}

    class FakeClient:
        def __init__(self, cluster, **_kwargs):
            self.cluster = cluster

        def get_backup(self, bid):
            name = self.cluster["name"]
            calls[name] += 1
            if name == "auth-outage":
                raise OpenStackError("auth failed", code="keystone_auth", http_status=401)
            return {"id": bid, "status": "available", "size": 50, "has_dependent_backups": False}

    with patch("app.routes.backup_catalog.OpenStackClient", side_effect=FakeClient):
        # Warm TTL cache for t_pend & t_att as available
        warm = client.get(f"/api/backups/live-status?ids={t_pend},{t_att}").get_json()
        assert warm["statuses"][str(t_pend)]["live_status"] == "available"
        assert warm["statuses"][str(t_att)]["live_status"] == "available"
        assert calls["east-prod"] == 2

        # Add fresh DB deletion markers while TTL cache still holds "available"
        with app.app_context(), db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id="bkp-pend-del", task_id=t_pend,
                requested_at=datetime(2027, 1, 2, 1, 0),
            ))
            conn.execute(retention_deletions.insert().values(
                cluster_id=east, backup_id="bkp-att-del", task_id=t_att,
                requested_at=datetime(2027, 1, 2, 1, 0),
                attempted_at=datetime(2027, 1, 2, 1, 1),
            ))

        fresh_chk = client.get(f"/api/backups/live-status?ids={t_pend},{t_att}").get_json()
        assert fresh_chk["statuses"][str(t_pend)]["deletion_status"] == "pending_delete"
        assert fresh_chk["statuses"][str(t_pend)]["live_status"] == "deleting"
        assert fresh_chk["statuses"][str(t_pend)]["live_label"] == "Pending deletion"
        assert fresh_chk["statuses"][str(t_att)]["deletion_status"] == "deleting"
        assert fresh_chk["statuses"][str(t_att)]["live_label"] == "Deletion attempted"
        assert calls["east-prod"] == 2  # Never consulted Cinder for deletion-marked rows

        # Failed cluster fresh=1 cooldown: second immediate fresh=1 must NOT hit Keystone again
        r1 = client.get(f"/api/backups/live-status?ids={t_bad}&fresh=1").get_json()
        assert r1["statuses"][str(t_bad)]["live_status"] == "not_checked"
        assert calls["auth-outage"] == 1
        r2 = client.get(f"/api/backups/live-status?ids={t_bad}&fresh=1").get_json()
        assert r2["statuses"][str(t_bad)]["live_status"] == "not_checked"
        assert calls["auth-outage"] == 1
        assert len(r2["cluster_errors"]) == 1


def test_backup_catalog_postgres_parity(pg_app):
    with pg_app.app_context():
        east = _create_cluster("pg-east")
        west = _create_cluster("pg-west")
        parent_id = _create_backup(
            east, "inv_db%01", vol_id="vol-pg-1", backup_id="bkp-pg-p1",
            is_incremental=False,
            created_at=datetime(2026, 12, 1, 23, 50),
            finished_at=datetime(2026, 12, 2, 0, 10),
        )
        child_ok = _create_backup(
            east, "inv_db%01", vol_id="vol-pg-1", backup_id="bkp-pg-c1",
            is_incremental=True, parent_backup_id="bkp-pg-p1",
            created_at=datetime(2026, 12, 21, 9, 50),
            finished_at=datetime(2026, 12, 21, 10, 0),
        )
        _create_backup(
            east, "inv_db%01", vol_id="vol-pg-1", backup_id=None,
            is_incremental=True, parent_backup_id="bkp-pg-p1",
            status="failed", stage="failed",
            created_at=datetime(2026, 12, 21, 11, 0),
        )
        # Split decoy controls proving '_' and '%' escaping independently in PostgreSQL ILIKE
        decoy_id = _create_backup(
            east, "invXdbZ01", vol_id="vol-pg-decoy", backup_id="bkp-pg-decoy",
            is_incremental=False,
            created_at=datetime(2026, 12, 18, 9, 0),
            finished_at=datetime(2026, 12, 18, 9, 5),
        )
        decoy_underscore_id = _create_backup(
            east, "invXdb%01", vol_id="vol-pg-decoy-u", backup_id="bkp-pg-decoy-u",
            is_incremental=False,
            created_at=datetime(2026, 12, 18, 9, 10),
            finished_at=datetime(2026, 12, 18, 9, 15),
        )
        decoy_percent_id = _create_backup(
            east, "inv_dbZ01", vol_id="vol-pg-decoy-p", backup_id="bkp-pg-decoy-p",
            is_incremental=False,
            created_at=datetime(2026, 12, 18, 9, 20),
            finished_at=datetime(2026, 12, 18, 9, 25),
        )
        del_id = _create_backup(
            west, "old-west", vol_id="vol-pg-2", backup_id="bkp-pg-del",
            is_incremental=False,
            created_at=datetime(2026, 12, 19, 9, 50),
            finished_at=datetime(2026, 12, 19, 10, 0),
        )
        pend_id = _create_backup(
            west, "pend-west", vol_id="vol-pg-3", backup_id="bkp-pg-pend",
            is_incremental=False,
            created_at=datetime(2026, 12, 22, 8, 0),
        )
        att_id = _create_backup(
            west, "att-west", vol_id="vol-pg-4", backup_id="bkp-pg-att",
            is_incremental=False,
            created_at=datetime(2026, 12, 22, 9, 0),
        )
        with db.db_cursor() as conn:
            conn.execute(
                retention_deletions.insert().values(
                    cluster_id=west,
                    backup_id="bkp-pg-del",
                    task_id=del_id,
                    requested_at=datetime(2026, 12, 22, 0, 0),
                    deleted_at=datetime(2026, 12, 22, 0, 5),
                )
            )
            conn.execute(
                retention_deletions.insert().values(
                    cluster_id=west,
                    backup_id="bkp-pg-pend",
                    task_id=pend_id,
                    requested_at=datetime(2026, 12, 22, 8, 10),
                )
            )
            conn.execute(
                retention_deletions.insert().values(
                    cluster_id=west,
                    backup_id="bkp-pg-att",
                    task_id=att_id,
                    requested_at=datetime(2026, 12, 22, 9, 10),
                    attempted_at=datetime(2026, 12, 22, 9, 15),
                )
            )

        assert db.count_backup_catalog() == 9
        # Literal LIKE matching must NOT match any decoy ('_' and '%' escaped independently)
        assert db.count_backup_catalog(search="inv_db%01") == 3
        assert db.count_backup_catalog(search="invXdb%01") == 1
        assert db.count_backup_catalog(search="inv_dbZ01") == 1
        assert db.count_backup_catalog(search="invXdbZ01") == 1
        assert db.count_backup_catalog(date_from="0001-01-01", date_to="9999-12-31") == 9
        # Midnight-crossing created_at filter: matches 2026-12-01, NOT 2026-12-02
        assert [r["id"] for r in db.list_backup_catalog(date_from="2026-12-01", date_to="2026-12-01")] == [parent_id]
        assert db.count_backup_catalog(date_from="2026-12-02", date_to="2026-12-02") == 0
        # Surviving available excludes deleted, pending_delete, and deleting rows
        assert db.count_backup_catalog(task_status="available") == 5
        assert {r["id"] for r in db.list_backup_catalog(task_status="available")} == {
            parent_id, child_ok, decoy_id, decoy_underscore_id, decoy_percent_id,
        }
        assert db.get_backup_catalog_detail(parent_id)["child_count"] == 1
        assert db.get_backup_catalog_detail(pend_id)["retention_state"] == "pending_delete"
        assert db.get_backup_catalog_detail(att_id)["retention_state"] == "deleting"
        assert db.get_backup_catalog_detail(del_id)["retention_state"] == "deleted"
        assert db.get_backup_catalog_detail(9999999999999) is None
        by_ids = {r["id"]: r for r in db.list_backup_catalog_by_ids([9999999999999, parent_id, pend_id, att_id, del_id])}
        assert by_ids[pend_id]["deletion_requested_at"] is not None
        assert by_ids[att_id]["deletion_attempted_at"] is not None
        assert by_ids[del_id]["deletion_deleted_at"] is not None
