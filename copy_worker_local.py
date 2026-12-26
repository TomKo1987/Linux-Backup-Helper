import concurrent.futures
import contextlib
import errno
import os
import queue
import stat
import threading
import time
from collections.abc import Callable

from copy_progress import (
    COST_FILE, COST_SKIP, ProgressMeter, file_cost, set_stream_sink, stream_sink,
    _EntryTracker, _Flusher, _FLUSH_INTERVAL, _bump_count, _push_errors,
)
from copy_worker_core import (
    _CHUNK, _IO_BUF, _SCAN_EMIT_SECS, _SCAN_PIPE_BATCH, _LOCAL_BATCH, _PIPE_MAX_ENTRIES,
    _EUID, _O_NOATIME, _TIME_CHECK_EVERY, _SMALL_FILE_MAX, _UMASK,
    _MODE_MASK, _CAP_MODE, _CAP_OWNER, _perm_caps_for, _drop_perm_caps,
    _mtime_tolerance_ns, _source_tolerance_ns, _scale_params, _scan_dir_entries,
    _copy_workers_for, _scan_workers_for, _ensure_dir, _make_new_dir, _apply_dir_attrs, _copy_xattrs,
    _tmp_path, _silent_unlink, _write_all, _hardlink_lock, _hardlink_lookup, _hardlink_register,
    link_dest_candidates, set_link_dests, drop_stale_sidecars,
)
from state import logger
from translations import tr


_NF_MARK = "\x1f"
_LINK_UNSUPPORTED_ERRNOS = frozenset({
    errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV,
})
_FLUSH_AFTER_BYTES = 8 * 1024 * 1024


def _not_found_reason(title: str) -> str:
    base = tr("Path does not exist — skipping")
    return f"{base}{_NF_MARK}{title}" if title else base


def _entry_size(st) -> int:
    return st.st_size if isinstance(st, os.stat_result) else 0


def _do_copy(entry, cancel: threading.Event, ok_l: list, sk_l: list, er_l: list, tc: dict) -> None:
    src, dst, title, st = entry
    try:
        status, aux, sz = _copy_entry(src, dst, cancel, st)
    except Exception as exc:
        logger.error("copy %s: %s", src, exc)
        status, aux, sz = "error", str(exc), 0
    if status == "ok":
        ok_l.append((src, dst, sz))
        slot = 0
    elif status == "skip":
        sk_l.append((src, aux or tr("Up to date"), sz))
        slot = 1
    else:
        er_l.append((src, aux, 0))
        slot = 2
    if title:
        _bump_count(tc, title, slot)


_META_SAME = 0
_META_FIXED = 1
_META_FAILED = 2


def _content_matches(src: "str | None", dst: str, src_st: "os.stat_result", d: "os.stat_result", *,
                      probe: bool = True) -> bool:
    if not stat.S_ISREG(d.st_mode) or d.st_size != src_st.st_size:
        return False
    diff = abs(d.st_mtime_ns - src_st.st_mtime_ns)
    if diff == 0:
        return True
    tolerance = _mtime_tolerance_ns(dst, d, probe=probe)
    if src is not None:
        tolerance = max(tolerance, _source_tolerance_ns(src, src_st.st_dev))
    return diff <= tolerance


def _meta_diff(src_st: "os.stat_result", d: "os.stat_result") -> int:
    flags = _CAP_MODE if (src_st.st_mode ^ d.st_mode) & _MODE_MASK else 0
    if _EUID == 0 and (src_st.st_uid != d.st_uid or src_st.st_gid != d.st_gid):
        flags |= _CAP_OWNER
    return flags


def _meta_pending(dst: str, src_st: "os.stat_result", d: "os.stat_result", *, probe: bool = True) -> int:
    flags = _meta_diff(src_st, d)
    if not flags:
        return 0
    return flags & _perm_caps_for(d.st_dev, dst, probe=probe)


def _sync_meta(dst: str, src_st: "os.stat_result", d: "os.stat_result", flags: int) -> int:
    try:
        if flags & _CAP_OWNER:
            os.lchown(dst, src_st.st_uid, src_st.st_gid)
        if flags & _CAP_MODE:
            os.chmod(dst, src_st.st_mode & _MODE_MASK)
        after = os.lstat(dst)
    except OSError as exc:
        logger.debug("metadata sync %s failed: %s", dst, exc)
        return _META_FAILED
    ignored = _meta_diff(src_st, after) & flags
    if ignored:
        _drop_perm_caps(d.st_dev, ignored)
        return _META_SAME
    return _META_FIXED


