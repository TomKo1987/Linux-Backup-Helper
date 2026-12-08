import concurrent.futures
import contextlib
import ctypes
import errno
import os
import platform
import re
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from functools import lru_cache
from urllib.parse import urlparse

from drive_utils import is_smb, is_ssh, build_rsync_list_cmd, get_mounts, _SSH_USER_HOST_RE
from state import logger, frozen_safe_env, _current_umask
from translations import tr
from translations_backup import register_backup_translations
from ui_utils import format_size

VERSION_INCOMPLETE_MARK = ".backup-helper-incomplete"

register_backup_translations()

_CHUNK           = 32 * 1024 * 1024
_IO_BUF          =  8 * 1024 * 1024
_SMALL_FILE_MAX  =  1 * 1024 * 1024
_WORKERS         = min(12, max(4, os.cpu_count() or 4))
_SMB_WORKERS     = 10
_SMB_TIMEOUT     = 10
_SMB_LS_INDEX_TIMEOUT = 120
_SMB_FILE_SECS   = 3
_SMB_MIN_BYTES_PER_SEC = 512 * 1024
_SMB_CHUNK       = 1_000
_FLUSH_THRESH    = 2_500
_FLUSH_INTERVAL  = 0.3
_ENTRY_EMIT_SECS = 0.5
_SCAN_EMIT_SECS  = 0.5
_SCAN_PIPE_BATCH = 128
_LOCAL_BATCH     = 256
_PIPE_MAX_ENTRIES = 200_000
_MIN_FREE        = 500 * 1024 * 1024
_HDD_WORKERS     = 2


_SCALE_STEPS: tuple[tuple[int, tuple[int, int, int]], ...] = (
    (100_000, (2048, 20_000, 1024)),
    (50_000, (1024, 10_000, 512)),
    (10_000, (512, 5_000, 256)),
    (2_000, (256, 2_500, 128)),
)


def _scale_params(total: int) -> tuple[int, int, int]:
    for threshold, params in _SCALE_STEPS:
        if total >= threshold:
            return params
    return _LOCAL_BATCH, _FLUSH_THRESH, _SCAN_PIPE_BATCH


_RSYNC_DELETE_RE = re.compile(r"^deleting\s+(.+)$")
_TMP_NAME_RE = re.compile(r"\.\d+\.\d+(?:\.lnk|\.smb)?\.part\Z")

_SKIP_GLOBS: tuple[str, ...] = (
    ".lock", "lockfile", ".lck", ".parentlock",
    "SingletonLock", "SingletonCookie", "SingletonSocket",
    "Network Cache", "startupCache", "jumpListCache", "GPUCache", "ShaderCache",
    "*.sqlite-wal", "*.sqlite-shm", "*.sqlite-journal", "*.db-wal", "*.db-shm", "*.db-journal",
    "*.tmp", "*.baklz4",
    "recovery.jsonlz4", "sessionstore-backups",
    "Thumbs.db", ".DS_Store", ".quota", ".user64", ".healthcheck", ".active-update",
    VERSION_INCOMPLETE_MARK,
)


def _glob_to_regex(pattern: str) -> str:
    out: list[str] = []
    for ch in pattern:
        if ch == "*":
            out.append(".*")
        elif ch == "?":
            out.append(".")
        else:
            out.append(re.escape(ch))
    return "".join(out)


def _build_skip_matcher(globs: tuple[str, ...]):
    exact: set[str] = set()
    prefixes: list[str] = []
    suffixes: list[str] = []
    complex_globs: list[str] = []
    for g in globs:
        low = g.lower()
        body = low.strip("*")
        if "?" in low or "*" in body or not body or (low.startswith("*") and low.endswith("*")):
            complex_globs.append(g)
        elif low.startswith("*"):
            suffixes.append(body)
        elif low.endswith("*"):
            prefixes.append(body)
        else:
            exact.add(low)

    compiled_regex = (
        re.compile("|".join(f"^{_glob_to_regex(g)}\\Z" for g in complex_globs), re.I | re.S)
        if complex_globs else None
    )
    prefix_t = tuple(prefixes)
    suffix_t = tuple(suffixes)

    def matcher(name: str) -> bool:
        _low = name.lower()
        if _low in exact:
            return True
        if prefix_t and _low.startswith(prefix_t):
            return True
        if suffix_t and _low.endswith(suffix_t):
            return True
        if compiled_regex is None:
            return False
        return compiled_regex.match(name) is not None

    return matcher


