from datetime import datetime
import traceback
from unittest.mock import MagicMock, Mock, patch

from cryptography.fernet import Fernet
import pytest
import requests

from app import db
from app.security.redaction import failure_summary, redact_error
from app.services.backup_scheduler import cron_expression, next_run
from app.services.failure_notifications import DeliveryFailure, send_notification, validate_channel
from app.services.openstack import OpenStackClient, OpenStackError
from app.services.tasks import process_task
from tests.unit.test_openstack_client import config

SECRET = "fixture-secret-keep-out"
PAYLOAD = {
    "task_id": 1, "operation": "backup", "resource_name": "Example disk",
    "timestamp_utc": "2027-01-01T08:00:00Z", "failure_summary": "Cinder rejected the request.",
}


@pytest.mark.parametrize("value", ["@daily", "0 0 0 * * *", "TZ=UTC 0 0 * * *", "60 * * * *", ""])
def test_cron_is_five_fields(value):
    with pytest.raises(ValueError):
        cron_expression(value)


def test_cron_weekdays_and_utc_boundary():
    assert next_run(cron_expression("  15  8 * * MON-FRI "), datetime(2027, 1, 1, 8, 15)) == datetime(
        2027, 1, 4, 8, 15,
    )


def test_redacts_legacy_response_urls_passwords_keys_and_tracebacks():
    legacy = (
        "operation unavailable password='fixture-password with spaces' "
        "X-Subject-Token: fixture-token https://admin:fixture-url@cloud.example "
        f"CLUSTER_CREDENTIALS_KEY={Fernet.generate_key().decode()}\n"
        "Traceback (most recent call last):\n    private-code and unlabelled secret"
    )
    assert redact_error(legacy) == "operation unavailable [redacted] [redacted] [redacted URL] [redacted]"


@pytest.mark.parametrize("operation", ["authenticate", "get_volume", "json"])
@pytest.mark.parametrize("delivery", ["body", "exception"])
def test_openstack_errors_exclude_raw_responses_and_exception_chains(operation, delivery):
    client = OpenStackClient(config())
    client._cinder_endpoint = "https://cinder.example"
    client._token = "fixture-token"
    reply = Mock(status_code=401 if operation == "authenticate" else 500, text=SECRET)
    reply.json.side_effect = ValueError(SECRET)
    with patch("app.services.openstack.requests.post", return_value=reply) as auth, patch(
        "app.services.openstack.requests.request", return_value=reply,
    ) as request:
        if delivery == "exception":
            auth.side_effect = request.side_effect = requests.ConnectionError(SECRET)
        with pytest.raises(OpenStackError) as raised:
            if operation == "json":
                client._json(reply, f"https://admin:{SECRET}@cinder.example")
            elif operation == "get_volume":
                client.get_volume("volume")
            else:
                client.authenticate()
    assert SECRET not in "".join(traceback.format_exception(raised.value))
    assert raised.value.retryable is (operation != "json" and (delivery == "exception" or operation == "get_volume"))


def test_task_logs_and_legacy_projections_redact_errors_only(app, caplog):
    with app.app_context():
        cluster = db.create_cluster(name="Example")
        task_id, _ = db.create_task("backup", volume_name="token=fixture-volume", source_cluster_id=cluster)
        task = db.claim_next_task()
        with patch("app.services.tasks.OpenStackClient", side_effect=RuntimeError(SECRET)):
            process_task(app, task)
        assert "RuntimeError" in caplog.text
        assert "unexpected_error" in caplog.text
        assert SECRET not in caplog.text
        from app.db.schema import tasks

        with db.db_cursor() as conn:
            conn.execute(tasks.update().where(tasks.c.id == task_id).values(
                message=f"password={SECRET}", error_detail=f"token={SECRET}",
            ))
        for row in (db.get_task(task_id), db.list_attention_tasks()[0], db.list_tasks()[0]):
            assert row["volume_name"] == "token=fixture-volume"
            assert SECRET not in row["message"]
            assert SECRET not in row["error_detail"]


