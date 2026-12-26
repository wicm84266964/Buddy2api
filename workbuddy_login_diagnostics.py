"""Best-effort, local-only WorkBuddy login diagnostics.

No payloads, exception text or caller-supplied paths. A daemon handles log I/O
for a bounded queue. The writer uses two files at most, only reads a bounded
tail, and drops events on contention or unsafe storage.
"""

from contextlib import contextmanager, ExitStack
import ctypes as ct
from ctypes import wintypes as wt
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from hashlib import sha256
import json
import math
import ntpath
import os
from pathlib import Path
from queue import Queue
import re
import stat
import sys
from threading import Event, Thread
import time
from uuid import uuid4


class Phase(Enum):
    START = "START"
    POLL = "POLL"
    UPSTREAM_STATE = "UPSTREAM_STATE"
    UPSTREAM_TOKEN = "UPSTREAM_TOKEN"
    UPSTREAM_ACCOUNT = "UPSTREAM_ACCOUNT"
    UPSERT = "UPSERT"
    STARTUP = "STARTUP"
    FILE_IMPORT = "FILE_IMPORT"


class Result(Enum):
    READY = "READY"
    ACCEPTED = "ACCEPTED"
    HTTP_ERROR = "HTTP_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    BUSINESS_REJECTED = "BUSINESS_REJECTED"
    INVALID_STATE = "INVALID_STATE"
    INVALID_AUTH_URL = "INVALID_AUTH_URL"
    WAITING = "WAITING"
    MISSING_ACCESS = "MISSING_ACCESS"
    UNKNOWN_SESSION = "UNKNOWN_SESSION"
    INVALID_ACCOUNT = "INVALID_ACCOUNT"
    CACHED = "CACHED"
    SAVED = "SAVED"
    SKIPPED_EXPIRED = "SKIPPED_EXPIRED"
    SKIPPED_OLDER = "SKIPPED_OLDER"
    SKIPPED_INVALID = "SKIPPED_INVALID"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    CANCELLED = "CANCELLED"
    REQUEST_REJECTED = "REQUEST_REJECTED"


class Disposition(Enum):
    CONTINUING = "CONTINUING"
    PENDING = "PENDING"
    TERMINAL = "TERMINAL"


class WriteResult(Enum):
    INSERTED = "INSERTED"
    UPDATED = "UPDATED"


_LIMIT = 256 * 1024
_MAX_LINE = 512
_ACTIVE = "workbuddy-login.jsonl"
_ARCHIVE = _ACTIVE + ".1"
_TRACE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_pending = Queue(maxsize=128)


def _write_pending():
    while True:
        item = _pending.get()
        try:
            if isinstance(item, Event):  # Test-only FIFO barrier, not an event to persist.
                item.set()
            else:
                _append(item)
        except Exception:
            # Never log exceptions; they can include private filesystem details.
            pass
        finally:
            _pending.task_done()


def _wait_for_writer(timeout=5):
    """Isolated tests only: wait until preceding events have been attempted."""
    done = Event()
    _pending.put(done, timeout=timeout)
    return done.wait(timeout)


def new_id() -> str | None:
    try:
        return str(uuid4())
    except Exception:
        return None


def start_timer() -> float | None:
    try:
        value = time.monotonic()
        return value if type(value) is float and math.isfinite(value) else None
    except Exception:
        return None