def _is_up_to_date_local(dst: str, src_st: "os.stat_result",
                          dst_st: "os.stat_result | None" = None, *, probe: bool = True,
                          src: "str | None" = None) -> bool:
    try:
        d = dst_st if dst_st is not None else os.lstat(dst)
    except OSError:
        return False
    return _content_matches(src, dst, src_st, d, probe=probe) and not _meta_pending(dst, src_st, d, probe=probe)


def _is_symlink_up_to_date(dst: str, target: str) -> bool:
    try:
        return os.path.islink(dst) and os.readlink(dst) == target
    except OSError:
        return False


def _lstat_or_none(path: str) -> "os.stat_result | None":
    try:
        return os.lstat(path)
    except OSError:
        return None


def _clear_conflicting_dir(dst: str) -> bool:
    try:
        os.rmdir(dst)
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        if os.path.isdir(dst) and not os.path.islink(dst):
            logger.error("destination %s is a non-empty directory and will not be replaced: %s", dst, exc)
            return False
        return True


def _copy_symlink(src: str, dst: str) -> tuple:
    try:
        target = os.readlink(src)
    except OSError as exc:
        return "error", tr("Symlink unreadable: {err}", err=exc), 0

    dst_st = _lstat_or_none(dst)

    if _is_symlink_up_to_date(dst, target):
        return "skip", tr("Up to date"), 0

    if not _ensure_dir(os.path.dirname(dst)):
        return "error", tr("Directory could not be created"), 0

    if (dst_st is not None and stat.S_ISDIR(dst_st.st_mode)
            and not _clear_conflicting_dir(dst)):
        return "error", tr("Destination is a non-empty directory and could not be replaced"), 0

    tmp = _tmp_path(dst, ".lnk.part")
    try:
        _silent_unlink(tmp)
        os.symlink(target, tmp)
        if _EUID == 0:
            try:
                link_st = os.lstat(src)
                os.lchown(tmp, link_st.st_uid, link_st.st_gid)
            except OSError as exc:
                logger.debug("lchown %s failed: %s", tmp, exc)
        os.replace(tmp, dst)
        return "ok", dst, 0
    except OSError as exc:
        _silent_unlink(tmp)
        logger.error("symlink %s → %s: %s", src, dst, exc)
        return "error", str(exc), 0


_HAS_COPY_FILE_RANGE = hasattr(os, "copy_file_range")
_HAS_SENDFILE = hasattr(os, "sendfile")


_CFR_FALLBACK_ERRNOS = frozenset({
    errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV, errno.EINVAL,
    errno.EBADF, errno.EOVERFLOW, errno.ENODEV, errno.ENOTTY, errno.ESPIPE, errno.EPERM,
})
_FATAL_IO_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS})
_DROP_CACHE_MIN = 64 * 1024 * 1024


def _copy_loop(rfd: int, wfd: int, total: int, cancel: threading.Event) -> "tuple[int, OSError | None]":
    rem = total
    last_err: OSError | None = None
    sink = stream_sink()
    try:
        if not _HAS_COPY_FILE_RANGE:
            raise OSError(errno.ENOSYS, "copy_file_range unavailable")
        while rem > 0:
            if cancel.is_set():
                raise InterruptedError
            n = os.copy_file_range(rfd, wfd, min(rem, _CHUNK))
            if n == 0:
                break
            rem -= n
            if sink is not None:
                sink(n)
    except InterruptedError:
        raise
    except OSError as exc:
        if exc.errno not in _CFR_FALLBACK_ERRNOS:
            raise
        logger.debug("copy_file_range not supported, falling back: %s", exc)
        if sink is not None and rem < total:
            sink(rem - total)
        with contextlib.suppress(OSError):
            os.lseek(wfd, 0, os.SEEK_SET)
        with contextlib.suppress(OSError):
            os.ftruncate(wfd, 0)
        with contextlib.suppress(OSError):
            os.lseek(rfd, 0, os.SEEK_SET)
        rem = total
    if rem > 0 and _HAS_SENDFILE:
        offset = total - rem
        try:
            while rem > 0:
                if cancel.is_set():
                    raise InterruptedError
                n = os.sendfile(wfd, rfd, offset, min(rem, _CHUNK))
                if n == 0:
                    break
                rem -= n
                offset += n
                if sink is not None:
                    sink(n)
        except InterruptedError:
            raise
        except OSError as exc:
            logger.debug("sendfile fallback failed or not supported: %s", exc)
            last_err = exc
            if exc.errno in _FATAL_IO_ERRNOS:
                return total - rem, last_err
    if rem > 0:
        try:
            seek_to = total - rem
            os.lseek(rfd, seek_to, os.SEEK_SET)
            os.lseek(wfd, seek_to, os.SEEK_SET)
            buf = memoryview(bytearray(min(rem, _IO_BUF)))
            while rem > 0:
                if cancel.is_set():
                    raise InterruptedError
                n = os.readv(rfd, [buf[:min(rem, len(buf))]])
                if n == 0:
                    break
                _write_all(wfd, buf[:n])
                rem -= n
                if sink is not None:
                    sink(n)
        except InterruptedError:
            raise
        except OSError as exc:
            logger.warning("read/write fallback failed after %d/%d bytes: %s", total - rem, total, exc)
            last_err = exc
    return total - rem, last_err


