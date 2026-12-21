import atexit
import contextlib
import errno
import fcntl
import os
import threading

from state import _CONFIG_DIR, _USER, logger


_LOCK_PATH = _CONFIG_DIR / f"backup-helper-{_USER}.lock"

_lock_fd: int | None = None
_state_lock = threading.Lock()
_atexit_registered = False


def acquire_backup_lock() -> bool:
    global _lock_fd, _atexit_registered
    with _state_lock:
        if _lock_fd is not None:
            return False

        try:
            _LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(_LOCK_PATH), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as exc:
            logger.warning("backup_lock: could not open lock file: %s", exc)
            return True

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return False
            logger.warning("backup_lock: unexpected flock error: %s", exc)
            return True

        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())

        _lock_fd = fd
        if not _atexit_registered:
            _atexit_registered = True
            atexit.register(release_backup_lock)
        return True


def release_backup_lock() -> None:
    global _lock_fd
    with _state_lock:
        fd, _lock_fd = _lock_fd, None
    if fd is None:
        return
    with contextlib.suppress(OSError):
        os.close(fd)


def backup_lock_holder_pid() -> int | None:
    try:
        raw = _LOCK_PATH.read_text(encoding="utf-8", errors="replace").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None