def emit(trace_id, phase: Phase, result: Result, disposition: Disposition, started,
         *, http_status=None, business_code=None, write_result=None) -> None:
    """Queue one whitelisted event without waiting for the writer."""
    try:
        if (type(trace_id) is not str or len(trace_id) != 36 or not _TRACE.fullmatch(trace_id)
                or type(phase) is not Phase or type(result) is not Result
                or type(disposition) is not Disposition or type(started) is not float
                or not math.isfinite(started)):
            return
        elapsed = time.monotonic() - started
        if not math.isfinite(elapsed) or elapsed < 0:
            return
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "trace_id": trace_id,
            "phase": phase.value,
            "result": result.value,
            "disposition": disposition.value,
            "elapsed_ms": int(min(elapsed, 86_400) * 1000),
        }
        if type(http_status) is int and 100 <= http_status <= 599:
            event["http_status"] = http_status
        if ((type(business_code) is int and business_code == 0)
                or (type(business_code) is str and business_code == "0")):
            event["business_code"] = 0
        if type(write_result) is WriteResult:
            event["write_result"] = write_result.value
        line = (json.dumps(event, separators=(",", ":")) + "\n").encode("ascii")
        if len(line) <= _MAX_LINE:
            _pending.put_nowait(line)
    except Exception:
        # Never log the exception: it may contain private filesystem details.
        pass


def file_import(result: Result, started, write_result: WriteResult | None = None) -> None:
    """Never pass file paths, account details or exception text to the queue."""
    try:
        emit(new_id(), Phase.FILE_IMPORT, result, Disposition.TERMINAL, started,
             write_result=write_result)
    except Exception:
        pass


def startup_probe() -> None:
    """Queue a fixed local marker through the same writer as login events."""
    try:
        emit(new_id(), Phase.STARTUP, Result.READY, Disposition.TERMINAL, start_timer())
    except Exception:
        pass


def _log_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ["LOCALAPPDATA"])
        if not base.is_absolute():
            raise ValueError
    else:
        base = Path.home() / ".local" / "state"
    return base / "Buddy2api" / "workbuddy-login-diagnostics"


def _require(condition):
    if not condition:
        raise OSError("unsafe diagnostics storage")


def _append(line):
    _require(0 < len(line) <= min(_MAX_LINE, _LIMIT))
    path = _log_dir()
    _require(path.is_absolute() and 2 <= len(path.parts) <= 32
             and len(str(path)) <= 4096 and ".." not in path.parts)
    backend = _windows() if os.name == "nt" else _Posix()
    with backend.directory(path) as directory, ExitStack() as files:
        try:
            with backend.file(directory, _ARCHIVE) as archive:
                _require(backend.size(archive) <= _LIMIT)
        except FileNotFoundError:
            pass
        try:
            active = files.enter_context(backend.file(directory, _ACTIVE))
        except FileNotFoundError:
            active = files.enter_context(backend.file(directory, _ACTIVE, create=True))
        size = backend.size(active)
        _require(0 <= size <= _LIMIT)
        if size:
            # A crash can leave at most one partial bounded line. Only trim
            # when its start is known, while the writer lock is still held.
            count = min(size, _MAX_LINE)
            tail = backend.tail(active, size, count)
            _require(len(tail) == count)
            end = tail.rfind(b"\n") + 1
            if end != count:
                _require(end or size < _MAX_LINE)
                size -= count - end
                backend.truncate(active, size)
        if size + len(line) > _LIMIT:
            backend.rotate(directory, active)
            files.close()
            active = files.enter_context(backend.file(directory, _ACTIVE, create=True))
            size = 0
        try:
            _require(backend.write(active, line, size) == len(line))
        except Exception:
            # Best effort: undo a partial write without trying the event again.
            backend.truncate(active, size)
            raise