_SPARSE_SLACK = 64 * 1024
_HAS_SEEK_DATA = hasattr(os, "SEEK_DATA") and hasattr(os, "SEEK_HOLE")


def _is_sparse(st: "os.stat_result") -> bool:
    return (_HAS_SEEK_DATA and st.st_size > _SPARSE_SLACK
            and st.st_blocks * 512 + _SPARSE_SLACK < st.st_size)


def _copy_extents(rfd: int, wfd: int, size: int, cancel: threading.Event, sink=None) -> None:
    pos = 0
    use_cfr = _HAS_COPY_FILE_RANGE
    while pos < size:
        try:
            start = os.lseek(rfd, pos, os.SEEK_DATA)
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                break
            raise
        end = min(os.lseek(rfd, start, os.SEEK_HOLE), size)
        while start < end:
            if cancel.is_set():
                raise InterruptedError
            if use_cfr:
                try:
                    n = os.copy_file_range(
                        rfd, wfd, min(end - start, _CHUNK), start, start)
                except OSError as exc:
                    if exc.errno not in _CFR_FALLBACK_ERRNOS:
                        raise
                    logger.debug("copy_file_range not usable for extents: %s", exc)
                    use_cfr = False
                    continue
            else:
                buf = os.pread(rfd, min(end - start, _IO_BUF), start)
                n = len(buf)
                done = 0
                while done < n:
                    w = os.pwrite(wfd, buf[done:], start + done)
                    if w == 0:
                        raise OSError(errno.EIO, "os.pwrite returned 0")
                    done += w
            if n == 0:
                raise OSError(errno.EINVAL, "source shrank during copy")
            start += n
            if sink is not None:
                sink(n)
        pos = end
    os.ftruncate(wfd, size)


def _copy_sparse_or_dense(rfd: int, wfd: int, size: int, cancel: threading.Event) -> "tuple[int, OSError | None]":
    sink = stream_sink()
    counted = [0]

    def counting_sink(n: int) -> None:
        counted[0] += n
        if sink is not None:
            sink(n)

    try:
        _copy_extents(rfd, wfd, size, cancel, counting_sink)
        return size, None
    except InterruptedError:
        raise
    except OSError as exc:
        if exc.errno in _FATAL_IO_ERRNOS:
            raise
        logger.debug("sparse copy not possible, copying densely: %s", exc)
    if sink is not None and counted[0] > 0:
        sink(-counted[0])
    for fd in (rfd, wfd):
        try:
            os.lseek(fd, 0, os.SEEK_SET)
        except OSError as exc:
            return 0, exc
    try:
        os.ftruncate(wfd, 0)
    except OSError as exc:
        logger.debug("ftruncate before dense copy failed: %s", exc)
    return _copy_loop(rfd, wfd, size, cancel)


def _close_quiet(fd: "int | None") -> None:
    if fd is not None:
        with contextlib.suppress(OSError):
            os.close(fd)


class _IncompleteCopyError(OSError):
    pass


def _link_previous(src: str, dst: str, tmp: str, src_st: "os.stat_result", dst_present: bool) -> bool:
    for prev in link_dest_candidates(dst):
        try:
            prev_st = os.lstat(prev)
            if not _content_matches(src, prev, src_st, prev_st) or _meta_pending(prev, src_st, prev_st):
                continue
            if not dst_present:
                try:
                    os.link(prev, dst)
                    return True
                except FileExistsError:
                    pass
            _silent_unlink(tmp)
            os.link(prev, tmp)
            os.replace(tmp, dst)
            return True
        except OSError as exc:
            _silent_unlink(tmp)
            if exc.errno in _LINK_UNSUPPORTED_ERRNOS:
                logger.info("hard links to the previous version are not supported here: %s", exc)
                set_link_dests(None)
                break
    return False


