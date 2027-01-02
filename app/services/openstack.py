"""
Minimal Keystone + Cinder v3 REST client.

Deliberately avoids the heavyweight python-openstackclient / SDK stack and
talks to the Identity and Block Storage HTTP APIs directly with `requests`,
since the app only needs a handful of calls (auth, list volumes, create
backup, export/import record, restore).
"""
import atexit
from collections import OrderedDict
import hashlib
from http import cookiejar
import json
import logging
import os
import threading
import time
from urllib.parse import urlsplit
from uuid import UUID

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

MAX_POOL_SESSIONS_TOTAL = 24
MAX_IDLE_SESSIONS_PER_KEY = 6
SESSION_IDLE_TTL_SECONDS = 300.0
SESSION_ACQUIRE_TIMEOUT_SECONDS = 5.0
POOL_CONNECTIONS = 4
POOL_MAXSIZE = 8


class _PoolEntry:
    __slots__ = ("key", "session", "last_used", "generation", "retired")

    def __init__(self, key, session, last_used, generation):
        self.key = key
        self.session = session
        self.last_used = last_used
        self.generation = generation
        self.retired = False


class _LeasedResponse:
    """Wrap a streaming Response so its session lease releases strictly when closed."""

    def __init__(self, response, release_fn):
        self._response = response
        self._release_fn = release_fn
        self._released = False

    def close(self):
        try:
            if hasattr(self._response, "close"):
                return self._response.close()
            return None
        finally:
            if not self._released:
                self._released = True
                self._release_fn(evict=True)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._response, name)


_pool_cond = threading.Condition(threading.Lock())
_idle_order = OrderedDict()
_idle_by_key = {}
_in_use_sessions = {}
_creating_sessions = 0
_pool_generation = 0
_pool_metrics = {
    "hits": 0,
    "misses": 0,
    "evictions": 0,
    "expired": 0,
    "closed": 0,
    "exhausted": 0,
    "peak_total": 0,
}


def _reset_pool_after_fork():
    """Discard inherited parent socket references in a forked child without closing parent FDs."""
    global _pool_cond, _creating_sessions, _pool_generation
    _pool_cond = threading.Condition(threading.Lock())
    _idle_order.clear()
    _idle_by_key.clear()
    _in_use_sessions.clear()
    _creating_sessions = 0
    _pool_generation += 1
    for metric in _pool_metrics:
        _pool_metrics[metric] = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_pool_after_fork)


class _RejectAllCookies(cookiejar.CookiePolicy):
    netscape = True
    rfc2965 = False
    hide_cookie2 = False

    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        return False

    def domain_return_ok(self, domain, request):
        return False

    def path_return_ok(self, path, request):
        return False