_should_skip = _build_skip_matcher(_SKIP_GLOBS)


def _is_tmp_name(name: str) -> bool:
    return name.endswith(".part") and _TMP_NAME_RE.search(name) is not None


def _is_skipped_name(name: str) -> bool:
    return _is_tmp_name(name) or _should_skip(name)


_SMB_LINE_RE = re.compile(
    r"^(.+?)\s+([ADRHNSV]*)\s*(?:\(.*?\)\s*)?(\d+)"
    r"\s+(\w{3}\s+\w{3}\s+[\s\d]\d\s+[\d:]+\s*\d*)$"
)

_SMB_MTIME_RE = re.compile(
    r"^\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{1,2}):(\d{2}):(\d{2})\s+(\d{4})$"
)
_SMB_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}

_SMB_MTIME_TOLERANCE = 2


@lru_cache(maxsize=8192)
def _parse_smb_mtime(raw: str) -> int:
    m = _SMB_MTIME_RE.match(raw.strip())
    if not m:
        return -1
    mon_s, day_s, hh, mm, ss, year_s = m.groups()
    month = _SMB_MONTHS.get(mon_s)
    if month is None:
        return -1
    try:
        return int(time.mktime((
            int(year_s), month, int(day_s),
            int(hh), int(mm), int(ss), 0, 0, -1,
        )))
    except (ValueError, OverflowError):
        return -1


_SMB_DOWN_RE = re.compile(
    r"HOST IS DOWN|CONNECTION REFUSED|NO ROUTE TO HOST|NETWORK IS UNREACHABLE|CONNECTION TIMED OUT|TIMEOUT",
    re.I,
)

_NOTIFY_SEND: str | None = shutil.which("notify-send")


_BACKGROUND_NICE = 10
_BACKGROUND_IOPRIO_LEVEL = 6
_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_BE = 2
_IOPRIO_CLASS_SHIFT = 13
_IOPRIO_SET_NR: dict[str, int] = {
    "x86_64": 251, "aarch64": 30, "riscv64": 30, "i386": 289, "i686": 289, "armv7l": 314,
}


def lower_priority() -> None:
    tid = threading.get_native_id()
    with contextlib.suppress(OSError, AttributeError):
        current = os.getpriority(os.PRIO_PROCESS, tid)
        if current < _BACKGROUND_NICE:
            os.setpriority(os.PRIO_PROCESS, tid, _BACKGROUND_NICE)
    number = _IOPRIO_SET_NR.get(platform.machine())
    if number is None:
        return
    value = (_IOPRIO_CLASS_BE << _IOPRIO_CLASS_SHIFT) | _BACKGROUND_IOPRIO_LEVEL
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None, use_errno=True).syscall(number, _IOPRIO_WHO_PROCESS, tid, value)


class SleepInhibitor:
    __slots__ = ("_held",)

    def __init__(self) -> None:
        self._held: list = []

    def acquire(self, reason: str) -> None:
        if self._held:
            return
        try:
            from PyQt6.QtDBus import QDBusConnection, QDBusInterface
            bus = QDBusConnection.systemBus()
            if not bus.isConnected():
                return
            iface = QDBusInterface("org.freedesktop.login1", "/org/freedesktop/login1",
                                   "org.freedesktop.login1.Manager", bus)
            if not iface.isValid():
                return
            reply = iface.call("Inhibit", "sleep:shutdown", "Backup Helper", reason, "block")
            arguments = reply.arguments()
            if arguments:
                self._held = [iface, reply, arguments[0]]
        except Exception as exc:
            logger.debug("sleep inhibitor unavailable: %s", exc)

    def release(self) -> None:
        self._held = []