def _link_existing(first: str, dst: str, tmp: str, size: int) -> bool:
    try:
        first_st = os.lstat(first)
        if not stat.S_ISREG(first_st.st_mode) or first_st.st_size != size:
            return False
        _silent_unlink(tmp)
        os.link(first, tmp)
        os.replace(tmp, dst)
        _silent_unlink(tmp)
    except OSError:
        _silent_unlink(tmp)
        return False
    return True


def _relink_to_first(src: str, dst: str, src_st: "os.stat_result") -> bool:
    key = (src_st.st_dev, src_st.st_ino)
    first = _hardlink_lookup(key)
    if not first:
        _hardlink_register(key, dst)
        return False
    try:
        first_st = os.lstat(first)
        if os.path.samestat(first_st, os.lstat(dst)) or not _content_matches(src, first, src_st, first_st):
            return False
    except OSError:
        return False
    return _link_existing(first, dst, _tmp_path(dst, ".part"), src_st.st_size)


def _copy_entry(src: str, dst: str, cancel: threading.Event, st=None) -> tuple:
    if isinstance(st, os.stat_result) and st.st_nlink > 1:
        with _hardlink_lock((st.st_dev, st.st_ino)):
            return _copy_file(src, dst, cancel, st)
    return _copy_file(src, dst, cancel, st)


