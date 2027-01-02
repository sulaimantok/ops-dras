"""Filter legacy error text and build summaries for outbound notifications."""
import re

_TRACE = re.compile(r"(?im)\b(?:traceback\s*\(|stack\s*trace\b)|^\s*(?:file\s+[\"']|during handling of)")
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>\"']+")
_SECRET = re.compile(
    r"""(?ix)
    \b(?:[\w-]*password|[\w-]*token|[\w-]*secret|[\w-]*fernet[\w-]*|authorization|
        api[_-]?key|cluster_credentials_key)
    ["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|(?:bearer\s+|basic\s+)?[^\s,;<>}]+)
    |\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+
    |(?<![\w-])[A-Za-z0-9_-]{43,}={0,2}(?![\w-])
    """
)
_LEGACY_REMOTE = re.compile(
    r"(?i)(?:Keystone auth failed \(\d+\) at |\s-> \d{3}:|expected JSON from |"
    r"failed to reach Keystone at |TLS verification failed for .*?https?://|"
    r"https?://\S+ failed:|failed to read CA bundle |unexpected error:)"
)


def redact_error(value):
    if value is None:
        return None
    value = str(value)
    if _LEGACY_REMOTE.search(value):
        return "OpenStack request failed. Check the cluster and try again."
    trace = _TRACE.search(value)
    if trace:
        value = value[:trace.start()].rstrip()
    value = _URL.sub("[redacted URL]", value)
    value = _SECRET.sub("[redacted]", value)
    return value or "Error details redacted."


def failure_summary(task_type, stage, code):
    if stage == "unverified":
        return "Restore completion could not be verified. Check the destination in OpenStack."
    summaries = {
        "keystone_auth": "OpenStack authentication failed.",
        "keystone_network": "Could not contact Keystone.",
        "cinder_network": "Could not contact Cinder.",
        "cinder_http": "Cinder rejected the request.",
        "cinder_redirect": "Cinder redirected the request. Check the block-storage endpoint in the service catalog.",
        "cluster_missing": "The configured cluster is unavailable.",
        "backup_timeout": "The backup did not complete before the monitoring deadline.",
        "restore_failed": "Cinder reported a restore failure.",
        "incremental_parent_missing": "No available parent backup was found.",
        "tls_verification_failed": "OpenStack TLS verification failed.",
    }
    return summaries.get(code, "Backup failed." if task_type == "backup" else "Restore failed.")


def safe_error_code(code):
    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
        return code
    return "unknown_error"
