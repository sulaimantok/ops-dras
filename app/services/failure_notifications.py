"""Persist and deliver failure notifications independently of task execution."""
from datetime import timedelta, timezone
from email.headerregistry import Address
from email.errors import HeaderParseError
from email.message import EmailMessage
import json
import smtplib
import ssl
from urllib.parse import urlsplit
from uuid import uuid4

from flask import current_app
import requests
from sqlalchemy import literal, select

from app import db
from app.db.schema import notification_channels, notification_deliveries
from app.security.redaction import failure_summary, redact_error
from app.services.backup_scheduler import utcnow

MAX_ATTEMPTS = 3
DELIVERY_TIMEOUT = 10
CLAIM_TIMEOUT = timedelta(minutes=3)


class DeliveryFailure(Exception):
    pass


def _allowed_host(host, config_key):
    allowed = {item.strip().lower() for item in current_app.config[config_key].split(",") if item.strip()}
    if host is None or host.lower() not in allowed:
        raise ValueError("Destination host is outside the configured allowlist")


def validate_channel(kind, config):
    if kind in {"webhook", "slack"}:
        url = config.get("url", "")
        if len(url) > 2048 or any(ord(char) <= 32 for char in url) or "\\" in url:
            raise ValueError("Enter a valid HTTPS destination URL")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.port not in {None, 443} or parsed.username is not None
                or parsed.password is not None or parsed.fragment):
            raise ValueError("Use an HTTPS URL on port 443 without userinfo or a fragment")
        _allowed_host(parsed.hostname, "NOTIFICATION_WEBHOOK_HOSTS")
        if kind == "slack" and (
            parsed.hostname not in {"hooks.slack.com", "hooks.slack-gov.com"}
            or not parsed.path.startswith("/services/")
        ):
            raise ValueError("Enter a Slack incoming webhook URL")
        return {"url": url}

    if kind != "email":
        raise ValueError("Choose webhook, Slack or email")
    host = config.get("host", "")
    _allowed_host(host, "NOTIFICATION_SMTP_HOSTS")
    sender, recipient = config.get("sender", ""), config.get("recipient", "")
    for address in (sender, recipient):
        try:
            if not address or len(address) > 254 or not address.isascii() or any(ord(c) <= 32 for c in address):
                raise ValueError
            parsed_address = Address(addr_spec=address)
            if not parsed_address.domain:
                raise ValueError
        except (ValueError, HeaderParseError):
            raise ValueError("Enter one sender and one recipient email address") from None
    username, password = config.get("username", ""), config.get("password", "")
    if bool(username) != bool(password) or max(len(username), len(password)) > 1024:
        raise ValueError("Enter both SMTP username and password, or leave both blank")
    return {"host": host, "sender": sender, "recipient": recipient, "username": username, "password": password}


def enqueue_failure(conn, task):
    if task["task_type"] not in {"backup", "restore"} or task["stage"] not in {"failed", "unverified"}:
        return
    resource = (
        task["dest_volume_name"] if task["task_type"] == "restore" else None
    ) or task["volume_name"] or task["volume_id"] or "Unknown volume"
    finished_at = task["finished_at"].replace(tzinfo=timezone.utc)
    payload = {
        "task_id": task["id"],
        "operation": task["task_type"],
        "resource_name": " ".join(redact_error(resource).split())[:255],
        "timestamp_utc": finished_at.isoformat().replace("+00:00", "Z"),
        "failure_summary": failure_summary(task["task_type"], task["stage"], task["error_code"]),
    }
    conn.execute(notification_deliveries.insert().from_select(
        ["task_id", "channel_id", "payload"],
        select(literal(task["id"]), notification_channels.c.id, literal(json.dumps(payload))).where(
            notification_channels.c.enabled.is_(True),
        ),
    ))


def send_notification(kind, config, payload):
    config = validate_channel(kind, config)
    if kind == "email":
        message = EmailMessage()
        message["From"], message["To"] = config["sender"], config["recipient"]
        message["Subject"] = f"ops-dras {payload['operation']} task #{payload['task_id']}"
        message.set_content(_notification_text(payload))
        with smtplib.SMTP_SSL(
            config["host"], 465, context=ssl.create_default_context(), timeout=DELIVERY_TIMEOUT,
        ) as smtp:
            if config["username"]:
                smtp.login(config["username"], config["password"])
            smtp.send_message(message)
        return

    body = payload if kind == "webhook" else {"text": _notification_text(payload), "mrkdwn": False}
    with requests.Session() as session:
        session.trust_env = False
        with session.post(
            config["url"], json=body, timeout=DELIVERY_TIMEOUT, allow_redirects=False, stream=True,
        ) as response:
            if not 200 <= response.status_code < 300:
                raise DeliveryFailure(f"Destination returned HTTP {response.status_code}")


def _notification_text(payload):
    return (
        f"Task #{payload['task_id']} · {payload['operation']}\n"
        f"Resource: {payload['resource_name']}\n"
        f"Time: {payload['timestamp_utc']}\n"
        f"{payload['failure_summary']}"
    )


def deliver_next(*, now=None, send=send_notification):
    now = now if now is not None else utcnow()
    delivery = notification_deliveries
    with db.db_cursor() as conn:
        if conn.dialect.name != "postgresql":
            return False
        conn.execute(delivery.update().where(
            delivery.c.status == "pending", delivery.c.attempts >= MAX_ATTEMPTS, delivery.c.available_at <= now,
        ).values(status="failed", claim_token=None, last_error="Delivery attempt expired"))
        row = conn.execute(select(
            delivery, notification_channels.c.kind, notification_channels.c.encrypted_config,
            notification_channels.c.enabled,
        ).join(notification_channels).where(
            delivery.c.status == "pending", delivery.c.available_at <= now, delivery.c.attempts < MAX_ATTEMPTS,
        ).order_by(delivery.c.available_at, delivery.c.id).limit(1).with_for_update(
            of=delivery, skip_locked=True,
        )).mappings().first()
        if row is None:
            return False
        token = uuid4().hex
        attempt = row["attempts"] + 1
        conn.execute(delivery.update().where(delivery.c.id == row["id"]).values(
            attempts=attempt, available_at=now + CLAIM_TIMEOUT, claim_token=token,
        ))

    values = {"status": "sent", "sent_at": utcnow(), "last_error": None}
    if not row["enabled"]:
        values = {"status": "cancelled", "last_error": "Channel is disabled"}
    else:
        try:
            cipher = db._credential_cipher(required=True)
            config = json.loads(cipher.decrypt(row["encrypted_config"]))
            send(row["kind"], config, json.loads(row["payload"]))
        except (OSError, ValueError, requests.RequestException, DeliveryFailure) as exc:
            values = {
                "status": "failed" if attempt >= MAX_ATTEMPTS else "pending",
                "available_at": utcnow() + timedelta(seconds=30 * 2 ** (attempt - 1)),
                "last_error": str(exc) if isinstance(exc, DeliveryFailure) else "Delivery could not be completed",
            }
    with db.db_cursor() as conn:
        conn.execute(delivery.update().where(
            delivery.c.id == row["id"], delivery.c.claim_token == token,
        ).values(**values, claim_token=None))
    return True
