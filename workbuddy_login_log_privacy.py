"""Drop sensitive WorkBuddy login records at their originating stdlib loggers."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import unquote

START_PATH = "/admin/workbuddy/login/start"
POLL_PATH = "/admin/workbuddy/login/poll"
_LOGIN_PATHS = (START_PATH, POLL_PATH)

# HTTPX 0.28.1 _client.py and HTTPCore 1.0.9 _async/*.py. Logger
# filters on the parent `httpcore` would not see propagated child records.
_UPSTREAM_NAMES = (
    "httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
    "httpcore.proxy", "httpcore.socks",
)
_in_exchange = ContextVar("workbuddy_login_exchange", default=False)
_prefixed_access_path = ContextVar("workbuddy_login_access_path", default=None)


class _UpstreamFilter(logging.Filter):
    def filter(self, record):
        return record.name not in _UPSTREAM_NAMES or not _in_exchange.get()


_upstream_filter = _UpstreamFilter()


@contextmanager
def private_login_exchange():
    # addFilter is idempotent for the same object. Leave the filters attached
    # so concurrent exchanges can't remove one another's protection.
    for name in _UPSTREAM_NAMES:
        logging.getLogger(name).addFilter(_upstream_filter)
    token = _in_exchange.set(True)
    try:
        yield
    finally:
        _in_exchange.reset(token)


def is_login_path(path: str) -> bool:
    return any(path == endpoint or path.startswith(endpoint + "/") for endpoint in _LOGIN_PATHS)


@contextmanager
def private_login_access(path: str):
    token = _prefixed_access_path.set(path)
    try:
        yield
    finally:
        _prefixed_access_path.reset(token)


class _AccessFilter(logging.Filter):
    def filter(self, record):
        # Uvicorn's HTTP protocols log (client, method, quoted path + query,
        # HTTP version, status). Never format the record or inspect the query.
        if record.name != "uvicorn.access" or not isinstance(record.args, tuple) or len(record.args) != 5:
            return True
        target = record.args[2]
        if not isinstance(target, str):
            return True
        path = unquote(target.partition("?")[0])
        # root_path can be any number of segments, including when Uvicorn
        # rejects a request before the ASGI app can set the context marker.
        segments = path.split("/")
        login_path = any(is_login_path("/" + "/".join(segments[i:])) for i in range(len(segments)))
        return not (login_path or path == _prefixed_access_path.get())


_access_filter = _AccessFilter()


def install_login_access_filter():
    logging.getLogger("uvicorn.access").addFilter(_access_filter)