def _notify(title: str, body: str, urgency: str = "normal") -> None:
    if not _NOTIFY_SEND:
        return
    expire_time = "0" if urgency == "critical" else "-1"
    try:
        proc = subprocess.Popen(
            [_NOTIFY_SEND, f"--urgency={urgency}", f"--expire-time={expire_time}", "--app-name=Backup Helper",
             "--icon=drive-harddisk", title, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            start_new_session=True, env=frozen_safe_env())
    except OSError:
        return
    threading.Thread(target=proc.wait, name="notify-reaper", daemon=True).start()


def _nearest_existing(path: str) -> str:
    probe = path
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        probe = "" if parent == probe else parent
    return probe


def _check_destination_space(tasks: list[tuple]) -> list[str]:
    checked: set[str] = set()
    warnings: list[str] = []
    for _src, dst_raw, _title, *_ in tasks:
        dsts = dst_raw if isinstance(dst_raw, (list, tuple)) else (dst_raw,)
        for raw in dsts:
            dst = str(raw).strip()
            if not dst or is_smb(dst) or is_ssh(dst):
                continue
            path = os.path.abspath(os.path.expanduser(dst))
            if path in checked:
                continue
            checked.add(path)
            probe = _nearest_existing(path)
            if not probe:
                continue
            try:
                usage = shutil.disk_usage(probe)
                if usage.free < _MIN_FREE:
                    free_mb = usage.free // (1024 * 1024)
                    warnings.append(
                        tr("• {dst!r}  —  only {free_mb:,} MB free", dst=path, free_mb=free_mb)
                    )
            except OSError as exc:
                logger.debug("_check_destination_space: cannot check %r: %s", path, exc)
    return warnings


_CACHE_MISS = object()
_O_NOATIME  = getattr(os, "O_NOATIME", 0)
_PID        = os.getpid()
_EUID       = os.geteuid()
_tls        = threading.local()
_TIME_CHECK_EVERY = 32
_SEEN_DIRS_TLS_MAX = 4096
_seen_dirs_global: set[str] = set()
_seen_dirs_lock = threading.Lock()


def _find_ram_dir() -> str | None:
    for cand in (os.environ.get("XDG_RUNTIME_DIR", ""), f"/run/user/{os.getuid()}", "/dev/shm"):
        if cand and os.path.isdir(cand) and os.access(cand, os.W_OK | os.X_OK):
            return cand
    return None


_SHM_DIR: str | None = _find_ram_dir()

_smb_procs: dict[int, subprocess.Popen] = {}
_smb_procs_lock = threading.Lock()


def _scan_dir_entries(src: str, dst: str, excl: frozenset, cancel: threading.Event,
                      filtered: "list[tuple[str, int]] | None" = None):
    skip     = _should_skip
    is_set   = cancel.is_set
    has_excl = bool(excl)
    tmp_re   = _TMP_NAME_RE
    dst_pre  = dst if dst.endswith(os.sep) else dst + os.sep
    with os.scandir(src) as it:
        for e in it:
            if is_set():
                break
            name = e.name
            tmp = name.endswith(".part") and tmp_re.search(name) is not None
            if tmp or skip(name):
                if filtered is not None and not tmp:
                    try:
                        filtered.append((e.path, 0 if e.is_dir(follow_symlinks=False)
                                         else e.stat(follow_symlinks=False).st_size))
                    except OSError:
                        filtered.append((e.path, 0))
                continue
            path = e.path
            if has_excl and path in excl:
                continue
            try:
                if e.is_symlink():
                    yield False, path, dst_pre + name, True
                    continue
                if e.is_dir(follow_symlinks=False):
                    try:
                        dir_st = e.stat(follow_symlinks=False)
                    except OSError:
                        dir_st = None
                    yield True, path, dst_pre + name, dir_st
                    continue
                if not e.is_file(follow_symlinks=False):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    st = None
            except OSError:
                continue
            yield False, path, dst_pre + name, st


_hardlinks: dict[tuple[int, int], str] = {}
_hardlinks_lock = threading.Lock()


def _hardlink_lookup(key: tuple[int, int]) -> str:
    with _hardlinks_lock:
        return _hardlinks.get(key, "")


def _hardlink_register(key: tuple[int, int], dst: str) -> None:
    with _hardlinks_lock:
        _hardlinks.setdefault(key, dst)


_link_dests: dict[str, str] = {}
_link_dests_lock = threading.Lock()


def set_link_dests(mapping: "dict[str, str] | None") -> None:
    with _link_dests_lock:
        _link_dests.clear()
        if mapping:
            _link_dests.update(mapping)


def link_dest_candidate(dst: str) -> "str | None":
    if not _link_dests:
        return None
    with _link_dests_lock:
        for root, prev in _link_dests.items():
            if dst == root:
                return prev
            if dst.startswith(root + os.sep):
                return os.path.join(prev, dst[len(root) + 1:])
    return None


def _reset_dir_caches() -> None:
    with _seen_dirs_lock:
        _seen_dirs_global.clear()
    with _hardlinks_lock:
        _hardlinks.clear()
    with _mtime_tol_lock:
        _mtime_tol_cache.clear()
        _src_tol_cache.clear()
    with _perm_caps_lock:
        _perm_caps.clear()
    _dev_rotational.cache_clear()
    rsync_available.cache_clear()


_UMASK = _current_umask()

_MODE_MASK = 0o7777 if _EUID == 0 else 0o777
_CAP_MODE = 1
_CAP_OWNER = 2
_CAP_ALL = _CAP_MODE | _CAP_OWNER
_PROBE_MODES = (0o640, 0o604)
_PROBE_OWNER_ID = 1

_FS_WITHOUT_POSIX_MODE: dict[int, str] = {
    0x4D44: "msdos", 0x2011BAB0: "exfat", 0x5346544E: "ntfs", 0x7366746E: "ntfs3",
    0xFF534D42: "cifs", 0xFE534D42: "smb2", 0x517B: "smb", 0x4244: "hfs", 0x482B: "hfsplus",
    0x15013346: "udf", 0x9660: "iso9660", 0x01021997: "9p", 0x786F4256: "vboxsf",
}
_STATFS_BUF_SIZE = 256

_perm_caps: dict[int, int] = {}
_perm_caps_lock = threading.Lock()

_MTIME_UNITS_NS: tuple[int, ...] = (2_000_000_000, 1_000_000_000, 10_000_000, 1_000, 100)
_MTIME_PROBE_NS = 1_700_000_001_123_456_789
_MTIME_TOL_UNKNOWN = -1
_mtime_tol_cache: dict[int, int] = {}
_src_tol_cache: dict[int, int] = {}
_mtime_tol_lock = threading.Lock()

_FS_MTIME_TOLERANCE_NS: dict[int, int] = {
    0x4D44: 2_000_000_000, 0x2011BAB0: 10_000_000, 0x5346544E: 100, 0x7366746E: 100,
    0x482B: 1_000_000_000,
}

_NETWORK_FS_MAGIC = frozenset({
    0x6969, 0xFF534D42, 0xFE534D42, 0x517B, 0x65735546, 0x01021997, 0x786F4256,
    0x00C36400, 0x5346414F, 0x0BD00BD0, 0x47504653, 0x564C, 0x73757245, 0x7461636F,
    0x01161970,
})


def _heuristic_mtime_tolerance_ns(dst_ns: int) -> int:
    for unit, tolerance in ((1_000_000_000, 2_000_000_000), (10_000_000, 10_000_000),
                            (1_000, 1_000), (100, 100)):
        if dst_ns % unit == 0:
            return tolerance
    return 0


def _open_probe(directory: str, suffix: str = "") -> "tuple[int, str] | None":
    probe = os.path.join(directory or ".", f".bh-probe.{_PID}.{threading.get_ident()}{suffix}")
    try:
        return os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), probe
    except OSError:
        return None


