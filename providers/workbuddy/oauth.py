"""WorkBuddy browser login via the official CLI device-authorization flow.

The panel asks the upstream for an auth URL, the operator signs in in a browser,
then we poll until tokens arrive and store them in the encrypted account table.
"""

from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

import httpx

from tls_context import TLS_CONTEXT

import auth_manager
import fingerprint
import workbuddy_login_diagnostics as diagnostics
from workbuddy_login_log_privacy import private_login_exchange
from workbuddy_login_diagnostics import Disposition, Phase, Result, WriteResult

LOGIN_TTL_SEC = 600
MAX_SESSIONS = 32
_STATE_RE = re.compile(r"^[A-Za-z0-9._-]{8,256}$")
_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_AUTH_HOSTS = {"tencent.com", "codebuddy.cn", "workbuddy.ai", "qq.com", "qcloud.com"}
_AUTH_SUFFIXES = (".tencent.com", ".codebuddy.cn", ".workbuddy.ai", ".qq.com", ".qcloud.com")

_CN_ORIGIN = "https://www.codebuddy.cn"
_GLOBAL_BASE = "https://www.workbuddy.ai"
_GLOBAL_ORIGIN = "https://www.workbuddy.ai"
_GLOBAL_DOMAIN = "www.workbuddy.ai"

_lock = threading.Lock()
_sessions: dict[str, dict] = {}


def _new_trace_id() -> str | None:
    try:
        return diagnostics.new_id()
    except Exception:
        return None


def _timer() -> float | None:
    try:
        return diagnostics.start_timer()
    except Exception:
        return None


class LoginTrace:
    """Fixed outcomes only; the route supplies the final HTTP status."""

    def __init__(self, phase: Phase):
        self.phase = phase
        self.started = _timer()
        self.result = Result.INTERNAL_ERROR
        self.disposition = Disposition.TERMINAL
        self.trace_id: str | None = _new_trace_id() if phase is Phase.START else None

    def outcome(self, result: Result, disposition: Disposition = Disposition.TERMINAL) -> None:
        self.result = result
        self.disposition = disposition

    def emit(self, phase: Phase, result: Result, disposition: Disposition, started, **fields) -> None:
        try:
            diagnostics.emit(self.trace_id, phase, result, disposition, started, **fields)
        except Exception:
            pass

    def finish(self, status: int | None = None) -> None:
        if self.trace_id is None:
            self.trace_id = _new_trace_id()
        self.emit(self.phase, self.result, self.disposition, self.started, http_status=status)


_login_trace: ContextVar[LoginTrace | None] = ContextVar("workbuddy_login_trace", default=None)


@contextmanager
def login_trace(phase: Phase):
    trace = LoginTrace(phase)
    token = _login_trace.set(trace)
    try:
        yield trace
    finally:
        _login_trace.reset(token)


def reject_login_request() -> None:
    trace = _login_trace.get()
    if trace is not None:
        trace.outcome(Result.REQUEST_REJECTED)


def _branch(phase: Phase, result: Result, started, *, disposition=Disposition.TERMINAL,
            summary=None, **fields) -> None:
    trace = _login_trace.get()
    if trace is not None:
        trace.emit(phase, result, disposition, started, **fields)
        if summary is not None:
            trace.outcome(summary, disposition)


def reset_sessions() -> None:
    with _lock:
        _sessions.clear()


def _purge_locked(now: float | None = None) -> None:
    moment = time.time() if now is None else now
    dead = [key for key, item in _sessions.items() if moment - float(item.get("created") or 0) > LOGIN_TTL_SEC]
    for key in dead:
        _sessions.pop(key, None)
    if len(_sessions) <= MAX_SESSIONS:
        return
    oldest = sorted(_sessions, key=lambda key: float(_sessions[key].get("created") or 0))
    for key in oldest[: len(_sessions) - MAX_SESSIONS]:
        _sessions.pop(key, None)


def _realm(value: str) -> str:
    return "global" if str(value or "").strip().lower() == "global" else "cn"


def _endpoints(realm: str) -> tuple[str, str, str, str, str]:
    if realm == "global":
        base = _GLOBAL_BASE
        origin = _GLOBAL_ORIGIN
        domain = _GLOBAL_DOMAIN
    else:
        base = auth_manager.backend_url()
        origin = _CN_ORIGIN
        domain = "www.codebuddy.cn"
    return (
        f"{base}/v2/plugin/auth/state?platform=CLI",
        f"{base}/v2/plugin/auth/token?state=",
        f"{base}/v2/plugin/login/account?state=",
        origin,
        domain,
    )


def accepted_auth_url(url: str) -> str:
    parsed = urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    allowed = host in _AUTH_HOSTS or host.endswith(_AUTH_SUFFIXES)
    if parsed.scheme != "https" or not host or not allowed:
        raise ValueError(f"upstream auth URL host was rejected: {host or 'empty'}")
    return parsed.geturl()