def _new_isolated_session():
    session = requests.Session()
    # Never inherit ambient proxies, .netrc, or REQUESTS_CA_BUNDLE overrides.
    session.trust_env = False
    session.cookies.set_policy(_RejectAllCookies())
    adapter = HTTPAdapter(
        pool_connections=POOL_CONNECTIONS,
        pool_maxsize=POOL_MAXSIZE,
        max_retries=0,
        pool_block=True,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _ca_stat_signature(verify):
    if not isinstance(verify, str):
        return None
    try:
        st = os.stat(verify)
    except OSError:
        return ("missing",)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _safe_close_session(session):
    try:
        session.close()
    except Exception:  # noqa: BLE001
        pass


def _close_sessions(sessions):
    for session in sessions:
        _safe_close_session(session)


def _remove_idle_entry_locked(entry):
    _idle_order.pop(id(entry.session), None)
    bucket = _idle_by_key.get(entry.key)
    if bucket is not None:
        try:
            bucket.remove(entry)
        except ValueError:
            pass
        if not bucket:
            del _idle_by_key[entry.key]


def _prune_expired_locked(now):
    if SESSION_IDLE_TTL_SECONDS <= 0:
        expired = list(_idle_order.values())
        _idle_order.clear()
        _idle_by_key.clear()
        _pool_metrics["expired"] += len(expired)
        _pool_metrics["closed"] += len(expired)
        return [entry.session for entry in expired]

    to_close = []
    while _idle_order:
        _sid, oldest = next(iter(_idle_order.items()))
        if now - oldest.last_used < SESSION_IDLE_TTL_SECONDS:
            break
        _remove_idle_entry_locked(oldest)
        to_close.append(oldest.session)
    if to_close:
        _pool_metrics["expired"] += len(to_close)
        _pool_metrics["closed"] += len(to_close)
    return to_close


def _total_slots_locked():
    return len(_idle_order) + len(_in_use_sessions) + _creating_sessions


def _record_peak_locked():
    total = _total_slots_locked()
    if total > _pool_metrics["peak_total"]:
        _pool_metrics["peak_total"] = total


def _acquire_session(key, *, deadline=None):
    """Lease an exclusive requests.Session within the atomic total (active + idle) cap."""
    global _creating_sessions
    wait_deadline = deadline if deadline is not None else (time.monotonic() + SESSION_ACQUIRE_TIMEOUT_SECONDS)
    to_close = []
    entry = None
    gen = 0
    exhausted = False

    with _pool_cond:
        while True:
            now = time.monotonic()
            to_close.extend(_prune_expired_locked(now))
            bucket = _idle_by_key.get(key)
            if bucket:
                entry = bucket.pop()
                if not bucket:
                    del _idle_by_key[key]
                _idle_order.pop(id(entry.session), None)
                _in_use_sessions[id(entry.session)] = entry
                _pool_metrics["hits"] += 1
                _record_peak_locked()
                break

            if _total_slots_locked() < MAX_POOL_SESSIONS_TOTAL:
                _creating_sessions += 1
                gen = _pool_generation
                _pool_metrics["misses"] += 1
                _record_peak_locked()
                break

            if _idle_order:
                _sid, old = _idle_order.popitem(last=False)
                old_bucket = _idle_by_key.get(old.key)
                if old_bucket is not None:
                    try:
                        old_bucket.remove(old)
                    except ValueError:
                        pass
                    if not old_bucket:
                        del _idle_by_key[old.key]
                to_close.append(old.session)
                _pool_metrics["evictions"] += 1
                _pool_metrics["closed"] += 1
                _creating_sessions += 1
                gen = _pool_generation
                _pool_metrics["misses"] += 1
                _record_peak_locked()
                break

            remaining = wait_deadline - time.monotonic()
            if remaining <= 0:
                _pool_metrics["exhausted"] += 1
                exhausted = True
                break
            _pool_cond.wait(timeout=remaining)

    if to_close:
        _close_sessions(to_close)

    if entry is not None:
        return entry

    if exhausted:
        raise OpenStackError(
            "Connection pool capacity reached; try again shortly.",
            code="pool_exhausted",
            retryable=True,
        )

    # Create Session/HTTPAdapter outside the lock so TLS setup never blocks other threads.
    try:
        session = _new_isolated_session()
    except BaseException:
        with _pool_cond:
            _creating_sessions -= 1
            _pool_cond.notify_all()
        raise

    now = time.monotonic()
    with _pool_cond:
        _creating_sessions -= 1
        entry = _PoolEntry(key, session, now, gen)
        if _pool_generation != gen:
            entry.retired = True
        _in_use_sessions[id(session)] = entry
        _record_peak_locked()
    return entry


def _release_session(entry, *, evict=False):
    """Return a leased session or close it outside the lock; never blocks waiting for a slot."""
    now = time.monotonic()
    to_close = []
    with _pool_cond:
        _in_use_sessions.pop(id(entry.session), None)
        to_close.extend(_prune_expired_locked(now))
        keep = (
            not evict
            and not entry.retired
            and entry.generation == _pool_generation
            and MAX_IDLE_SESSIONS_PER_KEY > 0
            and MAX_POOL_SESSIONS_TOTAL > 0
        )
        if not keep:
            to_close.append(entry.session)
            _pool_metrics["closed"] += 1
        else:
            bucket = _idle_by_key.get(entry.key)
            while bucket and len(bucket) >= MAX_IDLE_SESSIONS_PER_KEY:
                old = bucket.pop(0)
                _idle_order.pop(id(old.session), None)
                to_close.append(old.session)
                _pool_metrics["evictions"] += 1
                _pool_metrics["closed"] += 1
            while _total_slots_locked() >= MAX_POOL_SESSIONS_TOTAL and _idle_order:
                _sid, old = _idle_order.popitem(last=False)
                old_bucket = _idle_by_key.get(old.key)
                if old_bucket is not None:
                    try:
                        old_bucket.remove(old)
                    except ValueError:
                        pass
                    if not old_bucket:
                        del _idle_by_key[old.key]
                to_close.append(old.session)
                _pool_metrics["evictions"] += 1
                _pool_metrics["closed"] += 1
            if _total_slots_locked() < MAX_POOL_SESSIONS_TOTAL:
                entry.last_used = now
                _idle_by_key.setdefault(entry.key, []).append(entry)
                _idle_order[id(entry.session)] = entry
                _record_peak_locked()
            else:
                to_close.append(entry.session)
                _pool_metrics["closed"] += 1
        _pool_cond.notify_all()

    if to_close:
        _close_sessions(to_close)


def prune_idle_sessions():
    """Close idle pooled sessions past SESSION_IDLE_TTL_SECONDS without touching active leases."""
    now = time.monotonic()
    with _pool_cond:
        to_close = _prune_expired_locked(now)
        if to_close:
            _pool_cond.notify_all()
    if to_close:
        _close_sessions(to_close)
    return len(to_close)


def close_thread_pools():
    """Backwards-compatible hook; sessions use a process-wide lease pool with TTL pruning."""
    return prune_idle_sessions()


def clear_connection_pools():
    """Close all idle sessions immediately and retire active leases to close on release."""
    global _pool_generation
    with _pool_cond:
        _pool_generation += 1
        idle_sessions = [entry.session for entry in _idle_order.values()]
        _idle_order.clear()
        _idle_by_key.clear()
        for entry in _in_use_sessions.values():
            entry.retired = True
        for metric in _pool_metrics:
            _pool_metrics[metric] = 0
        _pool_cond.notify_all()
    if idle_sessions:
        _close_sessions(idle_sessions)


def get_pool_stats():
    """Return non-secret process-wide connection pool metrics."""
    with _pool_cond:
        idle_count = len(_idle_order)
        in_use_count = len(_in_use_sessions)
        creating_count = _creating_sessions
        return {
            "idle_sessions": idle_count,
            "in_use_sessions": in_use_count,
            "creating_sessions": creating_count,
            "active_sessions": idle_count + in_use_count + creating_count,
            "total_sessions": idle_count + in_use_count + creating_count,
            "idle_keys": len(_idle_by_key),
            "max_total": MAX_POOL_SESSIONS_TOTAL,
            "max_idle_per_key": MAX_IDLE_SESSIONS_PER_KEY,
            "idle_ttl_seconds": SESSION_IDLE_TTL_SECONDS,
            "pool_connections": POOL_CONNECTIONS,
            "pool_maxsize": POOL_MAXSIZE,
            "hits": _pool_metrics["hits"],
            "misses": _pool_metrics["misses"],
            "evictions": _pool_metrics["evictions"],
            "expired": _pool_metrics["expired"],
            "closed": _pool_metrics["closed"],
            "exhausted": _pool_metrics["exhausted"],
            "peak_total": _pool_metrics["peak_total"],
        }


atexit.register(clear_connection_pools)


class OpenStackError(Exception):
    def __init__(self, message, code="openstack_error", http_status=None, retryable=False):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.retryable = retryable


def parse_size_gib(obj):
    """Return a positive integer size in GiB from a Cinder object, or None if unknown."""
    if not isinstance(obj, dict):
        return None
    raw = obj.get("size")
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.isdigit():
            parsed = int(stripped)
            return parsed if parsed > 0 else None
    return None


def resolve_ca_bundle(ca_bundle=None):
    """Return a validated CA bundle file path, or None when unset.

    Must point to a trusted admin-controlled path; isfile follows symlinks and
    os.access cannot eliminate TOCTOU races before requests opens the file.
    """
    raw = os.environ.get("REQUESTS_CA_BUNDLE", "") if ca_bundle is None else ca_bundle
    path = str(raw).strip()
    if not path:
        return None
    if not os.path.isfile(path):
        raise OpenStackError(
            f"Configured CA bundle path does not exist or is not a file: {path}",
            code="tls_ca_bundle_invalid",
            retryable=False,
        )
    if not os.access(path, os.R_OK):
        raise OpenStackError(
            f"Configured CA bundle path is not readable: {path}",
            code="tls_ca_bundle_invalid",
            retryable=False,
        )
    return path


def friendly_cluster_error(cluster_name, exc):
    """Return a plain operator-facing summary paired with the raw error detail."""
    code = getattr(exc, "code", "")
    status = getattr(exc, "http_status", None)
    if code == "tls_ca_bundle_invalid":
        summary = f"TLS CA bundle configuration is invalid for {cluster_name}. Check REQUESTS_CA_BUNDLE."
    elif code == "tls_verification_failed":
        summary = (
            f"TLS certificate verification failed for {cluster_name}. "
            "Check the endpoint certificate and REQUESTS_CA_BUNDLE."
        )
    elif code in {"timeout", "keystone_network", "cinder_network"}:
        summary = f"{cluster_name} is not responding. Check the cluster in Clusters or try again."
    elif code == "pool_exhausted":
        summary = f"{cluster_name} is busy right now. Try again shortly."
    elif code == "keystone_auth" and status is not None and 300 <= status < 400:
        summary = (
            f"Keystone redirected the authentication request on {cluster_name} (HTTP {status}). "
            "Replace the Auth URL in Clusters with the final address."
        )
    elif code == "keystone_auth":
        summary = f"Authentication failed on {cluster_name}. Check its credentials in Clusters."
    elif code == "cinder_catalog_missing":
        summary = f"{cluster_name} did not report a Cinder block-storage endpoint."
    elif code == "cinder_redirect":
        status_note = f" (HTTP {status})" if status is not None else ""
        summary = (
            f"{cluster_name} redirected the Cinder request{status_note}. "
            "Check the block-storage endpoint in the service catalog."
        )
    elif code == "cinder_http" and status is not None and (status == 429 or status >= 500):
        summary = f"{cluster_name} returned a temporary Cinder error (HTTP {status}). Try again shortly."
    elif code == "cinder_http" and status is not None:
        summary = f"{cluster_name} rejected the request (HTTP {status})."
    else:
        summary = f"Could not load data from {cluster_name}."
    return summary, str(exc)


def sanitize_scope(raw_scope):
    """Validate and normalize a (cinder_endpoint, project_id) pair without secrets."""
    if not isinstance(raw_scope, (tuple, list)) or len(raw_scope) != 2:
        return None
    endpoint, project_id = raw_scope
    if not isinstance(endpoint, str) or not isinstance(project_id, str):
        return None
    endpoint = endpoint.strip()
    project_id = project_id.strip()
    if not endpoint or not project_id:
        return None
    parsed = urlsplit(endpoint)
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 80 if scheme == "http" else 443
    netloc = host if port is None or port == default_port else f"{host}:{port}"
    path = parsed.path.rstrip("/")
    return (f"{scheme}://{netloc}{path}", project_id)


class OpenStackClient:
    VOLUME_RESTORE_IN_PROGRESS_STATUSES = frozenset({"restoring-backup", "creating"})
    VOLUME_RESTORE_FAILURE_STATUSES = frozenset({"error_restoring", "error", "error_deleting", "deleting"})
    BACKUP_RESTORE_IN_PROGRESS_STATUSES = frozenset({"restoring", "creating"})
    BACKUP_RESTORE_FAILURE_STATUSES = frozenset({"error", "error_deleting"})
    BACKUP_RESTORE_REMOVED_STATUSES = frozenset({"deleting", "deleted"})
    MAX_CONSECUTIVE_401_ERRORS = 5

    def __init__(self, cluster_cfg, timeout=30, deadline=None, retry_on_401=True, auth_timeout=None, ca_bundle=None):
        """cluster_cfg is a dict as returned by db.get_cluster()."""
        self.name = cluster_cfg["name"]
        self.auth_url = cluster_cfg["auth_url"].rstrip("/")
        self.auth_method = cluster_cfg.get("auth_method") or "password"
        self.username = cluster_cfg["username"]
        self.password = cluster_cfg["password"]
        self.app_cred_id = cluster_cfg.get("app_cred_id") or ""
        self.app_cred_secret = cluster_cfg.get("app_cred_secret") or ""
        self.project_name = cluster_cfg["project_name"]
        self.project_id = cluster_cfg["project_id"]
        self.user_domain = cluster_cfg["user_domain"] or "Default"
        self.project_domain = cluster_cfg["project_domain"] or "Default"
        self.region = cluster_cfg["region"] or None
        self.verify_ssl = bool(cluster_cfg["verify_ssl"])
        self._ca_bundle = ca_bundle
        self.timeout = timeout
        self._deadline = deadline
        self._retry_on_401 = retry_on_401
        self._auth_timeout = auth_timeout

        self._token = None
        self._cinder_endpoint = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        """Release transient auth state; sockets remain managed by the bounded thread pool."""
        self._token = None
        self._cinder_endpoint = None

    def _pool_key(self, verify):
        """Digest credential + TLS CA context so distinct tenants/CAs never share sockets."""
        material = [
            self.auth_url,
            self.auth_method,
            self.username,
            self.password,
            self.app_cred_id,
            self.app_cred_secret,
            self.project_name,
            self.project_id,
            self.user_domain,
            self.project_domain,
            self.region or "",
            bool(self.verify_ssl),
            verify if isinstance(verify, str) else bool(verify),
            _ca_stat_signature(verify),
        ]
        encoded = json.dumps(material, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _send_leased(self, method, url, verify, **kwargs):
        # Always force redirects off on every outbound request.
        kwargs["allow_redirects"] = False
        kwargs["verify"] = verify
        pool_key = self._pool_key(verify)
        entry = _acquire_session(pool_key, deadline=self._deadline)
        released = False

        def release_fn(*, evict=False):
            nonlocal released
            if not released:
                released = True
                _release_session(entry, evict=evict)

        try:
            resp = entry.session.request(method, url, **kwargs)
            return resp, release_fn
        except (requests.exceptions.SSLError, requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            release_fn(evict=True)
            raise
        except OSError:
            release_fn(evict=isinstance(verify, str))
            raise
        except BaseException:
            release_fn(evict=True)
            raise

    def _send(self, method, url, verify, **kwargs):
        resp, release_fn = self._send_leased(method, url, verify, **kwargs)
        release_fn(evict=False)
        return resp

    def _resolve_verify(self):
        if not self.verify_ssl:
            return False
        ca_bundle = resolve_ca_bundle(self._ca_bundle)
        return ca_bundle if ca_bundle is not None else True

    def _effective_timeout(self, cap=None):
        if self._deadline is None:
            if cap is None:
                return self.timeout
            connect_timeout = min(cap * 0.4, 2.0)
            read_timeout = max(cap - connect_timeout, 0.001)
            return (connect_timeout, read_timeout)
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise OpenStackError(
                f"[{self.name}] timed out after {self.timeout}s",
                code="timeout",
                retryable=True,
            )
        budget = min(remaining, cap) if cap is not None else remaining
        connect_timeout = min(budget * 0.4, 2.0)
        read_timeout = max(budget - connect_timeout, 0.001)
        return (connect_timeout, read_timeout)

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------
    def _build_auth_payload(self):
        if self.auth_method == "application_credential":
            # Application credentials are pre-scoped to a single project on
            # creation, so a "scope" block must NOT be sent alongside them
            # (Keystone rejects the request if it is).
            return {
                "auth": {
                    "identity": {
                        "methods": ["application_credential"],
                        "application_credential": {
                            "id": self.app_cred_id,
                            "secret": self.app_cred_secret,
                        },
                    }
                }
            }

        if self.project_id:
            project_scope = {"id": self.project_id}
        else:
            project_scope = {"name": self.project_name, "domain": {"name": self.project_domain}}

        return {
            "auth": {
                "identity": {
                    "methods": ["password"],
                    "password": {
                        "user": {
                            "name": self.username,
                            "domain": {"name": self.user_domain},
                            "password": self.password,
                        }
                    },
                },
                "scope": {"project": project_scope},
            }
        }

    def authenticate(self):
        """Fetch a scoped Keystone token and locate the volumev3 endpoint."""
        url = f"{self.auth_url}/auth/tokens"
        timeout = self._effective_timeout(cap=self._auth_timeout)
        verify = self._resolve_verify()
        try:
            resp = self._send(
                "POST",
                url,
                verify=verify,
                json=self._build_auth_payload(),
                timeout=timeout,
            )
        except requests.exceptions.SSLError:
            raise OpenStackError(
                "TLS verification failed for Keystone",
                code="tls_verification_failed", retryable=False,
            ) from None
        except requests.RequestException:
            raise OpenStackError(
                "Unable to reach Keystone",
                code="keystone_network", retryable=True,
            ) from None
        except OSError:
            if isinstance(verify, str):
                raise OpenStackError(
                    "Unable to read the configured CA bundle",
                    code="tls_ca_bundle_invalid", retryable=False,
                ) from None
            raise OpenStackError(
                "Unable to reach Keystone",
                code="keystone_network", retryable=False,
            ) from None

        try:
            if 300 <= resp.status_code < 400:
                raise OpenStackError(
                    f"Keystone redirected the authentication request (HTTP {resp.status_code}). "
                    "Replace the Auth URL in Clusters with the final address.",
                    code="keystone_auth", http_status=resp.status_code,
                    retryable=False,
                )
            if resp.status_code != 201:
                raise OpenStackError(
                    f"Keystone authentication failed (HTTP {resp.status_code})",
                    code="keystone_auth", http_status=resp.status_code,
                    retryable=resp.status_code == 429 or resp.status_code >= 500,
                )

            token = resp.headers.get("X-Subject-Token")
            payload = self._json(resp, url)
        finally:
            if hasattr(resp, "close"):
                resp.close()
        if not isinstance(payload, dict) or not isinstance(payload.get("token"), dict):
            raise OpenStackError(
                "Keystone authentication response is missing the token payload",
                code="invalid_json",
            )
        token_data = payload["token"]
        catalog = token_data.get("catalog", [])
        cinder_endpoint = self._pick_endpoint(catalog)
        if not cinder_endpoint:
            raise OpenStackError(
                f"[{self.name}] no volumev3/block-storage endpoint found in catalog",
                code="cinder_catalog_missing",
            )

        self._token = token
        self._token_data = token_data
        self._cinder_endpoint = cinder_endpoint

        if not self.project_id:
            # Application credentials (and some password setups) are
            # implicitly scoped; pick up the resulting project id from the
            # token itself instead of requiring it to be typed in Settings.
            self.project_id = (token_data.get("project") or {}).get("id", "")

        return self._token

    def inspect_connection(self):
        """
        Perform a comprehensive connection handshake, measure latency, and inspect
        Keystone credentials and Cinder endpoint capabilities.
        """
        t0 = time.perf_counter()
        self.authenticate()
        keystone_ms = max(1, round((time.perf_counter() - t0) * 1000))

        # Probe Cinder endpoint to verify block-storage service connectivity
        cinder_t0 = time.perf_counter()
        self._request("GET", "/volumes?limit=1")
        cinder_ms = max(1, round((time.perf_counter() - cinder_t0) * 1000))

        total_latency_ms = keystone_ms + cinder_ms

        catalog_services = []
        token_info = getattr(self, "_token_data", {})
        if token_info:
            for s in token_info.get("catalog", []):
                stype = s.get("type")
                if stype and stype not in catalog_services:
                    catalog_services.append(stype)

        project_info = token_info.get("project") or {}
        user_info = token_info.get("user") or {}

        return {
            "ok": True,
            "latency_ms": total_latency_ms,
            "keystone_latency_ms": keystone_ms,
            "cinder_latency_ms": cinder_ms,
            "project_id": project_info.get("id") or self.project_id,
            "project_name": project_info.get("name") or self.project_name or "-",
            "user_name": user_info.get("name") or self.username or "-",
            "cinder_endpoint": self._cinder_endpoint,
            "region": self.region or "Default",
            "auth_method": self.auth_method,
            "expires_at": token_info.get("expires_at", "-"),
            "catalog_services": catalog_services,
        }

    def _pick_endpoint(self, catalog):
        # Preference order matters: some clusters keep a stale/legacy
        # "volumev3" catalog entry around alongside the canonical
        # "block-storage" one (e.g. after an upgrade), sometimes pointing at
        # an endpoint that's no longer wired up correctly. keystoneauth1
        # (used by Horizon/Skyline/the openstack CLI) always resolves the
        # volume service via "block-storage" first, falling back to the
        # older aliases — mirror that instead of taking whichever entry
        # happens to appear first in the catalog's JSON order.
        for wanted_type in ("block-storage", "volumev3", "volumev2", "volume"):
            for service in catalog:
                if service.get("type") != wanted_type:
                    continue
                endpoints = service.get("endpoints", [])
                candidates = [e for e in endpoints if e.get("interface") == "public"]
                if self.region:
                    region_matches = [e for e in candidates if e.get("region") == self.region]
                    if region_matches:
                        candidates = region_matches
                if candidates:
                    return candidates[0]["url"].rstrip("/")
        return None

    def _base_url(self):
        """Cinder endpoint scoped with the project id in the path."""
        if not self._cinder_endpoint:
            self.authenticate()
        endpoint = self._cinder_endpoint
        project_id = self.project_id
        if project_id and not endpoint.endswith(project_id):
            endpoint = f"{endpoint}/{project_id}"
        return endpoint

    def _headers(self):
        if not self._token:
            self.authenticate()
        return {"X-Auth-Token": self._token, "Content-Type": "application/json"}

    def _json(self, resp, _url):
        try:
            return resp.json()
        except ValueError:
            raise OpenStackError(
                "OpenStack returned an invalid JSON response",
                code="invalid_json",
            ) from None

    def _request(self, method, path, retry_on_401=None, reject_redirects=True, **kwargs):
        if retry_on_401 is None:
            retry_on_401 = self._retry_on_401
        # Never forward X-Auth-Token or mutating bodies to redirect targets.
        kwargs.pop("allow_redirects", None)
        url = f"{self._base_url()}{path}"
        headers = self._headers()
        timeout = self._effective_timeout()
        verify = self._resolve_verify()
        is_stream = bool(kwargs.get("stream", False))
        try:
            resp, release_fn = self._send_leased(
                method, url, verify=verify, headers=headers, timeout=timeout, **kwargs,
            )
        except OpenStackError:
            raise
        except requests.exceptions.SSLError:
            raise OpenStackError(
                "TLS verification failed for Cinder",
                code="tls_verification_failed", retryable=False,
            ) from None
        except requests.RequestException:
            raise OpenStackError(
                "Unable to reach Cinder",
                code="cinder_network", retryable=True,
            ) from None
        except OSError:
            if isinstance(verify, str):
                raise OpenStackError(
                    "Unable to read the configured CA bundle",
                    code="tls_ca_bundle_invalid", retryable=False,
                ) from None
            raise OpenStackError(
                "Unable to reach Cinder",
                code="cinder_network", retryable=False,
            ) from None

        if resp.status_code == 401 and retry_on_401:
            try:
                if hasattr(resp, "close"):
                    resp.close()
            finally:
                release_fn(evict=is_stream)
            self._token = None
            self._cinder_endpoint = None
            return self._request(
                method, path, retry_on_401=False, reject_redirects=reject_redirects, **kwargs,
            )
        if reject_redirects and 300 <= resp.status_code < 400:
            try:
                if hasattr(resp, "close"):
                    resp.close()
            finally:
                release_fn(evict=is_stream)
            raise OpenStackError(
                f"Cinder redirected the request (HTTP {resp.status_code}). "
                "Check the block-storage endpoint in the service catalog.",
                code="cinder_redirect", http_status=resp.status_code,
                retryable=False,
            )
        if resp.status_code >= 400:
            try:
                if hasattr(resp, "close"):
                    resp.close()
            finally:
                release_fn(evict=is_stream)
            raise OpenStackError(
                f"Cinder rejected the request (HTTP {resp.status_code})",
                code="cinder_http", http_status=resp.status_code,
                retryable=resp.status_code == 429 or resp.status_code >= 500,
            )
        if is_stream:
            return _LeasedResponse(resp, release_fn)
        release_fn(evict=False)
        return resp

    # ------------------------------------------------------------------
    # Cinder operations
    # ------------------------------------------------------------------
    def list_volumes(self):
        resp = self._request("GET", "/volumes/detail")
        return self._json(resp, resp.url).get("volumes", [])

    def get_volume(self, volume_id):
        resp = self._request("GET", f"/volumes/{volume_id}")
        payload = self._json(resp, resp.url)
        volume = payload.get("volume") if isinstance(payload, dict) else None
        if not isinstance(volume, dict):
            raise OpenStackError(
                "OpenStack returned an invalid volume response",
                code="invalid_json",
            )
        return volume

    def get_backup(self, backup_id):
        resp = self._request("GET", f"/backups/{backup_id}")
        payload = self._json(resp, resp.url)
        backup = payload.get("backup") if isinstance(payload, dict) else None
        if not isinstance(backup, dict):
            raise OpenStackError(
                "OpenStack returned an invalid backup response",
                code="invalid_json",
            )
        return backup

    def delete_backup(self, backup_id):
        # Read response headers only; retrying a destructive request can hide its outcome.
        previous_deadline = self._deadline
        deadline = time.monotonic() + 5
        self._deadline = min(previous_deadline, deadline) if previous_deadline is not None else deadline
        try:
            with self._request(
                "DELETE", f"/backups/{UUID(backup_id)}",
                reject_redirects=False, retry_on_401=False, stream=True,
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise OpenStackError("Cinder deletion result is unknown", code="retention_delete_unknown")
        finally:
            self._deadline = previous_deadline

    def get_scope(self):
        """Return the normalized (cinder_endpoint, project_id) scope without secrets."""
        endpoint = self._cinder_endpoint if isinstance(self._cinder_endpoint, str) else ""
        project_id = self.project_id if isinstance(self.project_id, str) else ""
        normalized = sanitize_scope((endpoint, project_id))
        return normalized if normalized is not None else ("", "")

    def list_backups(self, volume_id=None):
        params = {"volume_id": volume_id} if volume_id else None
        resp = self._request("GET", "/backups/detail", params=params)
        return self._json(resp, resp.url).get("backups", [])

    def list_backups_strict(self, volume_id):
        """Return a verified, non-paginated backup list for one volume."""
        params = {"volume_id": volume_id}
        resp = self._request("GET", "/backups/detail", params=params)
        payload = self._json(resp, resp.url)
        if not isinstance(payload, dict) or not isinstance(payload.get("backups"), list):
            raise OpenStackError("OpenStack returned an invalid backup list", code="invalid_inventory")
        for link_key in ("backups_links", "backup_links"):
            if link_key not in payload:
                continue
            links = payload[link_key]
            if not isinstance(links, list):
                raise OpenStackError("OpenStack backup inventory metadata is invalid", code="incomplete_inventory")
            for link in links:
                if not isinstance(link, dict):
                    raise OpenStackError("OpenStack backup inventory metadata is invalid", code="incomplete_inventory")
                rel = link.get("rel")
                if not isinstance(rel, str) or not rel.strip():
                    raise OpenStackError("OpenStack backup inventory metadata is invalid", code="incomplete_inventory")
                if rel.strip().lower() == "next":
                    raise OpenStackError("OpenStack backup inventory is incomplete", code="incomplete_inventory")
        backups = payload["backups"]
        if "count" in payload:
            count = payload["count"]
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise OpenStackError("OpenStack backup inventory count is invalid", code="incomplete_inventory")
            if count > len(backups):
                raise OpenStackError("OpenStack backup inventory is incomplete", code="incomplete_inventory")
        for item in backups:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("id"), str)
                or not item["id"].strip()
                or item.get("volume_id") != volume_id
            ):
                raise OpenStackError("OpenStack returned an invalid backup entry", code="invalid_inventory")
        return backups

    def create_backup(self, volume_id, name=None, description=None, force=True, incremental=False):
        body = {
            "backup": {
                "volume_id": volume_id,
                "name": name or f"ops-dras-{volume_id[:8]}-{int(time.time())}",
                "description": description or "Created by ops-dras",
                "force": force,
                "incremental": incremental,
            }
        }
        resp = self._request("POST", "/backups", json=body)
        return self._json(resp, resp.url).get("backup", {})

    def wait_for_backup_status(self, backup_id, target_statuses=("available",),
                                fail_statuses=("error", "error_deleting"),
                                interval=5, timeout=1800):
        elapsed = 0
        while elapsed < timeout:
            backup = self.get_backup(backup_id)
            status = backup.get("status")
            if status in target_statuses:
                return backup
            if status in fail_statuses:
                raise OpenStackError(
                    f"[{self.name}] backup {backup_id} entered failure status '{status}'"
                )
            time.sleep(interval)
            elapsed += interval
        raise OpenStackError(
            f"Timed out waiting for backup {backup_id} to complete",
            code="backup_timeout",
        )

    def export_record(self, backup_id):
        resp = self._request("GET", f"/backups/{backup_id}/export_record")
        return self._json(resp, resp.url).get("backup-record", {})

    def import_record(self, backup_service, backup_url):
        body = {
            "backup-record": {
                "backup_service": backup_service,
                "backup_url": backup_url,
            }
        }
        resp = self._request("POST", "/backups/import_record", json=body)
        return self._json(resp, resp.url).get("backup", {})

    def restore_backup(self, backup_id, volume_id=None, name=None):
        body = {"restore": {}}
        if volume_id:
            body["restore"]["volume_id"] = volume_id
        if name:
            body["restore"]["name"] = name
        resp = self._request(
            "POST", f"/backups/{backup_id}/restore",
            json=body, reject_redirects=False, retry_on_401=False,
        )
        if resp.status_code != 202:
            raise OpenStackError(
                f"[{self.name}] Cinder returned unexpected HTTP {resp.status_code} for restore",
                code="restore_submission_unknown",
            )
        return self._json(resp, resp.url).get("restore", {})

    def wait_for_restore_status(
        self,
        volume_id,
        backup_id=None,
        interval=5,
        timeout=7200,
        confirm_available_polls=2,
        on_poll=None,
        on_transient_error=None,
        max_error_backoff=60,
        max_consecutive_401=MAX_CONSECUTIVE_401_ERRORS,
    ):
        """Poll destination volume and backup until restore completes or fails."""
        effective_interval = max(interval, 0.1) if interval > 0 else 1
        backoff_cap = max(effective_interval, max_error_backoff)
        deadline = time.monotonic() + max(0, timeout)
        saw_in_progress = False
        consecutive_available = 0
        required_confirmations = max(1, confirm_available_polls)
        consecutive_errors = 0
        consecutive_401 = 0
        max_401 = max(1, max_consecutive_401)
        last_error = None

        def _is_retryable_poll_error(exc):
            return exc.retryable or exc.http_status == 401 or exc.code in {"invalid_json", "cinder_catalog_missing"}

        def _handle_transient_error(exc):
            nonlocal consecutive_errors, consecutive_401, last_error
            consecutive_errors += 1
            last_error = exc
            if exc.http_status == 401 or exc.code in {"invalid_json", "cinder_catalog_missing"}:
                self._token = None
                self._cinder_endpoint = None
            if exc.http_status == 401:
                consecutive_401 += 1
                if consecutive_401 >= max_401:
                    raise OpenStackError(
                        f"[{self.name}] stopped monitoring restore of volume {volume_id} after "
                        f"{consecutive_401} consecutive 401 authentication errors (last error: {exc}). "
                        "Restore request was already accepted; check the destination volume and restore result "
                        "in OpenStack.",
                        code="restore_auth_failed",
                    ) from exc
            if on_transient_error is not None:
                on_transient_error(exc, consecutive_errors)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OpenStackError(
                    f"[{self.name}] timed out waiting for restore of volume {volume_id} "
                    f"after repeated temporary API errors (last error: {last_error}). "
                    "Restore request was already accepted; the restore may still be running in OpenStack. "
                    "Check the destination volume and restore result in OpenStack.",
                    code="restore_timeout",
                ) from last_error
            delay = min(effective_interval * (2 ** min(consecutive_errors - 1, 6)), backoff_cap)
            time.sleep(min(delay, remaining))

        # Cinder writes volume=available before backup=available on completion.
        # Consecutive available polls guard against stale reads when no in-progress state was seen.
        while True:
            try:
                volume = self.get_volume(volume_id)
            except OpenStackError as exc:
                if not _is_retryable_poll_error(exc):
                    raise
                _handle_transient_error(exc)
                continue

            volume_status = volume.get("status")
            if volume_status in self.VOLUME_RESTORE_FAILURE_STATUSES or (
                isinstance(volume_status, str) and volume_status.startswith("error")
            ):
                raise OpenStackError(
                    f"[{self.name}] destination volume {volume_id} entered failure status '{volume_status}'",
                    code="restore_failed",
                )

            if backup_id:
                try:
                    backup = self.get_backup(backup_id)
                except OpenStackError as exc:
                    if _is_retryable_poll_error(exc):
                        _handle_transient_error(exc)
                        continue
                    if exc.http_status == 404 and volume_status == "available":
                        raise OpenStackError(
                            f"[{self.name}] destination volume {volume_id} is 'available', "
                            f"but backup {backup_id} returned 404; restore request was already accepted, "
                            "so completion could not be verified. Check the destination volume and restore result "
                            "in OpenStack.",
                            code="restore_backup_missing",
                        ) from exc
                    raise
            else:
                backup = None

            consecutive_errors = 0
            consecutive_401 = 0
            last_error = None

            backup_status = backup.get("status") if backup is not None else None
            if backup_status is not None and (
                backup_status in self.BACKUP_RESTORE_FAILURE_STATUSES
                or (isinstance(backup_status, str) and backup_status.startswith("error"))
            ):
                raise OpenStackError(
                    f"[{self.name}] backup {backup_id} entered failure status '{backup_status}' during restore",
                    code="restore_failed",
                )
            if backup_status in self.BACKUP_RESTORE_REMOVED_STATUSES:
                raise OpenStackError(
                    f"[{self.name}] destination volume {volume_id} is '{volume_status}', "
                    f"but backup {backup_id} is '{backup_status}'; restore request was already accepted, "
                    "so completion could not be verified. Check the destination volume and restore result "
                    "in OpenStack.",
                    code="restore_backup_missing",
                )

            backup_note = f" (backup status: '{backup_status}')" if backup_status is not None else ""
            if volume_status == "in-use":
                raise OpenStackError(
                    f"[{self.name}] destination volume {volume_id} is currently 'in-use'{backup_note}; "
                    "restore completion could not be verified because the volume may already have been "
                    "restored and attached in OpenStack. Check the destination volume and restore result in OpenStack.",
                    code="restore_volume_in_use",
                )

            volume_in_progress = volume_status in self.VOLUME_RESTORE_IN_PROGRESS_STATUSES
            backup_in_progress = backup_status in self.BACKUP_RESTORE_IN_PROGRESS_STATUSES
            if volume_in_progress or backup_in_progress:
                saw_in_progress = True
                consecutive_available = 0
            elif volume_status == "available" and (backup_status is None or backup_status == "available"):
                if saw_in_progress:
                    return volume
                consecutive_available += 1
                if consecutive_available >= required_confirmations:
                    return volume
            else:
                raise OpenStackError(
                    f"[{self.name}] destination volume {volume_id} is in status '{volume_status}'{backup_note}; "
                    "restore completion could not be verified automatically. "
                    "Check the destination volume and restore result in OpenStack.",
                    code="restore_status_ambiguous",
                )

            if on_poll is not None:
                on_poll(volume, backup)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OpenStackError(
                    f"[{self.name}] timed out waiting for restore of volume {volume_id} "
                    f"(last status: volume='{volume_status}', backup='{backup_status}'). "
                    "Restore request was already accepted; the restore may still be running in OpenStack. "
                    "Check the destination volume status in OpenStack.",
                    code="restore_timeout",
                )
            time.sleep(min(effective_interval, remaining))