def _probe_mtime_tolerance_ns(directory: str) -> int:
    opened = _open_probe(directory)
    if opened is None:
        return _MTIME_TOL_UNKNOWN
    fd, probe = opened
    try:
        os.utime(fd, ns=(_MTIME_PROBE_NS, _MTIME_PROBE_NS))
        got = os.fstat(fd).st_mtime_ns
    except OSError:
        return _MTIME_TOL_UNKNOWN
    finally:
        os.close(fd)
        _silent_unlink(probe)
    if got == _MTIME_PROBE_NS:
        return 0
    for unit in _MTIME_UNITS_NS:
        if got % unit == 0:
            return unit
    return 1_000_000_000


def _mtime_tolerance_ns(dst: str, dst_st: "os.stat_result", *, probe: bool = True) -> int:
    dev = dst_st.st_dev
    with _mtime_tol_lock:
        cached = _mtime_tol_cache.get(dev)
    if cached is not None:
        return cached
    if probe:
        probed = _probe_mtime_tolerance_ns(os.path.dirname(dst))
        if probed != _MTIME_TOL_UNKNOWN:
            with _mtime_tol_lock:
                return _mtime_tol_cache.setdefault(dev, probed)
    return _heuristic_mtime_tolerance_ns(dst_st.st_mtime_ns)


