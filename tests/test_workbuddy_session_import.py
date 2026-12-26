"""Browser login vs desktop import, with synthetic files and an isolated DB."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

import auth_manager
import control_plane
import credential_crypto
import database as db
import workbuddy_login_diagnostics as diag


@pytest.fixture
def events(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setenv("CB_GATEWAY_MASTER_KEY", "test-only")
    credential_crypto.reset_cache()
    db.init_db()
    seen = []
    monkeypatch.setattr(diag, "emit", lambda *args, **kw: seen.append((args, kw)))
    yield seen
    credential_crypto.reset_cache()


def _file(path, expires, refresh, *, value="disk", domain="www.codebuddy.cn"):
    path.write_text(json.dumps({
        "account": {"uid": "same", "nickname": "desktop"},
        "auth": {
            "accessToken": value, "refreshToken": "refresh-" + value, "domain": domain,
            "sessionState": "state-" + value, "expiresAt": expires, "refreshExpiresAt": refresh,
        },
    }), encoding="utf-8")
    return path


def _browser(now, domain="www.codebuddy.cn"):
    return auth_manager.upsert_login_account({
        "uid": "same", "nickname": "browser", "access_token": "web", "refresh_token": "refresh-web",
        "domain": domain, "expires_at": now + 100_000, "refresh_expires_at": now + 200_000,
        "session_state": "state-web",
    })


def _panel(tmp_path, channel="workbuddy"):
    preview = control_plane.discover(channel, str(tmp_path))
    return control_plane.import_channel(channel, preview["preview_token"], None, str(tmp_path))


def test_scan_after_login_preserves_browser_session(tmp_path, events):
    now = int(time.time() * 1000)
    expired = _file(tmp_path / "expired.info", now - 10_000, now - 5000)
    older = _file(tmp_path / "long-lived.info", now + 300_000, now + 400_000)
    os.utime(older, ((now - 10_000) / 1000,) * 2)
    aid = db.add_account({"uid": "same", "status": "expired", "priority": 4, "weight": 9, "name": "manual"})
    assert _browser(now) == {"id": aid, "updated": True}
    before = db.get_account(aid)
    assert (before["name"], before["priority"], before["weight"], before["status"]) == ("manual", 4, 9, "active")
    for result in (_panel(tmp_path), auth_manager.auto_scan_and_import(str(tmp_path))):
        assert result["skip_reasons"] == {"expired": 1, "older": 1}
        assert (result["skipped"], result["updated"], result["imported"]) == (2, 0, 0)
    assert auth_manager.import_auth_file(expired) is None
    assert auth_manager.import_auth_file(older) is None
    assert db.get_account(aid) == before
    assert {args[2] for args, _ in events} == {diag.Result.SKIPPED_EXPIRED, diag.Result.SKIPPED_OLDER}
    assert all(args[1] is diag.Phase.FILE_IMPORT for args, kw in events)


def test_duplicate_disk_files_do_not_downgrade_login(tmp_path, events):
    now = int(time.time() * 1000)
    _file(tmp_path / "a.info", now + 100_000, now + 200_000, value="newest")
    _file(tmp_path / "b.info", now + 50_000, now + 100_000)
    _file(tmp_path / "c.info", 0, 0)
    result = _panel(tmp_path)
    assert (result["imported"], result["skipped"]) == (1, 2)
    assert db.list_accounts()[0]["access_token"] == "newest"
    assert events[0][1]["write_result"] is diag.WriteResult.INSERTED


def test_fresh_file_restores_expired_without_enabling_disabled(tmp_path, events):
    now = int(time.time() * 1000)
    aid = db.add_account({"uid": "same", "status": "expired", "weight": 8})
    _file(tmp_path / "new.info", now + 300_000, now + 400_000)
    assert _panel(tmp_path)["updated"] == 1
    row = db.get_account(aid)
    assert (row["status"], row["weight"], row["access_token"]) == ("active", 8, "disk")
    db.update_account(aid, {"status": "inactive"})
    _file(tmp_path / "new.info", now + 500_000, now + 600_000, value="newest")
    assert _panel(tmp_path)["updated"] == 1
    assert db.get_account(aid)["status"] == "inactive"
    assert events[-1][1]["write_result"] is diag.WriteResult.UPDATED


def test_same_uid_separate_realms_and_providers(tmp_path, events):
    now = int(time.time() * 1000)
    other = db.add_account({"uid": "same", "provider": "qoder", "access_token": "other"})
    global_id = _browser(now, "www.workbuddy.ai")["id"]
    assert db.get_account(global_id)["provider"] == "workbuddy-i"
    _file(tmp_path / "cn.info", now + 100_000, now + 200_000)
    assert _panel(tmp_path)["imported"] == 1
    assert db.get_account(other)["access_token"] == "other"
    assert db.get_account(global_id)["access_token"] == "web"
    assert db.list_accounts(provider="workbuddy")[0]["access_token"] == "disk"


@pytest.mark.skipif(not shutil.which("node"), reason="Node is required for the panel test")
def test_login_panel():
    subprocess.run(["node", str(Path(__file__).with_name("workbuddy_login_panel.cjs"))], check=True, timeout=15)
