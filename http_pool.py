"""Shared outbound httpx.AsyncClient connection pool.

Reuses persistent keep-alive TCP/TLS connections across outbound requests on
the same event loop instead of tearing down and re-handshaking a fresh
httpx.AsyncClient on every upstream call.

Test compatibility:
  When callers pass ``client_cls=httpx.AsyncClient`` and a test monkeypatches
  ``httpx.AsyncClient`` (either globally or on the caller module), ``cls`` will
  not be ``_REAL_ASYNC_CLIENT`` and ``async_client`` falls back directly to
  ``async with cls(...)`` with the exact kwargs existing call sites passed.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import http.cookiejar
import os
import sys
import threading
from typing import Any
import weakref

import httpx

try:
    from httpx._client import AsyncClient as _REAL_ASYNC_CLIENT
except ImportError:  # pragma: no cover - fallback if httpx internals change
    _REAL_ASYNC_CLIENT = httpx.AsyncClient

_POOL_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=60.0,
)

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


class _PoolEntry:
    __slots__ = ("client", "loop_ref", "ctx")

    def __init__(
        self,
        client: httpx.AsyncClient,
        loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop],
        ctx: Any,
    ) -> None:
        self.client = client
        self.loop_ref = loop_ref
        self.ctx = ctx


_pool: dict[tuple[int, bool, tuple[str, ...]], _PoolEntry] = {}
_retired: list[httpx.AsyncClient] = []
_pool_lock = threading.Lock()


def _tls_context(trust_env: bool) -> Any:
    """Resolve the active TLS context dynamically so reloads/stubs take effect."""
    mod = sys.modules.get("tls_context")
    if mod is None:
        import tls_context as mod
    if trust_env:
        return mod.TLS_CONTEXT
    return getattr(mod, "TLS_CONTEXT_NO_ENV", mod.TLS_CONTEXT)


def _proxy_env_key(trust_env: bool) -> tuple[str, ...]:
    if not trust_env:
        return ()
    return tuple(os.environ.get(key, "") for key in _PROXY_ENV_KEYS)


class _TimeoutClientProxy:
    """Thin per-request facade injecting default timeout into a pooled client."""

    __slots__ = ("_client", "_timeout")

    def __init__(self, client: httpx.AsyncClient, timeout: Any) -> None:
        self._client = client
        self._timeout = timeout

    def _with_timeout(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        if "timeout" not in kwargs:
            kwargs["timeout"] = self._timeout
        return kwargs

    @property
    def timeout(self) -> httpx.Timeout:
        if isinstance(self._timeout, httpx.Timeout):
            return self._timeout
        return httpx.Timeout(self._timeout)

    def stream(self, *args: Any, **kwargs: Any):
        return self._client.stream(*args, **self._with_timeout(kwargs))

    def request(self, *args: Any, **kwargs: Any):
        return self._client.request(*args, **self._with_timeout(kwargs))

    def get(self, *args: Any, **kwargs: Any):
        return self._client.get(*args, **self._with_timeout(kwargs))

    def post(self, *args: Any, **kwargs: Any):
        return self._client.post(*args, **self._with_timeout(kwargs))

    def put(self, *args: Any, **kwargs: Any):
        return self._client.put(*args, **self._with_timeout(kwargs))

    def patch(self, *args: Any, **kwargs: Any):
        return self._client.patch(*args, **self._with_timeout(kwargs))

    def delete(self, *args: Any, **kwargs: Any):
        return self._client.delete(*args, **self._with_timeout(kwargs))

    def head(self, *args: Any, **kwargs: Any):
        return self._client.head(*args, **self._with_timeout(kwargs))

    def options(self, *args: Any, **kwargs: Any):
        return self._client.options(*args, **self._with_timeout(kwargs))

    def build_request(self, *args: Any, **kwargs: Any):
        return self._client.build_request(*args, **self._with_timeout(kwargs))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _get_pooled_client(
    loop: asyncio.AbstractEventLoop,
    trust_env: bool,
    ctx: Any,
) -> httpx.AsyncClient:
    key = (id(loop), bool(trust_env), _proxy_env_key(trust_env))
    with _pool_lock:
        entry = _pool.get(key)
        if entry is not None:
            entry_loop = entry.loop_ref()
            if (
                entry_loop is loop
                and not entry_loop.is_closed()
                and not entry.client.is_closed
                and entry.ctx is ctx
            ):
                return entry.client
            _pool.pop(key, None)
            if (
                entry_loop is loop
                and not entry_loop.is_closed()
                and not entry.client.is_closed
            ):
                _retired.append(entry.client)

        stale_keys = [
            k
            for k, v in _pool.items()
            if (el := v.loop_ref()) is None or el.is_closed() or v.client.is_closed
        ]
        for k in stale_keys:
            _pool.pop(k, None)

        # Isolate pooled requests from Set-Cookie bleed across multi-account traffic.
        jar = http.cookiejar.CookieJar(
            policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
        )
        client = _REAL_ASYNC_CLIENT(
            verify=ctx,
            trust_env=trust_env,
            limits=_POOL_LIMITS,
            cookies=jar,
        )
        _pool[key] = _PoolEntry(client, weakref.ref(loop), ctx)
        return client


@asynccontextmanager
async def async_client(
    *,
    timeout: Any = None,
    trust_env: bool = True,
    client_cls: Any = None,
    follow_redirects: bool = False,
    headers: Any = None,
):
    """Yield a pooled httpx client (or direct fallback for mocks/custom options)."""
    cls = client_cls if client_cls is not None else httpx.AsyncClient
    ctx = _tls_context(trust_env)

    if cls is not _REAL_ASYNC_CLIENT or follow_redirects or headers is not None:
        kwargs: dict[str, Any] = {"verify": ctx, "timeout": timeout}
        if not trust_env:
            kwargs["trust_env"] = False
        if follow_redirects:
            kwargs["follow_redirects"] = True
        if headers is not None:
            kwargs["headers"] = headers
        async with cls(**kwargs) as client:
            yield client
        return

    loop = asyncio.get_running_loop()
    client = _get_pooled_client(loop, trust_env, ctx)
    yield _TimeoutClientProxy(client, timeout)


async def close_all() -> None:
    """Close all pooled httpx.AsyncClient instances and clear the pool."""
    with _pool_lock:
        entries = list(_pool.values())
        _pool.clear()
        retired = list(_retired)
        _retired.clear()

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    for entry in entries:
        client = entry.client
        if client.is_closed:
            continue
        entry_loop = entry.loop_ref()
        if (
            entry_loop is not None
            and entry_loop is not current_loop
            and entry_loop.is_running()
        ):
            try:
                fut = asyncio.run_coroutine_threadsafe(client.aclose(), entry_loop)
                await asyncio.wrap_future(fut)
            except Exception:
                pass
            continue
        try:
            await client.aclose()
        except Exception:
            pass

    for client in retired:
        if client.is_closed:
            continue
        try:
            await client.aclose()
        except Exception:
            pass