def _copy_file(src, dst, cancel, cached_st=None):
    if cached_st is True:
        return _copy_symlink(src, dst)
    if cached_st is None:
        try:
            cached_st = os.lstat(src)
        except OSError:
            return "error", tr("Source unreadable"), 0
        if stat.S_ISLNK(cached_st.st_mode):
            return _copy_symlink(src, dst)

    for _attempt in range(2):
        tmp = ""
        rfd = wfd = None
        success = False
        dst_side = False
        link_key = None
        try:
            if cancel.is_set():
                return "skip", tr("Cancelled"), 0
            if _attempt == 0:
                st = cached_st
            else:
                try:
                    st = os.stat(src)
                except OSError:
                    return "error", tr("Source unreadable"), 0

            if not stat.S_ISREG(st.st_mode):
                return "skip", tr("Not a regular file (device, socket or pipe)"), 0

            dst_st = _lstat_or_none(dst)

            if _attempt == 0 and dst_st is not None and _content_matches(src, dst, st, dst_st):
                if st.st_nlink > 1 and _relink_to_first(src, dst, st):
                    return "ok", dst, st.st_size
                pending = _meta_pending(dst, st, dst_st)
                if not pending:
                    return "skip", tr("Up to date"), st.st_size
                verdict = _sync_meta(dst, st, dst_st, pending)
                if verdict == _META_FIXED:
                    return "ok", dst, 0
                if verdict == _META_SAME:
                    return "skip", tr("Up to date"), st.st_size

            if not _ensure_dir(os.path.dirname(dst)):
                return "error", tr("Directory could not be created"), 0

            if (dst_st is not None and stat.S_ISDIR(dst_st.st_mode)
                    and not _clear_conflicting_dir(dst)):
                return "error", tr("Destination is a non-empty directory and could not be replaced"), 0

            tmp = _tmp_path(dst, ".part")

            if _link_previous(src, dst, tmp, st, dst_st is not None):
                success = True
                return "skip", tr("Unchanged — linked to the previous version"), st.st_size

            if st.st_nlink > 1:
                link_key = (st.st_dev, st.st_ino)
                first = _hardlink_lookup(link_key)
                if first and first != dst and _link_existing(first, dst, tmp, st.st_size):
                    success = True
                    return "ok", dst, st.st_size

            src_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if _O_NOATIME and _EUID in (0, st.st_uid):
                try:
                    rfd = os.open(src, src_flags | _O_NOATIME)
                except PermissionError:
                    rfd = os.open(src, src_flags)
            else:
                rfd = os.open(src, src_flags)

            try:
                opened_st = os.fstat(rfd)
            except OSError:
                opened_st = None
            if opened_st is not None:
                if not stat.S_ISREG(opened_st.st_mode):
                    return "skip", tr("Not a regular file (device, socket or pipe)"), 0
                if opened_st.st_size != st.st_size or opened_st.st_mtime_ns != st.st_mtime_ns:
                    st = opened_st

            dst_side = True
            tmp_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            try:
                wfd = os.open(tmp, tmp_flags, st.st_mode & 0o777)
            except FileExistsError:
                _silent_unlink(tmp)
                wfd = os.open(tmp, tmp_flags, st.st_mode & 0o777)

            if _EUID == 0:
                try:
                    os.fchown(wfd, st.st_uid, st.st_gid)
                except OSError as e:
                    logger.debug("Could not fchown %s: %s", tmp, e)
                perm = st.st_mode & 0o7777
                need_chmod = True
            else:
                perm = st.st_mode & 0o777
                need_chmod = bool(perm & _UMASK)
            if need_chmod:
                try:
                    os.fchmod(wfd, perm)
                except OSError as e:
                    logger.debug("Could not fchmod %s: %s", tmp, e)

            if st.st_size >= _SMALL_FILE_MAX:
                with contextlib.suppress(OSError):
                    os.posix_fadvise(rfd, 0, st.st_size, os.POSIX_FADV_SEQUENTIAL)

            if _is_sparse(st):
                copied, copy_err = _copy_sparse_or_dense(rfd, wfd, st.st_size, cancel)
            else:
                copied, copy_err = _copy_loop(rfd, wfd, st.st_size, cancel)
            if copied < st.st_size:
                if copy_err is not None and copy_err.errno in _FATAL_IO_ERRNOS:
                    raise copy_err
                reason = f": {copy_err}" if copy_err is not None else ""
                raise _IncompleteCopyError(
                    f"Incomplete copy: {copied}/{st.st_size} bytes written{reason}"
                )

            _copy_xattrs(rfd, wfd)

            try:
                os.utime(wfd, ns=(st.st_atime_ns, st.st_mtime_ns))
            except OSError as e:
                logger.debug("Could not preserve timestamps for %s: %s", tmp, e)

            if copied >= _DROP_CACHE_MIN:
                with contextlib.suppress(OSError):
                    os.posix_fadvise(rfd, 0, 0, os.POSIX_FADV_DONTNEED)

            closing_fd, wfd = wfd, None
            os.close(closing_fd)

            os.replace(tmp, dst)
            success = True
            drop_stale_sidecars(dst, lambda suffix: os.path.lexists(src + suffix))
            if link_key is not None:
                _hardlink_register(link_key, dst)
            return "ok", dst, copied

        except InterruptedError:
            return "skip", tr("Cancelled"), 0
        except _IncompleteCopyError as exc:
            if _attempt == 0:
                logger.debug("copy %s: %s — retrying", src, exc)
                continue
            logger.error("copy %s → %s: %s", src, dst, exc)
            return "error", str(exc), 0
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                logger.error("copy %s → %s: destination out of space", src, dst)
                return "error", tr("No space left on destination device"), 0
            if exc.errno == errno.EDQUOT:
                logger.error("copy %s → %s: disk quota exceeded", src, dst)
                return "error", tr("Disk quota exceeded on destination device"), 0
            if exc.errno == errno.EROFS:
                logger.error("copy %s → %s: destination is read-only", src, dst)
                return "error", tr("Destination filesystem is read-only"), 0
            if exc.errno == errno.EACCES:
                logger.error("copy %s → %s: permission denied (%s)", src, dst, "destination" if dst_side else "source")
                if dst_side:
                    return "error", tr("Permission denied — destination not writable"), 0
                return "error", tr("Permission denied — file not readable"), 0
            if exc.errno == errno.ENOENT and not os.path.lexists(src):
                logger.warning("copy %s: source vanished during backup", src)
                return "skip", tr("Source file vanished during backup"), 0
            if exc.errno == errno.EIO:
                logger.error("copy %s → %s: I/O error", src, dst)
                return "error", tr("I/O error — check the source or destination device"), 0
            logger.error("copy %s → %s: %s", src, dst, exc)
            return "error", str(exc), 0
        finally:
            _close_quiet(rfd)
            _close_quiet(wfd)
            if tmp and not success:
                _silent_unlink(tmp)
    return "error", tr("Copy failed after retries"), 0