def _public_message(payload: dict | None, fallback: str) -> str:
    if not isinstance(payload, dict):
        return fallback
    text = str(payload.get("msg") or payload.get("message") or "").strip()
    lowered = text.lower()
    if not text or "accesstoken" in lowered or "refreshtoken" in lowered or "bearer " in lowered:
        return fallback
    return text[:180]


def _loads(response: httpx.Response) -> dict | None:
    raw = response.content[:1_000_000]
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _data_of(payload: dict | None) -> dict:
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload


async def _exchange(method: str, url: str, origin: str, bearer: str = "", *,
                    phase: Phase, started: float | None) -> tuple[int, dict | None]:
    status = None
    try:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": origin,
            "Referer": origin.rstrip("/") + "/",
            "User-Agent": fingerprint.user_agent(),
        }
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        body = b"{}" if method == "POST" else None
        with private_login_exchange():
            async with httpx.AsyncClient(verify=TLS_CONTEXT, timeout=30) as client:
                response = await client.request(method, url, headers=headers, content=body)
                status = response.status_code
        return status, _loads(response)
    except httpx.HTTPError:
        # The three phases have different existing network-error outcomes.
        raise
    except Exception:
        _branch(phase, Result.INTERNAL_ERROR, started, http_status=status)
        raise


def _accepts_code(code, phase: Phase, started: float | None, status: int) -> bool:
    try:
        return code in {0, None, "0"}
    except TypeError:
        # A JSON array/object is unhashable. Preserve the original failure
        # and short-circuit rules rather than turning it into a rejection.
        _branch(phase, Result.INTERNAL_ERROR, started, http_status=status)
        raise


def _mask_uid(uid: str) -> str:
    if len(uid) <= 8:
        return uid
    return uid[:8] + "…"


def _account_fields(payload: dict) -> dict:
    nested = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    source = nested or payload
    return {
        "uid": str(source.get("uid") or payload.get("uid") or "").strip(),
        "nickname": str(source.get("nickname") or payload.get("nickname") or "").strip(),
        "enterprise_id": str(
            source.get("enterpriseId") or source.get("enterprise_id") or payload.get("enterpriseId") or ""
        ).strip(),
        "phone": str(source.get("phoneNumber") or source.get("phone") or "").strip(),
        "account_type": str(source.get("type") or source.get("account_type") or "personal").strip() or "personal",
    }


def _public_result(saved: dict, nickname: str, uid: str) -> dict:
    return {
        "done": True,
        "id": saved["id"],
        "updated": bool(saved.get("updated")),
        "provider": "workbuddy",
        "nickname": nickname,
        "uid_masked": _mask_uid(uid),
        "status": "ok",
    }


async def start_login(realm: str) -> dict:
    trace = _login_trace.get()
    trace_id = trace.trace_id if trace is not None else _new_trace_id()
    selected = _realm(realm)
    state_url, _, _, origin, _domain = _endpoints(selected)
    started = _timer()
    try:
        status, payload = await _exchange("POST", state_url, origin, phase=Phase.UPSTREAM_STATE, started=started)
    except httpx.HTTPError as exc:
        _branch(Phase.UPSTREAM_STATE, Result.NETWORK_ERROR, started, summary=Result.NETWORK_ERROR)
        raise ValueError("auth state request failed") from exc
    data = _data_of(payload)
    code = payload.get("code") if isinstance(payload, dict) else None
    state = str(data.get("state") or "").strip()
    auth_url = str(data.get("authUrl") or data.get("auth_url") or data.get("url") or "").strip()
    if (status >= 300 or not _accepts_code(code, Phase.UPSTREAM_STATE, started, status)
            or not _STATE_RE.fullmatch(state)):
        result = (Result.HTTP_ERROR if status >= 300 else
                  Result.INVALID_RESPONSE if not isinstance(payload, dict) else
                  Result.BUSINESS_REJECTED if code not in {0, None, "0"} else Result.INVALID_STATE)
        _branch(Phase.UPSTREAM_STATE, result, started, summary=result, http_status=status, business_code=code)
        raise ValueError(_public_message(payload, "auth state was rejected"))
    try:
        safe_url = accepted_auth_url(auth_url)
    except ValueError:
        _branch(Phase.UPSTREAM_STATE, Result.INVALID_AUTH_URL, started, summary=Result.INVALID_AUTH_URL,
                http_status=status, business_code=code)
        raise
    _branch(Phase.UPSTREAM_STATE, Result.ACCEPTED, started, disposition=Disposition.CONTINUING,
            http_status=status, business_code=code)
    with _lock:
        _purge_locked()
        _sessions[state] = {"created": time.time(), "realm": selected, "result": None, "trace_id": trace_id}
    if trace is not None:
        trace.outcome(Result.ACCEPTED, Disposition.CONTINUING)
    return {"ok": True, "url": safe_url, "state": state, "realm": selected}


