"""HTTP for every source, with one timeout, bounded retries and one kind of failure."""

import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import TimeoutError as Urllib3Timeout
from urllib3.util.retry import Retry

from . import __version__

logger = logging.getLogger("remotesearch")

REQUEST_TIMEOUT = 10  # seconds, so one stuck API can't hang the poll loop
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
REPO_URL = "https://github.com/SomethingObvious/remote-search-sms"
# Wikimedia's User-Agent policy asks for this shape, with a way to reach whoever runs
# it in the brackets, and it may block a script that sends the requests default.
USER_AGENT = f"RemoteSearch/{__version__} ({REPO_URL}) python-requests/{requests.__version__}"


class SourceError(Exception):
    """A source couldn't be reached, or sent back something that can't be read."""

    def __init__(self, name: str, why: str) -> None:
        super().__init__(f"{name}: {why}")
        self.name = name
        self.why = why


_local = threading.local()


def session() -> requests.Session:
    """One pooled session per thread, retrying 429 and 5xx twice."""
    sess: requests.Session | None = getattr(_local, "session", None)
    if sess is not None:
        return sess
    sess = requests.Session()
    # Retry-After is ignored because urllib3 will sleep up to 6 hours on it, and every
    # reply after that would wait behind the one rate-limited API.
    retry = Retry(
        total=2,
        backoff_factor=0.3,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        respect_retry_after_header=False,
        raise_on_status=False,  # the last 429 or 503 comes back, so the reply can name it
    )
    adapter = HTTPAdapter(max_retries=retry)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    sess.headers["User-Agent"] = USER_AGENT
    _local.session = sess
    return sess


def safe_url(url: str) -> str:
    """Strip credentials and query strings from ``url`` before logging it."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc or parts.netloc, parts.path, "", ""))


_last_call: dict[str, float] = {}
_host_locks: dict[str, threading.Lock] = {}
_spacing = threading.Lock()


def space_out(host: str, gap: float) -> None:
    """Wait until ``gap`` seconds have passed since the last call to ``host``."""
    with _spacing:
        lock = _host_locks.setdefault(host, threading.Lock())
    with lock:
        wait = _last_call.get(host, float("-inf")) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call[host] = time.monotonic()


_ttl_cache: dict[tuple[Any, ...], tuple[float, Any]] = {}
_ttl_lock = threading.Lock()


def clear_ttl_cache() -> None:
    with _ttl_lock:
        _ttl_cache.clear()


def cached_json(url: str, name: str, *, ttl: float, **kwargs: Any) -> Any:
    """GET and parse JSON, reusing the parsed value for ``ttl`` seconds."""
    params = tuple(sorted((kwargs.get("params") or {}).items()))
    key = (url, params)
    with _ttl_lock:
        hit = _ttl_cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
    data = get_json(url, name, **kwargs)
    if data is not None:
        with _ttl_lock:
            if len(_ttl_cache) >= 64:
                now_m = time.monotonic()
                for k in [k for k, (exp, _) in _ttl_cache.items() if exp <= now_m]:
                    _ttl_cache.pop(k, None)
            _ttl_cache[key] = (time.monotonic() + ttl, data)
    return data


def fetch(
    url: str,
    name: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    gap: float = 0,
) -> requests.Response | None:
    """GET ``url``, returning None on a 404 and raising SourceError on any other failure.

    A 404 is how the dictionary and currency APIs say they don't know the word, so it
    means "no answer" and not "down". ``gap`` spaces out calls to hosts whose usage
    policy asks for it, like Nominatim's one request a second.
    """
    if gap:
        space_out(urlsplit(url).netloc, gap)
    try:
        resp = session().get(url, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("Couldn't reach %s (%s)", safe_url(url), type(exc).__name__)
        # Once the retries run out, a timeout arrives wrapped in a ConnectionError.
        reason = getattr(exc.args[0], "reason", None) if exc.args else None
        timed_out = isinstance(exc, requests.Timeout) or isinstance(reason, Urllib3Timeout)
        raise SourceError(name, "it timed out" if timed_out else "couldn't connect") from None
    if resp.status_code == 404:
        return None
    if resp.status_code == 429:
        raise SourceError(name, "it's limiting requests")
    if not resp.ok:
        logger.warning("%s answered %s for %s", name, resp.status_code, safe_url(url))
        raise SourceError(name, f"it answered with error {resp.status_code}")
    if len(resp.content) > MAX_RESPONSE_BYTES:
        raise SourceError(name, "its reply was too large")
    return resp


def get_json(url: str, name: str, **kwargs: Any) -> Any:
    """GET and parse JSON, with None for a 404. See fetch() for the rest."""
    resp = fetch(url, name, **kwargs)
    if resp is None:
        return None
    try:
        return resp.json()
    except ValueError:
        raise SourceError(name, "its reply wasn't readable") from None


def get_text(url: str, name: str, **kwargs: Any) -> str | None:
    resp = fetch(url, name, **kwargs)
    return None if resp is None else resp.text


def now() -> datetime:
    """The time in UTC, which tests pin so recorded forecasts and alerts stay current."""
    return datetime.now(UTC)
