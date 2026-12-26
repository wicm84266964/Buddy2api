"""TraeWork token refresh via ExchangeToken. Isolated from WorkBuddy."""

from __future__ import annotations

import os
import time
import httpx

from tls_context import TLS_CONTEXT
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from providers.traework.constants import (
    CLIENT_ID,
    EXCHANGE_PATH,
    IDE_VERSION,
    UG_API,
)
from providers.traework.store import RenewalClient, iso_to_ms, renewal_client, write_refreshed_session


class TraeWorkAuthError(RuntimeError):
    """A bounded, classified TraeWork authentication failure."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None,
                 category: str = "auth", reauth: bool = False):
        super().__init__(str(message)[:240])
        self.status = status if type(status) is int and 400 <= status <= 599 else None
        self.status_code = self.status
        self.code = str(code)[:80] if code else None
        self.category = str(category)[:40] or "auth"
        self.reauth = bool(reauth)


_REAUTH_CODES = frozenset({
    "20101", "20324", "20125", "20126", "20315", "20401", "20403",
    "invalid_token", "token_expired", "refresh_token_expired",
    "invalid_refresh_token", "refresh_token_invalid", "device_binding_invalid",
    "invalid_device_binding", "device_not_match",
})


_SAFE_CODES = {code: code for code in _REAUTH_CODES}
_SAFE_CODES["invalidparameter"] = "InvalidParameter"
_SAFE_CODES["10101"] = "10101"
_MISMATCH_MESSAGES = frozenset({
    "refresh_token_client_mismatch",
    "refresh token does not match client",
    "refresh token is not matched to the client",
    "refresh token does not match the client",
    "refresh token does not match client id",
    "refresh token and client id do not match",
    "refresh token and client do not match",
    "refresh token and client not match",
    "refresh token and client mismatch",
    "refresh token/client mismatch",
    "refresh token does not belong to this client",
})


def _safe_code(value) -> str | None:
    if type(value) not in (str, int):
        return None
    return _SAFE_CODES.get(str(value).strip().lower())


def _client_mismatch(err: dict) -> bool:
    data = err.get("Data")
    detail = data.get("__Message") if isinstance(data, dict) else None
    nested = detail.get("error") if isinstance(detail, dict) else None
    flat = data.get("__Message.error") if isinstance(data, dict) else None
    return any(
        isinstance(value, str) and value.strip().lower().rstrip(".") in _MISMATCH_MESSAGES
        for value in (flat, nested, err.get("Message"))
    )


def is_token_expired(account: dict, skew_ms: int = 300_000) -> bool:
    expires_at = int(account.get("expires_at") or 0)
    if expires_at <= 0:
        return False
    return time.time() * 1000 >= expires_at - skew_ms


def extra_of(account: dict) -> dict:
    extra = account.get("extra") if isinstance(account.get("extra"), dict) else {}
    return extra


def auth_headers(account: dict) -> dict[str, str]:
    extra = extra_of(account)
    token = str(account.get("access_token") or "")
    device_id = str(extra.get("device_id") or "")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Cloud-IDE-JWT {token}",
        "User-Agent": f"TRAE-SOLO-CN/{IDE_VERSION}",
    }
    if device_id:
        headers["x-device-id"] = device_id
    return headers


def oauth_headers(token: str) -> dict[str, str]:
    return {"Content-Type": "application/json", "x-cloudide-token": token}


def _host(account: dict) -> str:
    extra = extra_of(account)
    host = str(extra.get("host") or UG_API).rstrip("/")
    return host or UG_API


def _device_info(account: dict, client: RenewalClient) -> dict:
    extra = extra_of(account)
    return {
        "DeviceID": str(extra.get("device_id") or ""),
        "MachineID": str(extra.get("machine_id") or ""),
        "PlatformCode": client.platform,
        "DeviceType": "PC",
        "DeviceName": os.environ.get("COMPUTERNAME") or os.environ.get("USERNAME") or "PC",
        "ClientVersion": client.version,
        "DevicePublicKey": str(extra.get("public_key_pem") or ""),
        "OSInfo": "windows",
    }


def _load_device_key(private_pem: str):
    try:
        key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
    except (TypeError, ValueError) as exc:
        raise TraeWorkAuthError("TraeWork device key is invalid") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise TraeWorkAuthError("TraeWork device key is not ECDSA")
    return key


def _device_public_key_pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def _device_proof(refresh_token: str, key: ec.EllipticCurvePrivateKey, client_id: str = CLIENT_ID) -> dict:
    timestamp = int(time.time())
    nonce = os.urandom(16).hex()
    material = "\n".join(
        ["POST", EXCHANGE_PATH, client_id, refresh_token, str(timestamp), nonce]
    )
    der = key.sign(material.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    import base64

    signature = base64.b64encode(der).decode("ascii")
    return {"Signature": signature, "Timestamp": timestamp, "Nonce": nonce}


def _parse_exchange(result: dict) -> dict:
    token = str(result.get("Token") or result.get("token") or "")
    refresh = str(result.get("RefreshToken") or result.get("refreshToken") or "")
    expired_at = iso_to_ms(result.get("TokenExpireAt") or result.get("expiredAt"))
    if not expired_at and result.get("TokenExpireDuration"):
        expired_at = int(time.time() * 1000) + int(result["TokenExpireDuration"])
    refresh_expired = iso_to_ms(result.get("RefreshExpireAt") or result.get("refreshExpiredAt"))
    return {
        "access_token": token,
        "refresh_token": refresh,
        "expires_at": expired_at,
        "refresh_expires_at": refresh_expired,
    }


def _exchange_error(response: httpx.Response) -> TraeWorkAuthError:
    """Convert ExchangeToken failures without echoing upstream payloads."""
    status = response.status_code
    code = None
    reauth = False
    if status == 429 or status >= 500:
        # Transport status wins over any platform error in the body.
        category = "rate_limit" if status == 429 else "upstream"
    else:
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        payload = parsed if isinstance(parsed, dict) else {}
        meta = payload.get("ResponseMetadata")
        err = meta.get("Error") if isinstance(meta, dict) else None
        err = err if isinstance(err, dict) else {}
        code = _safe_code(err.get("Code") or payload.get("code"))
        if status == 400 and _client_mismatch(err):
            category = "refresh_token_client_mismatch"
        elif status == 401 or code in _REAUTH_CODES:
            category = "auth"
            reauth = True
        elif status == 403:
            category = "forbidden"
        elif code == "InvalidParameter":
            category = "invalid_parameter"
        else:
            category = "request_error"
    text = f"ExchangeToken failed: HTTP {status} ({category})"
    if reauth:
        text += "；请打开 TraeWork 重新登录后再导入"
    return TraeWorkAuthError(text, status=status, code=code, category=category, reauth=reauth)


async def refresh_account(account: dict) -> dict:
    import database as db

    refresh = str(account.get("refresh_token") or "")
    extra = extra_of(account)
    private_pem = str(extra.get("private_key_pem") or "")
    if not refresh:
        raise TraeWorkAuthError("TraeWork account has no refresh_token", reauth=True)
    if not private_pem:
        raise TraeWorkAuthError("TraeWork account has no device private key", reauth=True)
    access = str(account.get("access_token") or "")
    device_public_key = str(extra.get("public_key_pem") or "")
    device_key = _load_device_key(private_pem)
    if not device_public_key:
        device_public_key = _device_public_key_pem(device_key)
    profile = renewal_client(extra)
    proof = _device_proof(refresh, device_key, profile.client_id)
    body = {
        "ClientID": profile.client_id,
        "ClientSecret": "",
        "RefreshToken": refresh,
        "DeviceInfo": {**_device_info(account, profile), "DevicePublicKey": device_public_key},
        "DeviceProof": proof,
        "IDEVersion": profile.version,
    }
    url = f"{_host(account)}{EXCHANGE_PATH}"
    try:
        async with httpx.AsyncClient(verify=TLS_CONTEXT, timeout=30.0) as client:
            response = await client.post(url, headers=oauth_headers(access), json=body)
    except (httpx.HTTPError, TimeoutError):
        raise TraeWorkAuthError(
            "ExchangeToken failed: HTTP 503 (upstream)", status=503, category="upstream",
        ) from None
    if response.status_code >= 400:
        raise _exchange_error(response)
    try:
        data = response.json()
    except ValueError as exc:
        raise TraeWorkAuthError(
            "ExchangeToken returned non-JSON",
            status=502,
            category="upstream",
        ) from exc
    # A successful HTTP response can still contain a scalar/list JSON body.
    # Treat it as a malformed exchange response rather than dereferencing it.
    payload = data if isinstance(data, dict) else {}
    result = payload.get("Result") if isinstance(payload.get("Result"), dict) else payload
    parsed = _parse_exchange(result)
    if not parsed.get("access_token"):
        raise TraeWorkAuthError(
            "ExchangeToken response missing Token",
            status=502,
            category="upstream",
        )
    patch = {**parsed, "status": "active"}
    if not patch.get("refresh_token"):
        patch["refresh_token"] = refresh
    db.update_account(int(account["id"]), patch)
    try:
        write_refreshed_session(account, patch)
    except Exception:
        pass
    fresh = db.get_account(account["id"])
    return fresh or {**account, **patch}