class _BatchBuffer:
    __slots__ = ("_cap", "_cur", "_flusher", "_meter", "_tracker", "er", "ok", "partial", "pending", "sk", "tc", "work")

    def __init__(self, flusher: _Flusher, tracker: _EntryTracker, meter: ProgressMeter) -> None:
        self._flusher = flusher
        self._tracker = tracker
        self._meter = meter
        self.ok: list = []
        self.sk: list = []
        self.er: list = []
        self.tc: dict = {}
        self.pending = 0
        self.work = 0
        self.partial = 0
        self._cap = 0
        self._cur = 0

    def stream(self, n: int) -> None:
        if n < 0:
            back = min(-n, self._cur)
            if back:
                self._cur -= back
                self.partial -= back
                self._meter.add_inflight(-back, -back)
            return
        room = self._cap - self._cur
        if room <= 0:
            return
        if n > room:
            n = room
        self._cur += n
        self.partial += n
        self._meter.add_inflight(n, n)

    def record(self, entry, cancel: threading.Event) -> None:
        size = _entry_size(entry[3])
        self._cap = size
        self._cur = 0
        _do_copy(entry, cancel, self.ok, self.sk, self.er, self.tc)
        self.work += file_cost(size)
        self.pending += 1

    def record_skip(self, src: str, size: int, title: str, reason: str) -> None:
        self.sk.append((src, reason, size))
        if title:
            _bump_count(self.tc, title, 1)
        self.work += COST_SKIP
        self.pending += 1

    def flush(self) -> None:
        if self.ok or self.sk or self.er:
            self._flusher.push(ok=self.ok, sk=self.sk, er=self.er, work=self.work,
                               release_work=self.partial, release_size=self.partial)
            self.ok.clear()
            self.sk.clear()
            self.er.clear()
            self.work = 0
            self.partial = 0
        if self.tc:
            self._tracker.batch_update(self.tc)
            self.tc.clear()
        self.pending = 0


def _unlock_own_dir(path: str) -> bool:
    try:
        st = os.stat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != _EUID or st.st_mode & 0o700 == 0o700:
            return False
        os.chmod(path, stat.S_IMODE(st.st_mode) | 0o700)
    except OSError as exc:
        logger.debug("cannot unlock %s: %s", path, exc)
        return False
    return True


def _prepare_dst_dir(src: str, dst: str, dir_st: "os.stat_result | None",
                     attrs: list, lock: threading.Lock) -> "bool | None":
    if dir_st is None:
        try:
            root_st = os.stat(src)
        except OSError:
            return True
        if not stat.S_ISDIR(root_st.st_mode):
            return True
        if os.path.lexists(dst):
            if not _ensure_dir(dst):
                return None
            if _unlock_own_dir(dst):
                with lock:
                    attrs.append((dst, src, root_st.st_mode, root_st.st_atime_ns, root_st.st_mtime_ns,
                                  root_st.st_uid, root_st.st_gid))
            return True
        created = _make_new_dir(dst)
        if created is None:
            return None
        if created:
            with lock:
                attrs.append((dst, src, root_st.st_mode, root_st.st_atime_ns, root_st.st_mtime_ns,
                              root_st.st_uid, root_st.st_gid))
        return True
    created = _make_new_dir(dst)
    if created is not None and stat.S_ISDIR(dir_st.st_mode):
        with lock:
            attrs.append((dst, src, dir_st.st_mode, dir_st.st_atime_ns, dir_st.st_mtime_ns,
                          dir_st.st_uid, dir_st.st_gid))
    return None if created is None else True