def _source_tolerance_ns(src: str, dev: int) -> int:
    with _mtime_tol_lock:
        cached = _src_tol_cache.get(dev)
    if cached is not None:
        return cached
    tolerance = _FS_MTIME_TOLERANCE_NS.get(_fs_magic(src), 0)
    with _mtime_tol_lock:
        return _src_tol_cache.setdefault(dev, tolerance)


@lru_cache(maxsize=1)
def _get_statfs() -> Callable[..., int] | None:
    try:
        fn = ctypes.CDLL(None, use_errno=True).statfs
        fn.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        fn.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return fn


def _fs_magic(path: str) -> int:
    fn = _get_statfs()
    if not fn:
        return -1
    buf = ctypes.create_string_buffer(_STATFS_BUF_SIZE)
    if fn(os.fsencode(path), buf) != 0:
        return -1
    return ctypes.c_long.from_buffer(buf).value & 0xFFFFFFFF


def _fchmod_sticks(fd: int, mode: int) -> bool:
    try:
        os.fchmod(fd, mode)
        return stat.S_IMODE(os.fstat(fd).st_mode) == mode
    except OSError:
        return False


def _probe_perm_caps(directory: str) -> int:
    opened = _open_probe(directory, ".p")
    if opened is None:
        return -1
    fd, probe = opened
    caps = 0
    try:
        if all(_fchmod_sticks(fd, mode) for mode in _PROBE_MODES):
            caps |= _CAP_MODE
        if _EUID != 0:
            caps |= _CAP_OWNER
        else:
            with contextlib.suppress(OSError):
                os.fchown(fd, _PROBE_OWNER_ID, _PROBE_OWNER_ID)
                st = os.fstat(fd)
                if st.st_uid == _PROBE_OWNER_ID and st.st_gid == _PROBE_OWNER_ID:
                    caps |= _CAP_OWNER
    finally:
        os.close(fd)
        _silent_unlink(probe)
    return caps


def _perm_caps_for(dev: int, path: str, *, probe: bool = True) -> int:
    caps = _perm_caps.get(dev)
    if caps is not None:
        return caps
    name = _FS_WITHOUT_POSIX_MODE.get(_fs_magic(path))
    if name is not None:
        caps = 0
        logger.debug("filesystem %s does not store POSIX permissions — permission sync disabled", name)
    else:
        caps = _CAP_ALL
        if probe:
            probed = _probe_perm_caps(os.path.dirname(path))
            if probed >= 0:
                caps = probed
                if caps != _CAP_ALL:
                    logger.debug("destination of %s keeps no mode/owner changes (caps=%d)", path, caps)
    with _perm_caps_lock:
        return _perm_caps.setdefault(dev, caps)


def _drop_perm_caps(dev: int, lost: int) -> None:
    with _perm_caps_lock:
        _perm_caps[dev] = _perm_caps.get(dev, _CAP_ALL) & ~lost


@lru_cache(maxsize=1)
def _get_syncfs() -> Callable[..., int] | None:
    try:
        fn = ctypes.CDLL(None, use_errno=True).syncfs
        fn.argtypes = [ctypes.c_int]
        fn.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return fn


def sync_destinations(paths: Iterable[str]) -> list[tuple[str, str]]:
    failures: list[tuple[str, str]] = []
    seen_dev: set[int] = set()
    fallback_needed = False
    for raw in paths:
        probe = _nearest_existing(raw)
        if probe and not os.path.isdir(probe):
            probe = os.path.dirname(probe)
        if not probe:
            continue
        try:
            fd = os.open(probe, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        try:
            dev = os.fstat(fd).st_dev
            if dev in seen_dev:
                continue
            seen_dev.add(dev)
            fn = _get_syncfs()
            if not fn:
                fallback_needed = True
            elif fn(fd) != 0:
                err = ctypes.get_errno()
                if err in (errno.ENOSYS, errno.EINVAL, errno.EBADF, errno.EOPNOTSUPP):
                    fallback_needed = True
                else:
                    failures.append((probe, os.strerror(err)))
        except OSError:
            pass
        finally:
            os.close(fd)
    if fallback_needed:
        with contextlib.suppress(OSError):
            os.sync()
    return failures


@lru_cache(maxsize=32)
def _dev_rotational(dev: int) -> bool:
    if os.major(dev) == 0:
        return False
    base = f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}"
    for rel in ("queue/rotational", "../queue/rotational"):
        try:
            with open(f"{base}/{rel}", encoding="ascii") as fh:
                return fh.read().strip() == "1"
        except OSError:
            continue
    return False


