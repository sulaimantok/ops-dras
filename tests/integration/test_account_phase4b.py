import io
import json
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from PIL import Image
from sqlalchemy import create_engine, inspect
from werkzeug.security import check_password_hash

from app import db
from app.db.schema import audit_logs
from tests.conftest import csrf_token


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client, "/login")
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def _image_bytes(fmt="PNG", size=(500, 300), color=(29, 78, 216), mode="RGB"):
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=90)
    elif fmt == "WEBP":
        img.save(buf, format="WEBP", quality=85)
    elif fmt == "GIF":
        img.save(buf, format="GIF")
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


def test_alembic_single_linear_head_and_roundtrip(tmp_path, monkeypatch):
    db_path = tmp_path / "alembic_roundtrip.sqlite3"
    url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    rev = script.get_revision("20270102_4b_user_account_center")
    assert rev.down_revision == "20270101_08"

    command.upgrade(cfg, "head")
    engine = create_engine(url)
    expected_cols = {
        "display_name",
        "avatar_color",
        "avatar_blob",
        "avatar_mime",
        "avatar_updated_at",
        "preferences_json",
        "session_version",
        "last_login_at",
    }
    assert expected_cols.issubset({c["name"] for c in inspect(engine).get_columns("users")})

    command.downgrade(cfg, "20270101_08")
    assert expected_cols.isdisjoint({c["name"] for c in inspect(engine).get_columns("users")})

    command.upgrade(cfg, "head")
    assert expected_cols.issubset({c["name"] for c in inspect(engine).get_columns("users")})
    engine.dispose()


def test_account_requires_login_and_tabs_render(client):
    resp = client.get("/account")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]

    _login(client)
    for tab, marker in (
        ("profile", "Display name"),
        ("photo", "Profile photo"),
        ("password", "Current password"),
        ("preferences", "Table density"),
    ):
        page = client.get(f"/account?tab={tab}")
        assert page.status_code == 200
        assert marker in page.data.decode()