def run_local_pipeline(tasks: list, flusher: _Flusher, tracker: _EntryTracker, *,
                       meter: ProgressMeter, cancel: threading.Event,
                       report: "Callable[[list, str, _Flusher], None]",
                       on_plan_change: "Callable[[int, int, int], None]",
                       on_scan_done: "Callable[[], None]") -> None:
    up_to_date = tr("Up to date")
    filtered_reason = tr("Filtered: lock/cache/temporary file")
    pipe_q: queue.Queue = queue.Queue()
    pipe_room = threading.Condition()
    pipe_queued = [0]
    scan_done = threading.Event()
    work_q: queue.Queue = queue.Queue()
    pend_lock = threading.Lock()
    pending = [0]
    dir_done = threading.Event()
    last_emit = [0.0]
    found = [0, 0, 0]
    missing = [0]
    copy_params = [_LOCAL_BATCH, _SCAN_PIPE_BATCH]
    copy_params_lock = threading.Lock()
    dir_attrs: list = []
    dir_attrs_lock = threading.Lock()

    def _eq(item: tuple) -> None:
        with pend_lock:
            pending[0] += 1
        work_q.put(item)

    def _dq() -> None:
        with pend_lock:
            pending[0] -= 1
            if pending[0] == 0:
                dir_done.set()

    missing_entries: list = []
    missing_counts: dict = {}
    for src, dst, title, excludes in tasks:
        if not os.path.exists(src):
            missing_entries.append((src, _not_found_reason(title), 0))
            if title:
                missing_counts.setdefault(title, [0, 0, 0, 0])[1] += 1
            missing[0] += 1
        else:
            _eq((src, dst, title, excludes, None))

    if missing_entries:
        on_plan_change(missing[0], missing[0] * COST_FILE, 0)
        flusher.push(sk=missing_entries)
        tracker.batch_update(missing_counts)

    with pend_lock:
        if pending[0] == 0:
            dir_done.set()

    def _put_batch(batch: list) -> bool:
        with pipe_room:
            while pipe_queued[0] >= _PIPE_MAX_ENTRIES:
                if cancel.is_set():
                    return False
                pipe_room.wait(0.25)
            if cancel.is_set():
                return False
            pipe_queued[0] += len(batch)
        pipe_q.put(batch)
        return True

    def _release_batch(batch: list) -> None:
        with pipe_room:
            pipe_queued[0] -= len(batch)
            pipe_room.notify_all()

    def _single_file_stat(path: str) -> "os.stat_result | None":
        try:
            if os.path.islink(path):
                return None
            st = os.stat(path)
        except OSError:
            return None
        return st if stat.S_ISREG(st.st_mode) else None

    def _scan_loop(sbuf: "_BatchBuffer") -> None:
        local_n = 0
        local_work = 0
        local_size = 0
        batch: list = []
        batch_work = 0
        batch_size = 0
        last_sfl = time.monotonic()
        while not cancel.is_set():
            try:
                _src, _dst, _title, _excl, _dir_st = work_q.get(timeout=0.1)
            except queue.Empty:
                if dir_done.is_set():
                    break
                continue

            with copy_params_lock:
                lb_now, spb = copy_params
            try:
                if _prepare_dst_dir(_src, _dst, _dir_st, dir_attrs, dir_attrs_lock) is None:
                    _push_errors(flusher, tracker, [(_dst, tr("Directory could not be created"), _title)])
                    local_n += 1
                    local_work += COST_FILE
                    continue
                filtered: list = []
                for is_dir, path, dst_path, entry_stat in _scan_dir_entries(_src, _dst, _excl, cancel, filtered):
                    if is_dir:
                        _eq((path, dst_path, _title, _excl, entry_stat))
                    elif (isinstance(entry_stat, os.stat_result) and entry_stat.st_nlink == 1
                          and _is_up_to_date_local(dst_path, entry_stat, src=path)):
                        size = entry_stat.st_size
                        sbuf.record_skip(path, size, _title, up_to_date)
                        local_n += 1
                        local_work += COST_SKIP
                        local_size += size
                        if sbuf.pending >= lb_now:
                            sbuf.flush()
                            last_sfl = time.monotonic()
                    else:
                        size = _entry_size(entry_stat)
                        cost = file_cost(size)
                        batch.append((path, dst_path, _title, entry_stat))
                        batch_work += cost
                        batch_size += size
                        local_n += 1
                        local_work += cost
                        local_size += size
                        if len(batch) >= spb:
                            if not _put_batch(batch):
                                local_n -= len(batch)
                                local_work -= batch_work
                                local_size -= batch_size
                            batch = []
                            batch_work = 0
                            batch_size = 0
                for f_path, f_size in filtered:
                    sbuf.record_skip(f_path, f_size, _title, filtered_reason)
                    local_n += 1
                    local_work += COST_SKIP
                if sbuf.pending >= lb_now:
                    sbuf.flush()
                    last_sfl = time.monotonic()
            except NotADirectoryError:
                single_st = _single_file_stat(_src)
                size = _entry_size(single_st)
                cost = file_cost(size)
                batch.append((_src, _dst, _title, single_st))
                batch_work += cost
                batch_size += size
                local_n += 1
                local_work += cost
                local_size += size
            except FileNotFoundError:
                logger.warning("scan %s: vanished during backup", _src)
                sbuf.record_skip(_src, 0, _title, tr("Source file vanished during backup"))
                local_n += 1
                local_work += COST_SKIP
            except PermissionError:
                logger.warning("scan %s: permission denied", _src)
                _push_errors(flusher, tracker, [(_src, tr("Permission denied — directory not readable"), _title)])
                local_n += 1
                local_work += COST_FILE
            except OSError as exc:
                logger.warning("scan %s: %s", _src, exc)
                _push_errors(flusher, tracker, [(_src, str(exc), _title)])
                local_n += 1
                local_work += COST_FILE
            finally:
                if sbuf.pending and time.monotonic() - last_sfl >= _FLUSH_INTERVAL:
                    sbuf.flush()
                    last_sfl = time.monotonic()
                try:
                    emit = False
                    emit_files = emit_work = emit_size = 0
                    now = time.monotonic()
                    with pend_lock:
                        if now - last_emit[0] >= _SCAN_EMIT_SECS:
                            found[0] += local_n
                            found[1] += local_work
                            found[2] += local_size
                            local_n = 0
                            local_work = 0
                            local_size = 0
                            last_emit[0] = now
                            emit_files, emit_work, emit_size = found
                            emit = True
                    if emit:
                        cur_files = emit_files + missing[0]
                        lb_new, ft_new, spb_new = _scale_params(cur_files)
                        with copy_params_lock:
                            copy_params[0] = lb_new
                            copy_params[1] = spb_new
                        flusher.set_flush_thresh(ft_new)
                        on_plan_change(cur_files, emit_work + missing[0] * COST_FILE, emit_size)
                finally:
                    _dq()

        if batch and not cancel.is_set() and _put_batch(batch):
            batch = []

        if batch:
            local_n -= len(batch)
            local_work -= batch_work
            local_size -= batch_size

        if local_n > 0 or local_work > 0:
            with pend_lock:
                found[0] += local_n
                found[1] += local_work
                found[2] += local_size

    def _scan_worker() -> None:
        sbuf = _BatchBuffer(flusher, tracker, meter)
        try:
            _scan_loop(sbuf)
        finally:
            sbuf.flush()

    def _copy_worker() -> None:
        buf = _BatchBuffer(flusher, tracker, meter)
        set_stream_sink(buf.stream)
        last_fl_t = time.monotonic()
        _file_ctr = 0

        def _fl() -> None:
            nonlocal last_fl_t, _file_ctr
            buf.flush()
            last_fl_t = time.monotonic()
            _file_ctr = 0

        try:
            while True:
                try:
                    item = pipe_q.get(timeout=0.1)
                except queue.Empty:
                    if cancel.is_set():
                        break
                    if scan_done.is_set():
                        try:
                            item = pipe_q.get_nowait()
                        except queue.Empty:
                            break
                    else:
                        if (time.monotonic() - last_fl_t) >= _FLUSH_INTERVAL:
                            _fl()
                        continue
                _release_batch(item)
                if cancel.is_set():
                    continue
                with copy_params_lock:
                    lb = copy_params[0]
                for entry in item:
                    if cancel.is_set():
                        break
                    big = _entry_size(entry[3]) >= _FLUSH_AFTER_BYTES
                    if big and buf.pending:
                        _fl()
                    buf.record(entry, cancel)
                    _file_ctr += 1
                    if big or buf.pending >= lb or (
                        _file_ctr >= _TIME_CHECK_EVERY
                        and (time.monotonic() - last_fl_t) >= _FLUSH_INTERVAL
                    ):
                        _fl()
        finally:
            _fl()
            set_stream_sink(None)

    def _run_scan() -> None:
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=scan_n) as sp:
                futs = [sp.submit(_scan_worker) for _ in range(scan_n)]
                report(futs, "scan worker", flusher)
            total_files = found[0] + missing[0]
            lb, ft, spb = _scale_params(total_files)
            with copy_params_lock:
                copy_params[0] = lb
                copy_params[1] = spb
            flusher.set_flush_thresh(ft)
            on_plan_change(total_files, found[1] + missing[0] * COST_FILE, found[2])
        finally:
            scan_done.set()
            on_scan_done()

    io_paths = [p for t in tasks for p in (t[0], t[1])]
    n_copy = _copy_workers_for(io_paths)
    scan_n = _scan_workers_for(io_paths)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1 + n_copy)
    try:
        all_futs = [pool.submit(_run_scan)] + [pool.submit(_copy_worker) for _ in range(n_copy)]
        report(all_futs, "pipeline worker", flusher)
    finally:
        pool.shutdown(wait=True)
        _apply_dir_attrs(dir_attrs)