def _block_dev_for(path: str, st_dev: int) -> int:
    if os.major(st_dev) != 0:
        return st_dev
    real = os.path.realpath(path)
    best_len = -1
    source = ""
    for device, mount in get_mounts():
        root = mount.rstrip("/")
        if (real == mount or real.startswith(root + "/")) and len(root) > best_len:
            best_len = len(root)
            source = device
    if not source.startswith("/dev/"):
        return 0
    try:
        return os.stat(source).st_rdev
    except OSError:
        return 0


def _copy_workers_for(paths: Iterable[str]) -> int:
    checked: set[int] = set()
    for path in paths:
        probe = _nearest_existing(path)
        if not probe:
            continue
        try:
            st_dev = os.stat(probe).st_dev
        except OSError:
            continue
        if st_dev in checked:
            continue
        checked.add(st_dev)
        if _dev_rotational(_block_dev_for(probe, st_dev)):
            return _HDD_WORKERS
    return _WORKERS


def _scan_workers_for(paths: Iterable[str]) -> int:
    checked: set[str] = set()
    for path in paths:
        probe = _nearest_existing(path)
        if not probe or probe in checked:
            continue
        checked.add(probe)
        if _fs_magic(probe) in _NETWORK_FS_MAGIC:
            return _WORKERS
    return 1


def _tmp_path(dst: str, suffix: str) -> str:
    tag = f".{_PID}.{threading.get_ident()}{suffix}"
    if len(dst) - dst.rfind("/") - 1 <= 55:
        return dst + tag
    parent, base = os.path.split(dst)
    room = 255 - len(tag.encode())
    raw = os.fsencode(base)
    if len(raw) > room:
        base = os.fsdecode(raw[:max(room, 1)])
    return os.path.join(parent, base + tag) if parent else base + tag


def _ensure_dir(path: str) -> bool:
    if not path:
        return True
    try:
        seen: set = _tls.seen_dirs
    except AttributeError:
        seen = _tls.seen_dirs = set()
    if path in seen:
        return True
    if len(seen) >= _SEEN_DIRS_TLS_MAX:
        seen.clear()
    with _seen_dirs_lock:
        if path in _seen_dirs_global:
            seen.add(path)
            return True
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        logger.error("mkdir %s: %s", path, exc)
        return False
    with _seen_dirs_lock:
        _seen_dirs_global.add(path)
    seen.add(path)
    return True


def _make_new_dir(path: str) -> "bool | None":
    for _attempt in range(4):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            try:
                existing = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.error("lstat %s: %s", path, exc)
                return None
            if stat.S_ISDIR(existing.st_mode):
                if existing.st_mode & 0o700 != 0o700:
                    try:
                        os.chmod(path, stat.S_IMODE(existing.st_mode) | 0o700)
                    except OSError as exc:
                        logger.debug("chmod %s failed: %s", path, exc)
                return False
            try:
                os.unlink(path)
            except OSError as exc:
                logger.error("cannot replace %s with a directory: %s", path, exc)
                return None
            continue
        except FileNotFoundError:
            parent = os.path.dirname(path.rstrip("/"))
            if not parent or parent == path or not _ensure_dir(parent):
                return None
            continue
        except OSError as exc:
            logger.error("mkdir %s: %s", path, exc)
            return None
        with _seen_dirs_lock:
            _seen_dirs_global.add(path)
        return True
    return None


_HAS_XATTR = hasattr(os, "listxattr") and hasattr(os, "setxattr") and hasattr(os, "getxattr")


def _copy_dir_xattrs(src: str, dst: str) -> None:
    if not _HAS_XATTR:
        return
    try:
        names = os.listxattr(src, follow_symlinks=False)
    except OSError:
        return
    for name in names:
        try:
            value = os.getxattr(src, name, follow_symlinks=False)
            with contextlib.suppress(OSError):
                if os.getxattr(dst, name, follow_symlinks=False) == value:
                    continue
            os.setxattr(dst, name, value, follow_symlinks=False)
        except OSError as exc:
            logger.debug("xattr %s of %s not copied: %s", name, src, exc)