class _Posix:
    @staticmethod
    def _check_dir(fd, *, private):
        info = os.fstat(fd)
        _require(stat.S_ISDIR(info.st_mode))
        uid = os.geteuid()
        if private:
            _require(info.st_uid == uid and not info.st_mode & 0o077)
        else:
            # Root-owned sticky directories (e.g. /tmp) protect existing
            # names whose children are each checked for a trusted owner.
            _require(info.st_uid in (0, uid) and (
                not info.st_mode & 0o022 or (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
            ))

    @contextmanager
    def directory(self, path):
        # Mode bits alone do not verify Darwin extended ACLs, including on
        # ancestor directories. Skip storage entirely on this platform.
        _require(sys.platform != "darwin")
        import fcntl

        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            fd = os.open(path.anchor, flags)
            stack.callback(os.close, fd)
            self._check_dir(fd, private=False)
            for index, part in enumerate(path.parts[1:], 1):
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    _require(len(path.parts) - index <= 4)
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, flags, dir_fd=fd)
                fd = child
                stack.callback(os.close, fd)
                self._check_dir(fd, private=index == len(path.parts) - 1)
            # Lock the directory, not the active inode that disappears on
            # rotation. No lock file and no wait for a competing writer.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield fd

    @staticmethod
    def _check_file(info):
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                 and info.st_uid == os.geteuid() and not info.st_mode & 0o077)

    @contextmanager
    def file(self, directory, name, *, create=False):
        flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        else:
            self._check_file(os.stat(name, dir_fd=directory, follow_symlinks=False))
        fd = os.open(name, flags, 0o600, dir_fd=directory)
        try:
            self._check_file(os.fstat(fd))
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def size(fd):
        return os.fstat(fd).st_size

    @staticmethod
    def rotate(directory, _fd):
        os.replace(_ACTIVE, _ARCHIVE, src_dir_fd=directory, dst_dir_fd=directory)

    @staticmethod
    def tail(fd, size, count):
        return os.pread(fd, count, size - count)

    @staticmethod
    def write(fd, line, _size):
        return os.write(fd, line)

    @staticmethod
    def truncate(fd, size):
        os.ftruncate(fd, size)


class _SecurityAttributes(ct.Structure):
    _fields_ = [("length", wt.DWORD), ("descriptor", ct.c_void_p), ("inherit", wt.BOOL)]


class _FileInfo(ct.Structure):
    _fields_ = [("attrs", wt.DWORD), ("created", wt.FILETIME), ("accessed", wt.FILETIME),
                ("written", wt.FILETIME), ("volume", wt.DWORD), ("size_hi", wt.DWORD),
                ("size_lo", wt.DWORD), ("links", wt.DWORD), ("index_hi", wt.DWORD),
                ("index_lo", wt.DWORD)]


class _RenameInfo(ct.Structure):
    _fields_ = [("replace", wt.BOOL), ("root", wt.HANDLE), ("name_bytes", wt.DWORD),
                ("name", wt.WCHAR * 1)]