def test_auth_response_secret_does_not_reach_connection_ui_or_logs(app, caplog):
    with app.app_context():
        cluster_id = db.create_cluster(**config())
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, role="admin", username="admin", csrf_token="test-token")
    reply = Mock(status_code=401, text=SECRET)
    with patch("app.services.openstack.requests.post", return_value=reply):
        result = client.post(f"/clusters/{cluster_id}/test", data={"csrf_token": "test-token"})
    assert result.status_code == 302
    result = client.get("/clusters")
    assert b"Keystone authentication failed" in result.data
    assert SECRET.encode() not in result.data
    assert SECRET not in caplog.text


@pytest.mark.parametrize("kind, url", [
    ("webhook", "http://alerts.example/invalid"),
    ("webhook", "https://alerts.example@outside.example/invalid"),
    ("webhook", "https://outside.example/invalid"),
    ("webhook", "https://alerts.example:444/invalid"),
    ("webhook", "https://alerts.example\\@outside.example/invalid"),
    ("slack", "https://alerts.example/services/invalid"),
])
def test_webhook_destination_is_restricted(app, kind, url):
    app.config["NOTIFICATION_WEBHOOK_HOSTS"] = "alerts.example"
    with app.app_context(), pytest.raises(ValueError):
        validate_channel(kind, {"url": url})


def test_webhook_and_slack_send_without_redirects_or_proxy(app):
    app.config["NOTIFICATION_WEBHOOK_HOSTS"] = "alerts.example,hooks.slack.com"
    with app.app_context(), patch("app.services.failure_notifications.requests.Session") as new:
        session = new.return_value.__enter__.return_value
        response = session.post.return_value.__enter__.return_value
        response.status_code = 204
        url = "https://alerts.example/fixture"
        send_notification("webhook", {"url": url}, PAYLOAD)
        session.post.assert_called_once_with(url, json=PAYLOAD, timeout=10, allow_redirects=False, stream=True)
        assert session.trust_env is False
        send_notification("slack", {"url": "https://hooks.slack.com/services/fixture"}, PAYLOAD)
        assert session.post.call_args.kwargs["json"]["mrkdwn"] is False
        response.status_code = 302
        with pytest.raises(DeliveryFailure, match="HTTP 302"):
            send_notification("webhook", {"url": url}, PAYLOAD)
        assert session.post.call_count == 3


def test_email_uses_tls_and_no_config_secrets_in_message(app):
    app.config["NOTIFICATION_SMTP_HOSTS"] = "mail.example"
    with app.app_context(), patch("app.services.failure_notifications.smtplib.SMTP_SSL") as smtp:
        connection = MagicMock()
        smtp.return_value.__enter__.return_value = connection
        send_notification("email", {
            "host": "mail.example", "sender": "ops@example.com", "recipient": "oncall@example.com",
            "username": "fixture", "password": SECRET,
        }, PAYLOAD)
        assert smtp.call_args.args == ("mail.example", 465)
        assert smtp.call_args.kwargs["context"].check_hostname
        connection.login.assert_called_once_with("fixture", SECRET)
        message = connection.send_message.call_args.args[0]
        assert SECRET not in message.as_string()
        assert PAYLOAD["resource_name"] in message.get_content()


def test_backup_timeout_error_code_and_redaction():
    client = OpenStackClient(config())
    client.get_backup = Mock(return_value={"status": "creating"})
    with patch("app.services.openstack.time.sleep"):
        with pytest.raises(OpenStackError) as raised:
            client.wait_for_backup_status("backup-id", interval=1, timeout=1)
    assert raised.value.code == "backup_timeout"
    assert client.name not in str(raised.value)
    assert failure_summary("backup", "failed", raised.value.code) == (
        "The backup did not complete before the monitoring deadline."
    )