def _apply_dir_attrs(entries: list[tuple[str, str, int, int, int, int, int]]) -> None:
    for path, src, mode, atime_ns, mtime_ns, uid, gid in sorted(
            entries, key=lambda e: e[0].count("/"), reverse=True):
        try:
            current = os.lstat(path)
        except OSError as exc:
            logger.debug("lstat %s failed: %s", path, exc)
            continue
        _copy_dir_xattrs(src, path)
        chowned = False
        if _EUID == 0 and (current.st_uid != uid or current.st_gid != gid):
            try:
                os.chown(path, uid, gid, follow_symlinks=False)
                chowned = True
            except OSError as exc:
                logger.debug("chown %s failed: %s", path, exc)
        want_mode = mode & 0o7777
        if chowned or stat.S_IMODE(current.st_mode) != want_mode:
            try:
                os.chmod(path, want_mode)
            except OSError as exc:
                logger.debug("chmod %s failed: %s", path, exc)
        if current.st_mtime_ns != mtime_ns:
            try:
                os.utime(path, ns=(atime_ns, mtime_ns))
            except OSError as exc:
                logger.debug("utime %s failed: %s", path, exc)


def _format_unit(value: float) -> str:
    return format_size(value, 2)


@lru_cache(maxsize=1)
def rsync_available() -> bool:
    return shutil.which("rsync") is not None


_RSYNC_ERROR_TAIL = 5
_RSYNC_LIST_TIMEOUT = 20
_RSYNC_GLOB_CHARS = re.compile(r"([\\*?\[])")
_LIKELY_FILE_TAIL_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_SSH_URL_RE = re.compile(r"^(ssh://(?:[^@/]+@)?[^/]+)(/.*)?$")
_RSYNC_LIST_LINE_RE = re.compile(
    r"^([dl\-cbps])[rwxsStT\-]{9}\s+[\d,.]+\s+\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s(.*)$"
)


def _ssh_join(dst_spec: str, rel_path: str) -> str:
    base = dst_spec.rstrip("/")
    rel = rel_path.lstrip("/")
    return f"{base}/{rel}" if rel else base


def _rsync_escape_component(name: str) -> str:
    return _RSYNC_GLOB_CHARS.sub(r"\\\1", name)


def _ssh_split(spec: str) -> tuple[str, str]:
    m = _SSH_URL_RE.match(spec)
    if m:
        return m.group(1), (m.group(2) or "")
    m = _SSH_USER_HOST_RE.match(spec)
    if m:
        path = m.group("rpath")
        return spec[:len(spec) - len(path)], path
    return spec, ""


def _relativize_excludes(raw_excludes: "list | None", base_dir: str, *,
                         split_fn=None) -> list[str]:
    patterns: list[str] = []
    if not raw_excludes:
        return patterns
    for ex in raw_excludes:
        ex_path = split_fn(ex)[1] if split_fn else ex
        if not ex_path:
            continue
        try:
            rel = os.path.relpath(ex_path, base_dir)
        except ValueError:
            continue
        if rel in (os.curdir, os.pardir) or rel.startswith(os.pardir + os.sep):
            continue
        escaped = "/".join(_rsync_escape_component(p) for p in rel.split(os.sep))
        patterns.append("/" + escaped)
    return patterns


def _rsync_ci_pattern(pattern: str) -> str:
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isascii() and c.isalpha() else c for c in pattern)


_RSYNC_SKIP_PATTERNS: tuple[str, ...] = tuple(_rsync_ci_pattern(g) for g in _SKIP_GLOBS)


def _rsync_excludes(src: str, raw_excludes: "list | None") -> "list | None":
    skip = list(_RSYNC_SKIP_PATTERNS)
    if is_ssh(src):
        _prefix, remote_root = _ssh_split(src)
        base_dir = (remote_root.rstrip("/") if remote_root.endswith("/")
                    else os.path.dirname(remote_root.rstrip("/") or remote_root))
        return _relativize_excludes(raw_excludes, base_dir, split_fn=_ssh_split) + skip
    base_dir = src.rstrip("/") if src.endswith("/") else os.path.dirname(src.rstrip("/") or src)
    return _relativize_excludes(raw_excludes, base_dir) + skip