class _Windows:
    """Use native handles because Python's Windows mode bits do not check ACLs."""

    _READ_CONTROL = 0x20000
    _FILE_READ_ATTRIBUTES = 0x80
    _OPEN_EXISTING = 3
    _CREATE_NEW = 1
    _READ_SHARE = 1
    _WRITE_SHARE = 2
    _REPARSE_POINT = 0x400
    _DIRECTORY = 0x10
    # On shared ancestors we permit read/traverse and creating siblings, but
    # not changes to existing children, ACLs, ownership or directory attributes.
    _ANCESTOR_UNSAFE = 0x520D0150
    # TrustedInstaller may own the Windows system drive root. It is never
    # accepted as owner of the diagnostics directory or either log file.
    _TRUSTED_INSTALLER = bytes.fromhex(
        "010600000000000550000000b589fb381984c2cb5c6c236d5700776ec0026487"
    )

    def __init__(self):
        k = ct.WinDLL("kernel32", use_last_error=True)
        a = ct.WinDLL("advapi32", use_last_error=True)
        ptr, dword, handle, text, boolean = ct.c_void_p, wt.DWORD, wt.HANDLE, wt.LPCWSTR, wt.BOOL

        def bind(dll, name, result, *args):
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = result, args
            return fn

        self.open = bind(k, "CreateFileW", handle, text, dword, dword, ptr, dword, dword, handle)
        self.mkdir = bind(k, "CreateDirectoryW", boolean, text, ptr)
        self.drive_type = bind(k, "GetDriveTypeW", wt.UINT, text)
        self.final_path = bind(k, "GetFinalPathNameByHandleW", dword, handle, ptr, dword, dword)
        self.volume_info = bind(k, "GetVolumeInformationByHandleW", boolean,
                                handle, ptr, dword, ptr, ptr, ptr, ptr, dword)
        self.mutex = bind(k, "CreateMutexExW", handle, ptr, text, dword, dword)
        self.wait = bind(k, "WaitForSingleObject", dword, handle, dword)
        self.release = bind(k, "ReleaseMutex", boolean, handle)
        self.close = bind(k, "CloseHandle", boolean, handle)
        self.free = bind(k, "LocalFree", ptr, ptr)
        self.info = bind(k, "GetFileInformationByHandle", boolean, handle, ptr)
        self.file_type = bind(k, "GetFileType", dword, handle)
        self.seek = bind(k, "SetFilePointerEx", boolean, handle, ct.c_int64, ptr, dword)
        self.end = bind(k, "SetEndOfFile", boolean, handle)
        self.read_bytes = bind(k, "ReadFile", boolean, handle, ptr, dword, ptr, ptr)
        self.write_bytes = bind(k, "WriteFile", boolean, handle, ptr, dword, ptr, ptr)
        self.set_info = bind(k, "SetFileInformationByHandle", boolean, handle, ct.c_int, ptr, dword)
        self.security_info = bind(a, "GetSecurityInfo", dword, handle, ct.c_int, dword, ptr, ptr, ptr, ptr, ptr)
        self.control = bind(a, "GetSecurityDescriptorControl", boolean, ptr, ptr, ptr)
        self.ace = bind(a, "GetAce", boolean, ptr, dword, ptr)
        self.sid_length = bind(a, "GetLengthSid", dword, ptr)
        self.make_sd = bind(a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", boolean, text, dword, ptr, ptr)
        sid_string = bind(a, "ConvertSidToStringSidW", boolean, ptr, ptr)
        current_process = bind(k, "GetCurrentProcess", handle)
        open_token = bind(a, "OpenProcessToken", boolean, handle, dword, ptr)
        token_info = bind(a, "GetTokenInformation", boolean, handle, ct.c_int, ptr, dword, ptr)

        token = handle()
        _require(open_token(current_process(), 8, ct.byref(token)))  # TOKEN_QUERY
        try:
            size = dword()
            token_info(token, 1, None, 0, ct.byref(size))  # TokenUser
            _require(ct.sizeof(ptr) <= size.value <= 1024)
            data = ct.create_string_buffer(size.value)
            _require(token_info(token, 1, data, size, ct.byref(size)))
            sid = ptr.from_buffer(data).value
            _require(sid)
            self.user_sid = ct.string_at(sid, self.sid_length(sid))
            user_text = wt.LPWSTR()
            _require(sid_string(sid, ct.byref(user_text)))
            try:
                self.private_sddl = f"O:{user_text.value}D:P(A;;FA;;;{user_text.value})(A;;FA;;;SY)(A;;FA;;;BA)"
            finally:
                self.free(user_text)
        finally:
            self.close(token)
        # Binary SIDs S-1-5-18 (SYSTEM) and S-1-5-32-544 (Administrators).
        self.trusted = {self.user_sid, bytes.fromhex("010100000000000512000000"),
                        bytes.fromhex("01020000000000052000000020020000")}

    @contextmanager
    def _private_attributes(self):
        sd = ct.c_void_p()
        _require(self.make_sd(self.private_sddl, 1, ct.byref(sd), None))
        try:
            attrs = _SecurityAttributes(ct.sizeof(_SecurityAttributes), sd, False)
            yield ct.byref(attrs)
        finally:
            self.free(sd)

    @staticmethod
    def _error():
        error = ct.get_last_error()
        if error in (2, 3):  # ERROR_FILE_NOT_FOUND / ERROR_PATH_NOT_FOUND
            raise FileNotFoundError
        raise OSError(error, "diagnostics storage operation failed")

    def _open(self, path, access, share, *, directory=False, create=False, attributes=None):
        # OPEN_REPARSE_POINT + BACKUP_SEMANTICS for directory handles. No handle
        # grants share-delete access while this process is using the path.
        flags = 0x00200000 | (0x02000000 if directory else 0x80)
        fd = self.open(str(path), access, share, attributes,
                       self._CREATE_NEW if create else self._OPEN_EXISTING, flags, None)
        if fd in (None, ct.c_void_p(-1).value):
            self._error()
        return fd

    def _metadata(self, handle):
        info = _FileInfo()
        _require(self.file_type(handle) == 1 and self.info(handle, ct.byref(info)))  # FILE_TYPE_DISK
        _require(not info.attrs & self._REPARSE_POINT)
        return info

    def _check_acl(self, handle, *, private, drive_root=False, profile_parent=False):
        trusted = self.trusted | {self._TRUSTED_INSTALLER} if drive_root else self.trusted
        owner, acl, sd = (ct.c_void_p() for _ in range(3))
        status = self.security_info(handle, 1, 5, ct.byref(owner), None, ct.byref(acl), None, ct.byref(sd))
        try:
            _require(status == 0 and owner.value and acl.value and sd.value)
            _require(ct.string_at(owner, self.sid_length(owner)) in trusted)
            control, revision = wt.WORD(), wt.DWORD()
            _require(self.control(sd, ct.byref(control), ct.byref(revision)))
            # A null DACL would grant everyone full access. Private objects
            # must also opt out of future inheritance from their parent.
            _require(control.value & 4 and (not private or control.value & 0x1000))
            acl_size = int.from_bytes(ct.string_at(acl.value + 2, 2), "little")
            count = int.from_bytes(ct.string_at(acl.value + 4, 2), "little")
            _require(8 <= acl_size <= 8192 and count <= 64)
            for index in range(count):
                ace = ct.c_void_p()
                _require(self.ace(acl, index, ct.byref(ace)))
                _require(acl.value + 8 <= ace.value <= acl.value + acl_size - 8)
                kind, flags, lo, hi = ct.string_at(ace, 4)
                length = lo | hi << 8
                _require(kind in (0, 1) and 16 <= length <= acl.value + acl_size - ace.value)
                if kind == 1 or (not private and flags & 8):  # DENY or INHERIT_ONLY
                    continue
                data = ct.string_at(ace.value + 4, length - 4)
                rights = int.from_bytes(data[:4], "little")
                sid = data[4:]
                _require(len(sid) == 8 + 4 * sid[1])
                if sid not in self.trusted:
                    _require(not private and (profile_parent or not rights & self._ANCESTOR_UNSAFE))
        finally:
            if sd.value:
                self.free(sd)

    @contextmanager
    def _writer_lock(self, path):
        # Global across sessions, but separate logs must not share a mutex
        # (its DACL may deny other users). The digest only names the object.
        normalized = ntpath.normcase(ntpath.normpath(path / _ACTIVE))
        suffix = sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()
        with self._private_attributes() as attrs:
            lock = self.mutex(attrs, "Global\\Buddy2api.WorkBuddyLoginDiagnostics.v1." + suffix, 0, 0x100001)
        if not lock:
            self._error()
        try:
            _require(self.wait(lock, 0) in (0, 0x80))  # WAIT_OBJECT_0 / WAIT_ABANDONED
            try:
                yield
            finally:
                self.release(lock)
        finally:
            self.close(lock)

    @contextmanager
    def directory(self, path):
        _require(re.fullmatch(r"[a-zA-Z]:\\", path.anchor) and len(str(path)) <= 230
                 and self.drive_type(path.anchor) == 3)  # DRIVE_FIXED; no UNC or remote drives
        _require(all(not part.endswith((" ", ".")) and not Path(part).is_reserved()
                     and not any(ord(c) < 32 or c in '<>:"/\\|?*' for c in part)
                     for part in path.parts[1:]))
        # User profiles can grant Modify to a sandbox group. The OS profile
        # isn't our privacy boundary. Pin every path component against rename,
        # reject reparse points and require a protected private application
        # directory below such a profile, in addition to the log dir and files.
        local = os.environ.get("LOCALAPPDATA")
        profile_path = bool(local and path == Path(local) / "Buddy2api" / "workbuddy-login-diagnostics")
        prefix = Path(path.anchor)
        with self._writer_lock(path), ExitStack() as stack:
            volume = None
            for index, part in enumerate(path.parts):
                if index:
                    prefix /= part
                private = index == len(path.parts) - 1
                access = self._READ_CONTROL | self._FILE_READ_ATTRIBUTES
                share = self._READ_SHARE | self._WRITE_SHARE
                try:
                    fd = self._open(prefix, access, share, directory=True)
                except FileNotFoundError:
                    _require(len(path.parts) - index <= 2)
                    with self._private_attributes() as attrs:
                        if not self.mkdir(str(prefix), attrs):
                            if ct.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
                                self._error()
                    fd = self._open(prefix, access, share, directory=True)
                stack.callback(self.close, fd)
                info = self._metadata(fd)
                _require(info.attrs & self._DIRECTORY)
                if index == 0:
                    # Reject substituted roots and filesystems without ACLs.
                    root, features = ct.create_unicode_buffer(16), wt.DWORD()
                    _require(0 < self.final_path(fd, root, len(root), 0) < len(root)
                             and root.value.upper() == ("\\\\?\\" + path.anchor).upper())
                    _require(self.volume_info(fd, None, 0, None, None, ct.byref(features), None, 0)
                             and features.value & 8)  # FILE_PERSISTENT_ACLS
                    volume = info.volume
                _require(info.volume == volume)
                self._check_acl(
                    fd, private=private or (profile_path and index == len(path.parts) - 2),
                    drive_root=index == 0,
                    profile_parent=profile_path and 1 < index < len(path.parts) - 2,
                )
            yield path

    @contextmanager
    def file(self, directory, name, *, create=False):
        access = 0xC0010000 | self._READ_CONTROL  # GENERIC_READ/WRITE, DELETE, READ_CONTROL
        if create:
            with self._private_attributes() as attrs:
                fd = self._open(directory / name, access, 0, create=True, attributes=attrs)
        else:
            fd = self._open(directory / name, access, 0)
        try:
            info = self._metadata(fd)
            _require(not info.attrs & self._DIRECTORY and info.links == 1)
            self._check_acl(fd, private=True)
            yield fd
        finally:
            self.close(fd)

    def size(self, fd):
        info = self._metadata(fd)
        _require(info.links == 1)
        return (info.size_hi << 32) | info.size_lo

    def rotate(self, directory, fd):
        name = str(directory / _ARCHIVE).encode("utf-16-le")
        size = ct.sizeof(_RenameInfo) + len(name)
        data = ct.create_string_buffer(size)
        info = _RenameInfo.from_buffer(data)
        info.replace = True
        info.name_bytes = len(name)
        ct.memmove(ct.addressof(data) + _RenameInfo.name.offset, name, len(name))
        if not self.set_info(fd, 3, data, size):  # FileRenameInfo
            self._error()

    def tail(self, fd, size, count):
        _require(self.seek(fd, size - count, None, 0))
        data, read = ct.create_string_buffer(count), wt.DWORD()
        _require(self.read_bytes(fd, data, count, ct.byref(read), None))
        return data.raw[:read.value]

    def write(self, fd, line, size):
        _require(self.seek(fd, size, None, 0))
        count = wt.DWORD()
        _require(self.write_bytes(fd, line, len(line), ct.byref(count), None))
        return count.value

    def truncate(self, fd, size):
        _require(self.seek(fd, size, None, 0) and self.end(fd))


@lru_cache(maxsize=1)
def _windows():
    return _Windows()


# Start once, before producers can emit. Do not retry or join from a request
# or the app lifespan; diagnostics can be lost on failure or process exit.
try:
    Thread(target=_write_pending, name="workbuddy-login-diagnostics", daemon=True).start()
except Exception:
    pass
