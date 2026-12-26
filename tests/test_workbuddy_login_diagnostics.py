"""Isolated diagnostics tests; run with pytest --noconftest -p no:cacheprovider."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
from threading import Event, current_thread
from types import SimpleNamespace
import uuid

import pytest

import workbuddy_login_diagnostics as diag


@pytest.fixture(autouse=True)
def no_default_path(monkeypatch):
    def disabled():
        raise AssertionError("tests must never use the real log directory")

    monkeypatch.setattr(diag, "_log_dir", disabled)
    yield
    assert diag._wait_for_writer()


@pytest.fixture
def log_dir(monkeypatch, tmp_path):
    if diag.sys.platform == "darwin":
        pytest.skip("Darwin extended ACLs are not verified")
    if os.name != "nt":
        real_base = tmp_path.resolve()
        target = real_base / "Buddy2api" / "workbuddy-login-diagnostics"
        monkeypatch.setattr(diag, "_log_dir", lambda: target)
        yield target
        return

    # The runner's TEMP ancestors may deliberately grant broad access. Create
    # a uniquely named private test base, without altering any existing ACLs.
    # If that is unavailable, try TEMP and otherwise skip native I/O tests.
    backend = diag._windows()
    tmp = Path(tempfile.gettempdir())
    for parent in (tmp, Path(tmp.anchor)):
        base = parent / ("Buddy2api-test-" + str(uuid.uuid4()))
        with backend._private_attributes() as attrs:
            if not backend.mkdir(str(base), attrs):
                continue
        try:
            try:
                with backend.directory(base):
                    pass
            except OSError:
                continue
            target = base / "Buddy2api" / "workbuddy-login-diagnostics"
            monkeypatch.setattr(diag, "_log_dir", lambda: target)
            yield target
            return
        finally:
            shutil.rmtree(base)
    pytest.skip("no isolated Windows test path satisfies the native ACL checks")


def _submit(trace_id=None, **kwargs):
    return diag.emit(trace_id or diag.new_id(), diag.Phase.POLL, diag.Result.WAITING,
                     diag.Disposition.PENDING, diag.start_timer(), **kwargs)


def _emit(trace_id=None, **kwargs):
    assert _submit(trace_id, **kwargs) is None
    assert diag._wait_for_writer()


def _probe():
    assert diag.startup_probe() is None
    assert diag._wait_for_writer()


def _rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def test_fixed_schema_and_clock(monkeypatch):
    lines = []
    monkeypatch.setattr(diag, "_append", lines.append)
    times = iter([10.0, 10.125, 20.0, 20.0])
    monkeypatch.setattr(diag.time, "monotonic", lambda: next(times))

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz):
            assert tz is timezone.utc
            return cls(2025, 3, 1, 2, 3, 4, 567891, tzinfo=tz)

    monkeypatch.setattr(diag, "datetime", FixedDateTime)
    trace, another = diag.new_id(), diag.new_id()
    assert trace != another
    assert uuid.UUID(trace).version == uuid.UUID(another).version == 4
    assert _emit(trace, http_status=200, business_code="0", write_result=diag.WriteResult.UPDATED) is None
    _probe()
    assert all(line.endswith(b"\n") and len(line) <= diag._MAX_LINE for line in lines)
    assert json.loads(lines[0]) == {
        "timestamp": "2025-03-01T02:03:04.567Z", "trace_id": trace,
        "phase": "POLL", "result": "WAITING", "disposition": "PENDING",
        "elapsed_ms": 125, "http_status": 200, "business_code": 0, "write_result": "UPDATED",
    }
    probe = json.loads(lines[1])
    assert probe.pop("trace_id") != trace
    assert probe == {"timestamp": "2025-03-01T02:03:04.567Z", "phase": "STARTUP",
                     "result": "READY", "disposition": "TERMINAL", "elapsed_ms": 0}


class _Int(int):
    pass


class _Str(str):
    pass


@pytest.mark.parametrize("code", [9, -1, True, False, 0.0, "00", "+0", "0\n", " 0", "0 ",
                                  "PRIVATE", _Int(0), _Str("0"), [], {"code": 0}])
def test_unknown_business_code_is_not_persisted(monkeypatch, code):
    lines = []
    monkeypatch.setattr(diag, "_append", lines.append)
    _emit(business_code=code, http_status=True, write_result="INSERTED")
    assert len(lines) == 1
    assert set(json.loads(lines[0])) == {"timestamp", "trace_id", "phase", "result", "disposition", "elapsed_ms"}


@pytest.mark.parametrize("status", [0, 99, 600, 200.0, "200", _Int(200)])
def test_valid_integer_code_and_invalid_http_status(monkeypatch, status):
    lines = []
    monkeypatch.setattr(diag, "_append", lines.append)
    _emit(business_code=0, http_status=status, write_result=diag.WriteResult.INSERTED)
    row = json.loads(lines[0])
    assert row["business_code"] == 0 and type(row["business_code"]) is int
    assert row["write_result"] == "INSERTED"
    assert "http_status" not in row


@pytest.mark.parametrize(("index", "value"), [
    (0, None), (0, "secret\n"), (0, str(uuid.UUID(int=0))), (0, "a" * 10000),
    (1, "POLL"), (2, "WAITING"), (3, "PENDING"), (4, True), (4, None),
    (4, float("nan")), (4, float("inf")), (4, 11.0),
])
def test_bad_required_value_drops_event(monkeypatch, index, value):
    lines = []
    monkeypatch.setattr(diag, "_append", lines.append)
    monkeypatch.setattr(diag.time, "monotonic", lambda: 10.0)
    args = [diag.new_id(), diag.Phase.POLL, diag.Result.WAITING, diag.Disposition.PENDING, 10.0]
    args[index] = value
    assert diag.emit(*args) is None
    assert diag._wait_for_writer()
    assert not lines


def test_failures_are_silent(monkeypatch, capsys, caplog):
    def fail(*args, **kwargs):
        raise OSError("PRIVATE-DETAIL")

    with monkeypatch.context() as m:
        m.setattr(diag, "_log_dir", fail)
        assert _emit() is None
        _probe()
    with monkeypatch.context() as m:
        m.setattr(diag, "uuid4", fail)
        assert diag.new_id() is None
    with monkeypatch.context() as m:
        m.setattr(diag.time, "monotonic", fail)
        assert diag.start_timer() is None
    with monkeypatch.context() as m:
        m.setattr(diag, "emit", fail)
        assert diag.startup_probe() is None
    assert capsys.readouterr() == ("", "")
    assert not caplog.records


def test_blocked_writer_drops_newest_when_queue_is_full_and_keeps_fifo(monkeypatch):
    entered, release = Event(), Event()
    caller = current_thread()
    attempts = []

    def append(line):
        row = json.loads(line)
        if not attempts:
            entered.set()
            assert release.wait(timeout=10)
        attempts.append((current_thread(), row["trace_id"]))

    monkeypatch.setattr(diag, "_append", append)
    capacity = diag._pending.maxsize
    assert capacity > 0
    traces = [diag.new_id() for _ in range(capacity + 2)]
    try:
        _submit(traces[0])
        assert entered.wait(timeout=5)
        for trace in traces[1:]:
            _submit(trace)
        assert diag._pending.qsize() == capacity and not attempts
    finally:
        release.set()
        assert diag._wait_for_writer()
    assert [trace for _, trace in attempts] == traces[:-1]
    writers = {thread for thread, _ in attempts}
    assert len(writers) == 1 and caller not in writers and next(iter(writers)).daemon


def test_writer_continues_after_sink_error(monkeypatch):
    attempts = []

    def append(line):
        attempts.append(json.loads(line)["trace_id"])
        if len(attempts) == 1:
            raise OSError("PRIVATE-DETAIL")

    monkeypatch.setattr(diag, "_append", append)
    traces = [diag.new_id(), diag.new_id()]
    for trace in traces:
        _submit(trace)
    assert diag._wait_for_writer()
    assert attempts == traces


def test_darwin_refuses_storage_before_open(monkeypatch, tmp_path):
    def unsafe_open(*args, **kwargs):
        pytest.fail("must not open a path when extended ACLs cannot be verified")

    monkeypatch.setattr(diag, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(diag, "os", SimpleNamespace(open=unsafe_open))
    with pytest.raises(OSError, match="unsafe diagnostics storage"):
        with diag._Posix().directory(tmp_path):
            pytest.fail("unverified directory was accepted")


def test_windows_mutex_names_are_per_normalized_log_path():
    from pathlib import PureWindowsPath

    names = []

    def mutex(_attrs, name, _flags, _access):
        names.append(name)
        return 1

    @contextmanager
    def attributes():
        yield None

    backend = SimpleNamespace(_private_attributes=attributes, mutex=mutex,
                              wait=lambda *_: 0, release=lambda _: None, close=lambda _: None)
    for path in (r"C:\Users\One\Log", "c:/users/ONE/log/", r"C:\Users\Two\Log"):
        with diag._Windows._writer_lock(backend, PureWindowsPath(path)):
            pass
    assert names[0] == names[1] != names[2]
    prefix = "Global\\Buddy2api.WorkBuddyLoginDiagnostics.v1."
    for name in names:
        assert name.startswith(prefix)
        assert len(name.removeprefix(prefix)) == 64


def test_rotation_keeps_only_two_bounded_files(log_dir, monkeypatch):
    assert diag._LIMIT == 256 * 1024
    first, second, third = (diag.new_id() for _ in range(3))
    monkeypatch.setattr(diag, "_LIMIT", 300)
    for trace in (first, second, third):
        _emit(trace)
    assert {p.name for p in log_dir.iterdir()} == {diag._ACTIVE, diag._ARCHIVE}
    assert all(0 < p.stat().st_size <= 300 for p in log_dir.iterdir())
    assert [row["trace_id"] for row in _rows(log_dir / diag._ARCHIVE)] == [second]
    assert [row["trace_id"] for row in _rows(log_dir / diag._ACTIVE)] == [third]


def test_rotates_only_when_next_line_would_exceed_exact_cap(log_dir):
    active, archive = log_dir / diag._ACTIVE, log_dir / diag._ARCHIVE
    line = b"{}\n"

    def append():
        diag._pending.put_nowait(line)
        assert diag._wait_for_writer()

    append()
    with active.open("r+b") as stream:
        stream.seek(diag._LIMIT - len(line) - 1)
        stream.write(b"\n")
    append()
    assert active.stat().st_size == diag._LIMIT
    assert not archive.exists()
    append()
    assert active.read_bytes() == line
    assert archive.stat().st_size == diag._LIMIT


def test_hard_links_are_not_written_or_replaced(log_dir):
    _probe()
    active, archive = log_dir / diag._ACTIVE, log_dir / diag._ARCHIVE
    alias = log_dir.parent / "alias"
    os.link(active, alias)
    first = alias.read_bytes()
    _emit()
    assert alias.read_bytes() == active.read_bytes() == first
    active.rename(archive)
    _emit()
    assert not active.exists()
    assert alias.read_bytes() == archive.read_bytes() == first


def test_oversized_files_are_left_untouched(log_dir):
    _probe()
    active, archive = log_dir / diag._ACTIVE, log_dir / diag._ARCHIVE
    with active.open("r+b") as stream:
        stream.truncate(diag._LIMIT + 1)
    _emit()
    assert active.stat().st_size == diag._LIMIT + 1 and not archive.exists()
    active.rename(archive)
    _emit()
    assert archive.stat().st_size == diag._LIMIT + 1 and not active.exists()


@pytest.mark.parametrize("keep_complete_rows", [False, True])
def test_torn_tail_is_trimmed_before_next_append(log_dir, keep_complete_rows):
    _probe()
    active = log_dir / diag._ACTIVE
    original = active.read_bytes() if keep_complete_rows else b""
    # The longest fragment the writer can leave, with or without a prior row.
    active.write_bytes(original + b"{" * (diag._MAX_LINE - 1))
    trace = diag.new_id()
    _emit(trace)
    assert active.read_bytes().startswith(original)
    assert [row["trace_id"] for row in _rows(active)][-1:] == [trace]
    assert len(_rows(active)) == 1 + keep_complete_rows
    assert not (log_dir / diag._ARCHIVE).exists()


def test_torn_tail_without_boundary_in_window_is_left_untouched(log_dir):
    _probe()
    active = log_dir / diag._ACTIVE
    broken = active.read_bytes() + b"{" * diag._MAX_LINE
    active.write_bytes(broken)
    _emit()
    assert active.read_bytes() == broken and not (log_dir / diag._ARCHIVE).exists()


def test_short_write_is_rolled_back(log_dir, monkeypatch):
    _probe()
    active = log_dir / diag._ACTIVE
    original = active.read_bytes()
    backend_type = diag._Windows if os.name == "nt" else diag._Posix
    backend = diag._windows() if os.name == "nt" else diag._Posix()
    write = backend.write
    counts = []

    def short_write(self, fd, line, size):
        counts.append(write(fd, line[:2], size))
        return counts[-1]

    monkeypatch.setattr(backend_type, "write", short_write)
    _emit()
    assert counts == [2]
    assert active.read_bytes() == original


def test_another_writer_drops_event_without_touching_files(log_dir):
    _probe()
    active = log_dir / diag._ACTIVE
    original = active.read_bytes()
    backend = diag._windows() if os.name == "nt" else diag._Posix()
    with backend.directory(log_dir):
        # The worker must try while this thread still holds the lock.
        _emit()
    assert active.read_bytes() == original


def test_symlink_or_junction_ancestor_is_not_followed(log_dir, monkeypatch):
    _probe()
    active = log_dir / diag._ACTIVE
    original = active.read_bytes()
    link = log_dir.parent / "link"
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(log_dir), str(link))
    else:
        link.symlink_to(log_dir, target_is_directory=True)
    monkeypatch.setattr(diag, "_log_dir", lambda: link / "uncreated-child")
    _emit()
    assert active.read_bytes() == original
    assert not (log_dir / "uncreated-child").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_posix_rejects_shared_paths_and_unsafe_files(log_dir):
    _probe()
    active = log_dir / diag._ACTIVE
    assert log_dir.stat().st_mode & 0o777 == 0o700
    assert active.stat().st_mode & 0o777 == 0o600
    original = active.read_bytes()
    for path, mode, reset in ((log_dir.parent, 0o777, 0o700), (log_dir, 0o755, 0o700), (active, 0o644, 0o600)):
        path.chmod(mode)
        _emit()
        assert active.read_bytes() == original
        path.chmod(reset)
    active.unlink()
    os.mkfifo(active, 0o600)
    _emit()
    assert not (log_dir / diag._ARCHIVE).exists()


@pytest.mark.skipif(os.name != "nt", reason="native Windows security descriptors")
@pytest.mark.parametrize("case", ["parent_delete_child", "parent_write_dac", "directory_inherited", "file_inherited",
                                  "directory_shared", "file_shared", "file_other_owner"])
def test_windows_rejects_unsafe_acl(log_dir, case):
    # Make the offending object with its real descriptor, then exercise
    # original path validation (not a mocked ACL result).
    backend = diag._windows()
    requested = backend.private_sddl
    if case == "parent_delete_child":
        path = log_dir.parent
        sddl = requested + "(A;;0x40;;;WD)"  # FILE_DELETE_CHILD (not the DS right DC)
    elif case == "parent_write_dac":
        path = log_dir.parent
        sddl = requested + "(A;;WD;;;WD)"
    elif case.endswith("inherited"):
        path = log_dir if case.startswith("directory") else log_dir / diag._ACTIVE
        sddl = requested.replace("D:P", "D:")
    elif case.endswith("shared"):
        path = log_dir if case.startswith("directory") else log_dir / diag._ACTIVE
        sddl = requested + "(A;;FR;;;WD)"
    else:
        path = log_dir / diag._ACTIVE
        sddl = "O:BU" + requested[requested.index("D:"):]

    @contextmanager
    def attributes():
        import ctypes as ct

        sd = ct.c_void_p()
        assert backend.make_sd(sddl, 1, ct.byref(sd), None)
        try:
            attrs = diag._SecurityAttributes(ct.sizeof(diag._SecurityAttributes), sd, False)
            yield ct.byref(attrs)
        finally:
            backend.free(sd)

    if path.name == diag._ACTIVE:
        _probe()
        assert path.exists()
        path.unlink()
        with attributes() as attrs:
            try:
                fd = backend._open(path, 0xC0000000, 0, create=True, attributes=attrs)
            except OSError as exc:
                if case != "file_other_owner" or exc.errno not in (5, 1307, 1314):
                    raise
                pytest.skip("Windows test token cannot assign another owner")
        try:
            assert backend.write(fd, b"{}\n", 0) == 3
        finally:
            backend.close(fd)
        _emit()
        assert path.read_bytes() == b"{}\n"
    else:
        if path == log_dir:
            with backend._private_attributes() as attrs:
                assert backend.mkdir(str(path.parent), attrs)
        with attributes() as attrs:
            assert backend.mkdir(str(path), attrs)
        _emit()
        assert not (log_dir / diag._ACTIVE).exists()