async def poll_login(state: str) -> dict:
    trace = _login_trace.get()
    key = str(state or "").strip()
    if not _STATE_RE.fullmatch(key):
        if trace is not None:
            trace.outcome(Result.UNKNOWN_SESSION)
        raise LookupError("unknown or expired state")
    with _lock:
        _purge_locked()
        session = _sessions.get(key)
        cached = session.get("result") if session else None
    if session is None:
        if trace is not None:
            trace.outcome(Result.UNKNOWN_SESSION)
        raise LookupError("unknown or expired state")
    if trace is not None:
        trace.trace_id = session.get("trace_id")
    if isinstance(cached, dict):
        if trace is not None:
            trace.outcome(Result.CACHED)
        return cached

    _state_url, token_url, account_url, origin, default_domain = _endpoints(session["realm"])
    started = _timer()
    try:
        status, payload = await _exchange("GET", token_url + key, origin, phase=Phase.UPSTREAM_TOKEN, started=started)
    except httpx.HTTPError:
        _branch(Phase.UPSTREAM_TOKEN, Result.NETWORK_ERROR, started, disposition=Disposition.PENDING,
                summary=Result.WAITING)
        return {"done": False, "message": "等待登录，上游暂时不可达"}
    data = _data_of(payload)
    code = payload.get("code") if isinstance(payload, dict) else None
    access = str(data.get("accessToken") or "").strip()
    if status >= 500 or not isinstance(payload, dict):
        result = Result.HTTP_ERROR if status >= 300 else Result.INVALID_RESPONSE
        _branch(Phase.UPSTREAM_TOKEN, result, started, disposition=Disposition.PENDING,
                summary=Result.WAITING, http_status=status, business_code=code)
        return {"done": False, "message": "等待登录"}
    if status >= 300 or not _accepts_code(code, Phase.UPSTREAM_TOKEN, started, status) or not access:
        result = (Result.HTTP_ERROR if status >= 300 else
                  Result.BUSINESS_REJECTED if code not in {0, None, "0"} else Result.MISSING_ACCESS)
        _branch(Phase.UPSTREAM_TOKEN, result, started, disposition=Disposition.PENDING,
                summary=Result.WAITING, http_status=status, business_code=code)
        return {"done": False, "message": _public_message(payload, "等待浏览器登录完成")}

    _branch(Phase.UPSTREAM_TOKEN, Result.ACCEPTED, started, disposition=Disposition.CONTINUING,
            http_status=status, business_code=code)
    refresh = str(data.get("refreshToken") or "").strip()
    now_ms = int(time.time() * 1000)
    account_payload: dict = {}
    started = _timer()
    try:
        account_status, account_body = await _exchange(
            "GET", account_url + key, origin, bearer=access, phase=Phase.UPSTREAM_ACCOUNT, started=started,
        )
    except httpx.HTTPError:
        account_status, account_body = 0, None
    account_code = account_body.get("code") if isinstance(account_body, dict) else None
    if (account_status < 300 and isinstance(account_body, dict)
            and _accepts_code(account_code, Phase.UPSTREAM_ACCOUNT, started, account_status)):
        account_payload = _data_of(account_body)
    fields = _account_fields(account_payload)
    uid = fields["uid"]
    if not _UID_RE.fullmatch(uid):
        result = (Result.NETWORK_ERROR if account_status == 0 else
                  Result.HTTP_ERROR if account_status >= 300 else
                  Result.INVALID_RESPONSE if not isinstance(account_body, dict) else
                  Result.BUSINESS_REJECTED if account_code not in {0, None, "0"} else Result.INVALID_ACCOUNT)
        _branch(Phase.UPSTREAM_ACCOUNT, result, started, summary=Result.INVALID_ACCOUNT,
                http_status=account_status or None, business_code=account_code)
        raise ValueError("login finished but account id was rejected")
    _branch(Phase.UPSTREAM_ACCOUNT, Result.ACCEPTED, started, disposition=Disposition.CONTINUING,
            http_status=account_status, business_code=account_code)
    domain = str(data.get("domain") or default_domain).strip() or default_domain
    parsed = {
        "name": fields["nickname"] or uid[:8],
        "uid": uid,
        "nickname": fields["nickname"],
        "phone": fields["phone"],
        "account_type": fields["account_type"],
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": auth_manager.epoch_ms(data.get("expiresAt"), now_ms=now_ms, seconds=data.get("expiresIn")),
        "refresh_expires_at": auth_manager.epoch_ms(
            data.get("refreshExpiresAt"), now_ms=now_ms, seconds=data.get("refreshExpiresIn")
        ),
        "domain": domain,
        "enterprise_id": fields["enterprise_id"],
        "session_state": str(data.get("sessionState") or "").strip(),
        "provider": "workbuddy",
        "status": "active",
    }
    started = _timer()
    try:
        saved = auth_manager.upsert_login_account(parsed)
        result = _public_result(saved, fields["nickname"], uid)
    except Exception:
        _branch(Phase.UPSERT, Result.INTERNAL_ERROR, started)
        raise
    _branch(Phase.UPSERT, Result.SAVED, started,
            write_result=WriteResult.UPDATED if result["updated"] else WriteResult.INSERTED)
    with _lock:
        current = _sessions.get(key)
        if current is not None:
            current["result"] = result
    if trace is not None:
        trace.outcome(Result.SAVED)
    return result