def test_profile_update_validation_and_login_timestamp(app, client):
    _login(client)
    with app.app_context():
        user = db.get_user_by_username("admin")
        assert user["last_login_at"] is not None
        assert user["session_version"] == 1

    token = csrf_token(client, "/account?tab=profile")
    bad = client.post(
        "/account/profile",
        data={
            "csrf_token": token,
            "display_name": "Admin",
            "avatar_color": "#ff00ff",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 400
    assert b"Invalid avatar color" in bad.data

    too_long = client.post(
        "/account/profile",
        data={
            "csrf_token": token,
            "display_name": "A" * 81,
            "avatar_color": "#0f766e",
        },
        follow_redirects=False,
    )
    assert too_long.status_code == 400
    assert b"80 characters" in too_long.data

    good = client.post(
        "/account/profile",
        data={
            "csrf_token": token,
            "display_name": "  Darma\x00 Wijaya  ",
            "avatar_color": "#0f766e",
        },
        follow_redirects=True,
    )
    assert good.status_code == 200
    html = good.data.decode()
    assert "Darma Wijaya" in html
    assert "avatar-tone-teal" in html
    assert "style=" not in html
    assert ">DW<" in html or "DW</span>" in html

    with app.app_context():
        updated = db.get_user_by_username("admin")
        assert updated["display_name"] == "Darma Wijaya"
        assert updated["avatar_color"] == "#0f766e"
        assert updated["initials"] == "DW"


def test_avatar_upload_resizes_strips_and_rejects_unsafe(app, client):
    _login(client)
    with app.app_context():
        user_id = db.get_user_by_username("admin")["id"]

    # No avatar yet -> 404
    assert client.get(f"/account/avatar/{user_id}").status_code == 404

    token = csrf_token(client, "/account?tab=photo")

    # Animated APNG and multi-frame WebP must be rejected.
    f1 = Image.new("RGB", (64, 64), (255, 0, 0))
    f2 = Image.new("RGB", (64, 64), (0, 0, 255))
    apng_buf = io.BytesIO()
    f1.save(apng_buf, format="PNG", save_all=True, append_images=[f2], duration=100, loop=0)
    webp_anim_buf = io.BytesIO()
    f1.save(webp_anim_buf, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)

    # Reject SVG, HTML, GIF, animated APNG/WebP, oversized payload
    for filename, mime, payload in (
        ("evil.svg", "image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
        ("evil.png", "image/png", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
        ("page.html", "text/html", b"<!doctype html><html><script>alert(1)</script></html>"),
        ("anim.gif", "image/gif", _image_bytes("GIF", (100, 100))),
        ("spoof.png", "image/png", _image_bytes("GIF", (100, 100))),
        ("anim.png", "image/png", apng_buf.getvalue()),
        ("anim.webp", "image/webp", webp_anim_buf.getvalue()),
        ("huge.png", "image/png", b"\x89PNG\r\n\x1a\n" + b"0" * (2 * 1024 * 1024 + 10)),
    ):
        resp = client.post(
            "/account/avatar",
            data={"csrf_token": token, "avatar": (io.BytesIO(payload), filename, mime)},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400, f"expected 400 for {filename} ({mime})"
        assert client.get(f"/account/avatar/{user_id}").status_code == 404

    # Valid EXIF-rotated JPEG (Orientation=6 -> 90 deg CW) succeeds and strips EXIF
    rot_img = Image.new("RGB", (300, 200), (15, 118, 110))
    for y in range(200):
        for x in range(150):
            rot_img.putpixel((x, y), (29, 78, 216))
    exif = rot_img.getexif()
    exif[0x0112] = 6  # Rotate 90 CW
    rot_buf = io.BytesIO()
    rot_img.save(rot_buf, format="JPEG", exif=exif.tobytes(), quality=90)
    rot_resp = client.post(
        "/account/avatar",
        data={"csrf_token": token, "avatar": (io.BytesIO(rot_buf.getvalue()), "rotated.jpg", "image/jpeg")},
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert rot_resp.status_code == 302
    served_rot = client.get(f"/account/avatar/{user_id}")
    assert served_rot.status_code == 200
    with Image.open(io.BytesIO(served_rot.data)) as decoded:
        assert decoded.size == (256, 256)
        assert not decoded.info.get("exif")
        assert not decoded.getexif()
        # After 90 CW rotation, left blue half becomes top blue half; top should be more blue than bottom.
        top_px = decoded.getpixel((128, 32))
        bot_px = decoded.getpixel((128, 224))
        assert top_px[2] > bot_px[2]

    # Valid PNG, JPEG, WebP succeed and re-encode to 256x256 with nosniff
    for filename, mime, payload in (
        ("me.png", "image/png", _image_bytes("PNG", (640, 360), (29, 78, 216))),
        ("me.jpg", "image/jpeg", _image_bytes("JPEG", (400, 800), (15, 118, 110))),
        ("me.webp", "image/webp", _image_bytes("WEBP", (512, 512), (124, 58, 237))),
    ):
        resp = client.post(
            "/account/avatar",
            data={"csrf_token": token, "avatar": (io.BytesIO(payload), filename, mime)},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        assert resp.status_code == 302, f"expected 302 for {filename}"
        served = client.get(f"/account/avatar/{user_id}")
        assert served.status_code == 200
        assert served.headers["Content-Type"] in ("image/webp", "image/png")
        assert served.headers["X-Content-Type-Options"] == "nosniff"
        assert served.headers["Cache-Control"] == "private, no-store"
        assert len(served.data) <= 128 * 1024
        with Image.open(io.BytesIO(served.data)) as decoded:
            assert decoded.size == (256, 256)
            assert decoded.format in ("WEBP", "PNG")
            assert not decoded.info.get("exif")

    # Delete avatar -> 404 again
    del_resp = client.post(
        "/account/avatar/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert del_resp.status_code == 302
    assert client.get(f"/account/avatar/{user_id}").status_code == 404

    with app.app_context(), db.db_cursor() as conn:
        actions = [
            row["action"]
            for row in conn.execute(audit_logs.select().order_by(audit_logs.c.id)).mappings()
        ]
    assert "user.avatar_updated" in actions
    assert "user.avatar_removed" in actions


def test_password_change_rotates_session_version_and_rate_limits(app):
    client_a = app.test_client()
    client_b = app.test_client()
    _login(client_a)
    _login(client_b)

    assert client_a.get("/dashboard").status_code == 200
    assert client_b.get("/dashboard").status_code == 200

    token_a = csrf_token(client_a, "/account?tab=password")

    # Short / mismatched / same rejected without bumping session_version
    short_resp = client_a.post(
        "/account/password",
        data={
            "csrf_token": token_a,
            "current_password": "test-password",
            "new_password": "short",
            "confirm_password": "short",
        },
    )
    assert short_resp.status_code == 400
    assert b"at least 12 characters" in short_resp.data

    mismatch_resp = client_a.post(
        "/account/password",
        data={
            "csrf_token": token_a,
            "current_password": "test-password",
            "new_password": "new-strong-password-123",
            "confirm_password": "different-password-123",
        },
    )
    assert mismatch_resp.status_code == 400
    assert b"do not match" in mismatch_resp.data

    same_resp = client_a.post(
        "/account/password",
        data={
            "csrf_token": token_a,
            "current_password": "test-password",
            "new_password": "test-password",
            "confirm_password": "test-password",
        },
    )
    assert same_resp.status_code == 400
    assert b"different from your current" in same_resp.data

    # Valid password change rotates session_version: A stays signed in, B is invalidated!
    ok_resp = client_a.post(
        "/account/password",
        data={
            "csrf_token": token_a,
            "current_password": "test-password",
            "new_password": "rotated-secret-password-99",
            "confirm_password": "rotated-secret-password-99",
        },
        follow_redirects=False,
    )
    assert ok_resp.status_code == 302
    assert client_a.get("/dashboard").status_code == 200

    b_resp = client_b.get("/dashboard", follow_redirects=False)
    assert b_resp.status_code == 302
    assert "/login" in b_resp.headers["Location"]

    b_api = client_b.get("/api/clusters/1/volumes", follow_redirects=False)
    assert b_api.status_code == 401

    with app.app_context():
        user = db.get_user_by_username("admin")
        assert user["session_version"] == 2
        logs = db.list_audit_logs(50)
        assert any(row["action"] == "user.password_changed" for row in logs)
        # Never leak plaintext passwords in audit logs.
        joined = json.dumps(logs, default=str)
        assert "rotated-secret-password-99" not in joined
        assert "test-password" not in joined

    # Wrong current password is rejected and rate-limited (LOGIN_RATE_LIMIT_ATTEMPTS = 3 in test fixture)
    for _ in range(3):
        wrong = client_a.post(
            "/account/password",
            data={
                "csrf_token": token_a,
                "current_password": "wrong-password-123",
                "new_password": "another-strong-password-456",
                "confirm_password": "another-strong-password-456",
            },
        )
        assert wrong.status_code == 400
    blocked = client_a.post(
        "/account/password",
        data={
            "csrf_token": token_a,
            "current_password": "rotated-secret-password-99",
            "new_password": "another-strong-password-456",
            "confirm_password": "another-strong-password-456",
        },
    )
    assert blocked.status_code == 429


def test_preferences_and_x_csrf_token_header(app, client):
    _login(client)
    token = csrf_token(client, "/account?tab=preferences")

    # Reject missing CSRF and non-ASCII CSRF cleanly (400, not 500)
    assert client.post("/account/preferences", json={"sidebar_collapsed": True}).status_code == 400
    assert (
        client.post(
            "/account/preferences",
            json={"sidebar_collapsed": True},
            headers={"X-CSRF-Token": "bäd-token"},
        ).status_code
        == 400
    )

    # JSON update accepted with X-CSRF-Token header
    resp = client.post(
        "/account/preferences",
        json={"sidebar_collapsed": True, "table_density": "compact", "timezone": "UTC"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["preferences"] == {
        "sidebar_collapsed": True,
        "table_density": "compact",
        "timezone": "UTC",
    }

    page = client.get("/dashboard").data.decode()
    assert 'data-density="compact"' in page
    assert 'data-sidebar-default="1"' in page

    # Invalid JSON preference value rejected
    bad = client.post(
        "/account/preferences",
        json={"table_density": "ultra-tiny"},
        headers={"X-CSRF-Token": token},
    )
    assert bad.status_code == 400

    # HTML form update works cleanly (No-JS path)
    form_resp = client.post(
        "/account/preferences",
        data={
            "csrf_token": token,
            "sidebar_collapsed_present": "1",
            "table_density": "comfortable",
            "timezone": "UTC",
        },
        follow_redirects=False,
    )
    assert form_resp.status_code == 302
    with app.app_context():
        prefs = db.get_user_by_username("admin")["preferences"]
        assert prefs == {
            "sidebar_collapsed": False,
            "table_density": "comfortable",
            "timezone": "UTC",
        }


def test_sidebar_p3_semantics_and_99_plus_badge(client):
    _login(client)
    with patch("app.db.task_tab_counts", return_value={"attention": 142, "in_progress": 0, "finished": 0}):
        html = client.get("/dashboard").data.decode()

    assert '<button type="button" class="sidebar-user" id="sidebar-account-trigger"' in html
    assert '<button type="button" class="account-trigger" id="account-trigger"' in html
    assert 'id="account-menu" role="menu"' in html
    assert 'data-count="142" title="142 tasks needing attention">99+<span class="sr-only"> (142 total) tasks needing attention</span>' in html
    assert 'href="/account?tab=profile"' in html
    assert 'href="/account?tab=photo"' in html
    assert 'href="/account?tab=password"' in html
    assert 'href="/account?tab=preferences"' in html


def test_request_body_limit_413_and_valid_near_2mib_upload(app, client):
    _login(client)
    token = csrf_token(client, "/account?tab=photo")
    with app.app_context():
        user_id = db.get_user_by_username("admin")["id"]

    # > 3 MiB request returns HTTP 413 (HTML upload and JSON API)
    oversized = b"\x89PNG\r\n\x1a\n" + b"x" * (3 * 1024 * 1024 + 1024)
    resp_html = client.post(
        "/account/avatar",
        data={"csrf_token": token, "avatar": (io.BytesIO(oversized), "too-big.png", "image/png")},
        content_type="multipart/form-data",
    )
    assert resp_html.status_code == 413
    assert b"Upload is too large" in resp_html.data

    resp_api = client.post(
        "/account/preferences",
        data=b'{"pad":"' + b"a" * (3 * 1024 * 1024 + 100) + b'"}',
        content_type="application/json",
        headers={"X-CSRF-Token": token},
    )
    assert resp_api.status_code == 413
    assert resp_api.get_json() == {"error": "request_too_large"}

    # Valid ~1.9 MiB JPEG (<= 2 MiB upload cap, inside 3 MiB MAX_CONTENT_LENGTH) succeeds and strips metadata!
    raw_img = Image.new("RGB", (1200, 1200), (29, 78, 216))
    buf = io.BytesIO()
    raw_img.save(buf, format="JPEG", quality=92)
    data = buf.getvalue()
    while len(data) < 1_950_000:
        chunk = b"a" * min(60000, 1_950_000 - len(data))
        seg = b"\xff\xfe" + (len(chunk) + 2).to_bytes(2, "big") + chunk
        data = data[:-2] + seg + data[-2:]
    assert 1_900_000 <= len(data) <= 2 * 1024 * 1024, f"unexpected fixture size: {len(data)}"
    ok = client.post(
        "/account/avatar",
        data={"csrf_token": token, "avatar": (io.BytesIO(data), "large.jpg", "image/jpeg")},
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert ok.status_code == 302
    served = client.get(f"/account/avatar/{user_id}")
    assert served.status_code == 200
    assert len(served.data) <= 128 * 1024


def test_avatar_authorization_self_or_admin_only(app):
    with app.app_context():
        admin_id = db.get_user_by_username("admin")["id"]
        op_id = db.create_user("op_avatar", "operator-password-123", "operator")
        db.set_user_avatar(admin_id, blob=_image_bytes("PNG", (256, 256)), mime="image/png")
        db.set_user_avatar(op_id, blob=_image_bytes("PNG", (256, 256)), mime="image/png")

    op_client = app.test_client()
    admin_client = app.test_client()
    _login(op_client, "op_avatar", "operator-password-123")
    _login(admin_client, "admin", "test-password")

    assert op_client.get(f"/account/avatar/{op_id}").status_code == 200
    assert op_client.get(f"/account/avatar/{admin_id}").status_code == 403
    assert admin_client.get(f"/account/avatar/{op_id}").status_code == 200


def test_whitespace_password_rejected_and_concurrent_sv_race(app, client):
    _login(client)
    token = csrf_token(client, "/account?tab=password")

    ws_resp = client.post(
        "/account/password",
        data={
            "csrf_token": token,
            "current_password": "test-password",
            "new_password": "            ",
            "confirm_password": "            ",
        },
    )
    assert ws_resp.status_code == 400
    assert b"non-whitespace" in ws_resp.data

    with app.app_context():
        user = db.get_user_by_username("admin")
        initial_sv = user["session_version"]
        # First update wins at expected_session_version == initial_sv
        first_sv = db.update_user_password(
            user["id"],
            new_password="first-winner-password-123",
            expected_session_version=initial_sv,
            audit_actor="admin",
            audit_ip="127.0.0.1",
        )
        assert first_sv == initial_sv + 1
        # Second update using stale expected_session_version must fail cleanly without overwriting or auditing
        second_sv = db.update_user_password(
            user["id"],
            new_password="second-stale-password-456",
            expected_session_version=initial_sv,
            audit_actor="admin",
            audit_ip="127.0.0.1",
        )
        assert second_sv is None
        after = db.get_user_by_username("admin")
        assert after["session_version"] == first_sv
        assert check_password_hash(after["password_hash"], "first-winner-password-123")
        pw_logs = [row for row in db.list_audit_logs(50) if row["action"] == "user.password_changed"]
        assert len(pw_logs) == 1


def test_spoofed_xff_header_does_not_bypass_limit_or_corrupt_audit(app, client):
    _login(client)
    token = csrf_token(client, "/account?tab=password")
    spoofed = "x" * 120  # exceeds audit_logs.ip_address String(64)

    for _ in range(3):
        resp = client.post(
            "/account/password",
            data={
                "csrf_token": token,
                "current_password": "wrong-password-123",
                "new_password": "new-valid-password-123",
                "confirm_password": "new-valid-password-123",
            },
            headers={"X-Forwarded-For": spoofed},
        )
        assert resp.status_code == 400

    blocked = client.post(
        "/account/password",
        data={
            "csrf_token": token,
            "current_password": "test-password",
            "new_password": "new-valid-password-123",
            "confirm_password": "new-valid-password-123",
        },
        headers={"X-Forwarded-For": spoofed},
    )
    assert blocked.status_code == 429

    with app.app_context():
        logs = [row for row in db.list_audit_logs(50) if row["action"] == "user.password_change_failed"]
        assert len(logs) == 3
        assert all((row["ip_address"] is None or len(row["ip_address"]) <= 64) for row in logs)
        assert all(row["ip_address"] != spoofed for row in logs)


def test_password_change_and_audit_rollback_atomically(app):
    with app.app_context():
        user = db.get_user_by_username("admin")
        orig_hash = user["password_hash"]
        orig_sv = user["session_version"]
        orig_pw_logs = len([row for row in db.list_audit_logs(50) if row["action"] == "user.password_changed"])

        def boom():
            raise RuntimeError("audit insert failure")

        # Simulate DB failure on audit insert inside the same transaction
        try:
            with patch.object(audit_logs, "insert", side_effect=boom):
                db.update_user_password(
                    user["id"],
                    new_password="should-rollback-password-123",
                    expected_session_version=orig_sv,
                    audit_actor="admin",
                    audit_ip="127.0.0.1",
                )
        except RuntimeError:
            pass
        after = db.get_user_by_username("admin")
        assert after["password_hash"] == orig_hash
        assert after["session_version"] == orig_sv
        assert len([row for row in db.list_audit_logs(50) if row["action"] == "user.password_changed"]) == orig_pw_logs


def test_spoofed_xff_postgres_atomic_rate_limit(pg_app):
    client = pg_app.test_client()
    _login(client)
    token = csrf_token(client, "/account?tab=password")
    spoofed = "f" * 100

    for _ in range(3):
        resp = client.post(
            "/account/password",
            data={
                "csrf_token": token,
                "current_password": "wrong-password-123",
                "new_password": "new-valid-password-123",
                "confirm_password": "new-valid-password-123",
            },
            headers={"X-Forwarded-For": spoofed},
        )
        assert resp.status_code == 400

    blocked = client.post(
        "/account/password",
        data={
            "csrf_token": token,
            "current_password": "test-password",
            "new_password": "new-valid-password-123",
            "confirm_password": "new-valid-password-123",
        },
        headers={"X-Forwarded-For": spoofed},
    )
    assert blocked.status_code == 429

    with pg_app.app_context():
        logs = [row for row in db.list_audit_logs(50) if row["action"] == "user.password_change_failed"]
        assert len(logs) == 3
        assert all((row["ip_address"] is None or len(row["ip_address"]) <= 64) for row in logs)


def test_server_saved_sidebar_pref_flag_rendered(app, client):
    _login(client)
    page_unsaved = client.get("/dashboard").data.decode()
    assert 'data-sidebar-saved="0"' in page_unsaved

    token = csrf_token(client, "/account?tab=preferences")
    resp = client.post(
        "/account/preferences",
        json={"sidebar_collapsed": True},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 200
    page_saved = client.get("/dashboard").data.decode()
    assert 'data-sidebar-saved="1"' in page_saved
    assert 'data-sidebar-default="1"' in page_saved
    assert "var __sdSaved = true;" in page_saved
    assert 'var __sdDb = "1";' in page_saved