def _run_capture(cmd: list[str], timeout: float,
                 cancel: "threading.Event | None" = None) -> "tuple[int, str, str] | None":
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=frozen_safe_env())
    except OSError as exc:
        logger.debug("_run_capture: cannot launch %s: %s", cmd[0], exc)
        return None
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=0.25)
            return proc.returncode, out or "", err or ""
        except subprocess.TimeoutExpired:
            if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                proc.kill()
                proc.communicate()
                return None


def _rsync_list(spec: str, cancel: "threading.Event | None" = None) -> "list[tuple[str, str]] | None":
    if not rsync_available():
        return None
    res = _run_capture(build_rsync_list_cmd(spec), _RSYNC_LIST_TIMEOUT, cancel)
    if res is None:
        return None
    rc, out, err = res
    if rc != 0:
        logger.debug("rsync --list-only %r failed (exit %d): %s", spec, rc, err.strip()[:200])
        return None
    entries: list[tuple[str, str]] = []
    for line in out.splitlines():
        m = _RSYNC_LIST_LINE_RE.match(line)
        if m:
            name = m.group(2)
            if m.group(1) == "l":
                name = name.split(" -> ", 1)[0]
            entries.append((m.group(1), name))
    return entries


def _remote_kind(spec: str, cancel: "threading.Event | None" = None) -> "str | None":
    entries = _rsync_list(spec.rstrip("/"), cancel)
    if not entries:
        return None
    kind = entries[0][0]
    if kind == "d":
        return "dir"
    if kind == "l":
        probe = _rsync_list(spec.rstrip("/") + "/", cancel)
        return "dir" if probe and probe[0][0] == "d" else "file"
    return "file"


def _ssh_dir_is_empty(src_dir: str, cancel: "threading.Event | None" = None) -> "bool | None":
    entries = _rsync_list(src_dir.rstrip("/") + "/", cancel)
    if entries is None:
        return None
    return not any(name != "." for _kind, name in entries)


def _rsync_src_arg(src: str, cancel: "threading.Event | None" = None) -> str:
    if src.endswith("/"):
        return src
    if is_ssh(src):
        kind = _remote_kind(src, cancel)
        if kind is None:
            tail = src.rstrip("/").rsplit("/", 1)[-1]
            kind = "file" if _LIKELY_FILE_TAIL_RE.search(tail) else "dir"
        return f"{src}/" if kind == "dir" else src
    return f"{src}/" if os.path.isdir(src) else src


_SMB_STATUS_TOKEN_RE = re.compile(r"NT_STATUS_[A-Z0-9_]+")
_SMB_DOWN_STATUS = frozenset({
    "NT_STATUS_HOST_UNREACHABLE", "NT_STATUS_IO_TIMEOUT", "NT_STATUS_CONNECTION_REFUSED",
    "NT_STATUS_NETWORK_UNREACHABLE", "NT_STATUS_CONNECTION_RESET", "NT_STATUS_CONNECTION_DISCONNECTED",
})


def _is_unreachable(err: str) -> bool:
    codes = _SMB_STATUS_TOKEN_RE.findall(err.upper())
    if codes:
        return any(c in _SMB_DOWN_STATUS for c in codes)
    return bool(_SMB_DOWN_RE.search(err))


_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def _parse_smb(url: str) -> tuple[str, str, str]:
    u = url.replace("\\", "/")
    m = _URL_SCHEME_RE.match(u)
    if m:
        u = u[m.end():]
    netloc, _, path = u.partition("/")
    host = urlparse("//" + netloc).hostname or netloc
    parts = [x for x in path.split("/") if x]
    return host, (parts[0] if parts else ""), "/".join(parts[1:])


def _q(s: str) -> str:
    return s.replace("\n", "").replace("\r", "").replace("\\", "/").replace('"', '\\"')


def _run_futures(futs: list, cancel: threading.Event, tag: str = "worker") -> None:
    cancelled = False
    for fut in concurrent.futures.as_completed(futs):
        if not cancelled and cancel.is_set():
            cancelled = True
            for f in futs:
                f.cancel()
        try:
            fut.result()
        except concurrent.futures.CancelledError:
            pass
        except Exception as exc:
            logger.error("%s: %s", tag, exc)


def _silent_unlink(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _write_all(fd: int, data: "bytes | bytearray | memoryview") -> None:
    view = memoryview(data)
    total = len(view)
    written = 0
    while written < total:
        n = os.write(fd, view[written:])
        if n == 0:
            raise OSError("os.write returned 0")
        written += n
