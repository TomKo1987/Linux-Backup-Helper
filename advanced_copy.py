import concurrent.futures
import contextlib
import errno
import os
import re
import stat as _stat_mod
import threading
from dataclasses import dataclass, field
from datetime import datetime
from collections.abc import Callable, Iterator

from drive_utils import is_local, is_smb, is_ssh, build_rsync_cmd
from state import apply_replacements, logger
from copy_worker_core import VERSION_INCOMPLETE_MARK, _mounts_below, _should_skip, _run_futures
from copy_worker_ssh import _RSYNC_DELETE_RE, _SSH_WORKERS, _mount_protect_rules, _run_capture, _rsync_excludes, _rsync_src_arg, _ssh_join
from copy_progress import STEP_COMPARE, STEP_DELETE, STEP_VERSIONS
from translations import tr

__all__ = [
    "DeletedItem", "DeleteError", "AdvancedOptionsResult", "VersionPlan",
    "make_versioned_path", "begin_version", "finalize_version", "latest_version_path",
    "resolve_restore_sources", "prune_old_versions", "find_extraneous_paths",
    "delete_paths", "apply_advanced_options", "restore_exclude_paths",
    "previous_version_target", "norm_path", "abs_excludes",
]


_VERSION_RE = re.compile(r"^(\d+) - \d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2}$")
_SSH_PREVIEW_TIMEOUT_S = 300

ConfirmFn = Callable[[str, "list[str]"], bool]
ProgressFn = Callable[[str, int, int], None]


class _Cancelled(Exception):
    pass


def _is_cancelled(cancel: "threading.Event | None") -> bool:
    return cancel is not None and cancel.is_set()


@dataclass
class DeletedItem:
    path: str
    title: str
    reason: str
    size: int = 0


@dataclass
class DeleteError:
    path: str
    title: str
    reason: str


@dataclass
class VersionPlan:
    base: str
    path: str
    keep: int
    title: str
    prune: bool = True


@dataclass
class AdvancedOptionsResult:
    tasks: list[tuple]
    deleted: list[DeletedItem] = field(default_factory=list)
    errors: list[DeleteError] = field(default_factory=list)
    version_plans: list[VersionPlan] = field(default_factory=list)
    link_dests: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _make_traversable(p: str) -> None:
    if os.access(p, os.R_OK | os.W_OK | os.X_OK):
        return
    try:
        os.chmod(p, _stat_mod.S_IMODE(os.lstat(p).st_mode) | 0o700)
    except OSError:
        pass


def _holds_mount_point(path: str) -> bool:
    with open("/proc/self/mountinfo", "rb") as table:
        return bool(_mounts_below(table.read(), os.path.realpath(path)))


def _count_units(paths: "list[str]", cancel: "threading.Event | None" = None) -> int:
    total = 0
    for p in paths:
        if _is_cancelled(cancel):
            break
        if os.path.islink(p) or not os.path.isdir(p):
            total += 1
            continue
        stack = [p]
        while stack:
            if _is_cancelled(cancel):
                return total
            current = stack.pop()
            total += 1
            try:
                with os.scandir(current) as it:
                    for e in it:
                        try:
                            is_dir = e.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = False
                        if is_dir:
                            stack.append(e.path)
                        else:
                            total += 1
            except OSError:
                continue
    return total


class _UnitCounter:
    __slots__ = ("_done", "_progress", "_step", "_total")

    def __init__(self, progress: "ProgressFn | None", step: str, paths: "list[str]",
                 cancel: "threading.Event | None") -> None:
        self._progress = progress
        self._step = step
        self._done = 0
        self._total = 0
        if progress is not None:
            progress(step, 0, 0)
            self._total = _count_units(paths, cancel)
            progress(step, 0, self._total)

    def __call__(self) -> None:
        progress = self._progress
        if progress is None:
            return
        self._done += 1
        progress(self._step, self._done, max(self._total, self._done))


def _rmtree_with_size(p: str, cancel: "threading.Event | None" = None,
                      tick: "Callable[[], None] | None" = None) -> int:
    if os.path.islink(p):
        os.remove(p)
        if tick is not None:
            tick()
        return 0
    if not os.path.isdir(p):
        try:
            fst = os.lstat(p)
            sz = fst.st_size if fst.st_nlink <= 1 else 0
        except OSError:
            sz = 0
        os.remove(p)
        if tick is not None:
            tick()
        return sz

    if _holds_mount_point(p):
        raise OSError(errno.EBUSY, tr("Contains a mounted file system — not deleted"), p)

    total = 0
    stack: list[tuple[str, bool]] = [(p, False)]
    while stack:
        current, emptied = stack.pop()
        if emptied:
            os.rmdir(current)
            if tick is not None:
                tick()
            continue
        if _is_cancelled(cancel):
            raise _Cancelled
        _make_traversable(current)
        stack.append((current, True))
        with os.scandir(current) as it:
            entries = list(it)
        for e in entries:
            if e.is_symlink():
                os.remove(e.path)
                if tick is not None:
                    tick()
            elif e.is_dir(follow_symlinks=False):
                stack.append((e.path, False))
            else:
                try:
                    fst = e.stat(follow_symlinks=False)
                    if fst.st_nlink <= 1:
                        total += fst.st_size
                except OSError:
                    pass
                os.remove(e.path)
                if tick is not None:
                    tick()
    return total


def _existing_versions(dst_abs: str) -> list[tuple[int, str]]:
    versions: list[tuple[int, str]] = []
    try:
        with os.scandir(dst_abs) as it:
            for e in it:
                if not e.is_dir(follow_symlinks=False):
                    continue
                m = _VERSION_RE.match(e.name)
                if m is not None:
                    versions.append((int(m.group(1)), e.path))
    except OSError:
        return []
    versions.sort(key=lambda v: v[0])
    return versions


def _is_complete_version(path: str) -> bool:
    return not os.path.lexists(os.path.join(path, VERSION_INCOMPLETE_MARK))


def make_versioned_path(dst_abs: str) -> str:
    versions = _existing_versions(dst_abs)
    n = (versions[-1][0] + 1) if versions else 1
    ts = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
    return os.path.join(dst_abs, f"{n:03d} - {ts}")


def begin_version(dst_abs: str) -> str:
    os.makedirs(dst_abs, exist_ok=True)
    for _ in range(50):
        path = make_versioned_path(dst_abs)
        try:
            os.mkdir(path)
        except FileExistsError:
            continue
        mark = os.path.join(path, VERSION_INCOMPLETE_MARK)
        try:
            fd = os.open(mark, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        except OSError:
            try:
                os.rmdir(path)
            except OSError:
                pass
            raise
        return path
    raise FileExistsError(dst_abs)


def _link_sources(base: str) -> list[str]:
    newest = [path for _, path in _existing_versions(base)[-1:]]
    complete = latest_version_path(base)
    return list(dict.fromkeys(newest + ([complete] if complete else [])))


def latest_version_path(base: str) -> "str | None":
    versions = _existing_versions(base)
    for _, path in reversed(versions):
        if _is_complete_version(path):
            return path
    return None


def previous_version_target(src: str, dst: str) -> "str | None":
    if not is_local(dst):
        return None
    latest = latest_version_path(os.path.abspath(os.path.expanduser(dst)))
    if latest is None:
        return None
    if src and is_local(src):
        s_abs = os.path.abspath(os.path.expanduser(src))
        if os.path.lexists(s_abs) and not os.path.isdir(s_abs):
            return os.path.join(latest, os.path.basename(s_abs))
    return latest


def _version_has_content(path: str) -> bool:
    try:
        with os.scandir(path) as it:
            return any(e.name != VERSION_INCOMPLETE_MARK for e in it)
    except OSError:
        return False


def finalize_version(plan: VersionPlan, success: bool,
                     cancel: "threading.Event | None" = None,
                     progress: "ProgressFn | None" = None) -> tuple[list[DeletedItem], list[DeleteError]]:
    mark = os.path.join(plan.path, VERSION_INCOMPLETE_MARK)
    if not os.path.isdir(plan.path):
        return [], []
    if not _version_has_content(plan.path):
        for remove, target in ((os.unlink, mark), (os.rmdir, plan.path)):
            try:
                remove(target)
            except OSError:
                pass
        return [], []
    if not success:
        logger.warning("Versioned archive [%s]: %r is incomplete and was kept for review",
                       plan.title, apply_replacements(plan.path))
        return [], []
    try:
        os.unlink(mark)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Versioned archive [%s]: could not clear marker in %r: %s",
                       plan.title, apply_replacements(plan.path), exc)
        return [], []
    if not plan.prune:
        logger.warning("Versioned archive [%s]: a source was missing or empty — old versions are kept",
                       plan.title)
        return [], []
    return prune_old_versions(plan.base, plan.keep, title=plan.title, cancel=cancel, progress=progress)


def _version_file_source(version_path: str, dst: str) -> "str | None":
    remote = not is_local(dst)
    dst_abs = dst.rstrip("/") if remote else os.path.abspath(os.path.expanduser(dst))
    name = os.path.basename(dst_abs)
    candidate = os.path.join(version_path, name)
    if not name or not os.path.lexists(candidate) or os.path.isdir(candidate):
        return None
    if not remote and os.path.lexists(dst_abs):
        return None if os.path.isdir(dst_abs) else candidate
    try:
        with os.scandir(version_path) as it:
            names = [e.name for e in it if e.name != VERSION_INCOMPLETE_MARK]
    except OSError:
        return None
    return candidate if names == [name] else None


def resolve_restore_sources(src_list: list[str], excl: dict,
                            dst_list: "list[str] | None" = None) -> tuple[list[str], dict]:
    new_src: list[str] = []
    new_excl: dict = dict(excl)
    for idx, s in enumerate(src_list):
        s_str = str(s)
        if not is_local(s_str):
            new_src.append(s_str)
            continue
        base = os.path.abspath(os.path.expanduser(s_str))
        versions = _existing_versions(base)
        if not versions:
            new_src.append(s_str)
            continue
        latest = latest_version_path(base)
        if latest is None:
            latest = versions[-1][1]
            logger.warning("Versioned archive: no complete version found for %r — restoring from the "
                           "incomplete version %r", apply_replacements(base), apply_replacements(latest))
        chosen = latest
        if dst_list is not None and idx < len(dst_list):
            chosen = _version_file_source(latest, str(dst_list[idx])) or latest
        logger.info("Versioned archive: restoring %r from %r",
                    apply_replacements(base), apply_replacements(chosen))
        new_src.append(chosen)
        names = excl.get(norm_path(s_str)) or excl.get(s_str) or excl.get(base) or []
        if names:
            new_excl[norm_path(chosen)] = list(names)
    return new_src, new_excl


def prune_old_versions(dst_abs: str, keep: int, title: str = "",
                       cancel: "threading.Event | None" = None,
                       progress: "ProgressFn | None" = None) -> tuple[list[DeletedItem], list[DeleteError]]:
    if keep <= 0:
        return [], []
    versions = _existing_versions(dst_abs)
    complete = [v for v in versions if _is_complete_version(v[1])]
    if not complete:
        return [], []
    newest_complete = complete[-1][0]
    doomed = list(complete[:max(len(complete) - keep, 0)])
    doomed += [v for v in versions if not _is_complete_version(v[1]) and v[0] < newest_complete]
    doomed.sort(key=lambda v: v[0])
    if not doomed:
        return [], []
    deleted: list[DeletedItem] = []
    errors: list[DeleteError] = []
    counter = _UnitCounter(progress, STEP_VERSIONS, [path for _, path in doomed], cancel)
    for _, path in doomed:
        if _is_cancelled(cancel):
            break
        try:
            sz = _rmtree_with_size(path, cancel, counter)
            deleted.append(DeletedItem(path=path, title=title, reason=tr("Pruned old version"), size=sz))
        except _Cancelled:
            break
        except OSError as exc:
            errors.append(DeleteError(path=path, title=title, reason=tr("Could not delete: {exc}", exc=exc)))
            logger.warning("Versioned archive: could not remove old version %r: %s", apply_replacements(path), exc)
    return deleted, errors


def find_extraneous_paths(src_abs: str, dst_abs: str, excludes: frozenset,
                          cancel: "threading.Event | None" = None,
                          progress: "ProgressFn | None" = None) -> list[str]:
    extraneous: list[str] = []
    if not os.path.isdir(src_abs) or not os.path.isdir(dst_abs):
        return extraneous

    join = os.path.join
    stack: list[str] = [""]
    checked = 0
    if progress is not None:
        progress(STEP_COMPARE, 0, 0)
    while stack:
        if _is_cancelled(cancel):
            break
        rel = stack.pop()
        d_dir = join(dst_abs, rel) if rel else dst_abs
        try:
            with os.scandir(d_dir) as it:
                entries = list(it)
        except OSError:
            continue
        checked += len(entries)
        if progress is not None:
            progress(STEP_COMPARE, checked, 0)
        for e in entries:
            if _should_skip(e.name):
                continue
            rel_path = join(rel, e.name) if rel else e.name
            s_path = join(src_abs, rel_path)
            if s_path in excludes:
                continue
            try:
                s_st = os.lstat(s_path)
            except (FileNotFoundError, NotADirectoryError):
                extraneous.append(e.path)
                continue
            except OSError as exc:
                logger.warning("Mirror delete: cannot inspect source %r (%s) — keeping %r",
                               apply_replacements(s_path), exc, apply_replacements(e.path))
                continue
            try:
                dst_is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            src_is_dir = _stat_mod.S_ISDIR(s_st.st_mode)
            if dst_is_dir and src_is_dir:
                stack.append(rel_path)
            elif dst_is_dir != src_is_dir:
                extraneous.append(e.path)

    return extraneous


@contextlib.contextmanager
def _writable_parent(path: str) -> Iterator[None]:
    parent = os.path.dirname(path)
    mode: int | None = None
    try:
        st = os.stat(parent)
        if st.st_uid == os.geteuid() and st.st_mode & 0o700 != 0o700:
            os.chmod(parent, _stat_mod.S_IMODE(st.st_mode) | 0o700)
            mode = _stat_mod.S_IMODE(st.st_mode)
    except OSError as exc:
        logger.debug("cannot unlock %r: %s", apply_replacements(parent), exc)
    try:
        yield
    finally:
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(parent, mode)


def delete_paths(paths: list[str], title: str = "", reason: str | None = None,
                 cancel: "threading.Event | None" = None,
                 progress: "ProgressFn | None" = None) -> tuple[list[DeletedItem], list[DeleteError]]:
    if reason is None:
        reason = tr("Mirror delete")
    deleted: list[DeletedItem] = []
    errors: list[DeleteError] = []
    counter = _UnitCounter(progress, STEP_DELETE, paths, cancel)
    for p in paths:
        if _is_cancelled(cancel):
            break
        try:
            try:
                p_st = os.lstat(p)
            except FileNotFoundError:
                continue
            with _writable_parent(p):
                if _stat_mod.S_ISDIR(p_st.st_mode):
                    sz = _rmtree_with_size(p, cancel, counter)
                else:
                    sz = 0 if _stat_mod.S_ISLNK(p_st.st_mode) else p_st.st_size
                    os.remove(p)
                    counter()
            deleted.append(DeletedItem(path=p, title=title, reason=reason, size=sz))
        except _Cancelled:
            break
        except OSError as exc:
            errors.append(DeleteError(path=p, title=title, reason=tr("Could not delete: {exc}", exc=exc)))
            logger.warning("Mirror delete: could not remove %r: %s", apply_replacements(p), exc)
    return deleted, errors


def abs_excludes(excl, s_norm: str, s_str: str) -> frozenset:
    if not isinstance(excl, dict):
        return frozenset()
    names = excl.get(s_norm) or excl.get(s_str) or []
    return frozenset(os.path.join(s_norm, n) for n in names)


def norm_path(path: str) -> str:
    return path if (is_smb(path) or is_ssh(path)) else os.path.abspath(os.path.expanduser(path))


def restore_exclude_paths(entry: dict) -> dict:
    details  = entry.get("details", {}) or {}
    raw_excl = details.get("exclude_paths", {})
    if not isinstance(raw_excl, dict) or not raw_excl:
        return {}

    src_paths = entry.get("source", [])
    dst_paths = entry.get("destination", [])
    if isinstance(src_paths, str):
        src_paths = [src_paths]
    if isinstance(dst_paths, str):
        dst_paths = [dst_paths]

    remapped: dict = {}
    for s, d in zip(src_paths, dst_paths, strict=False):
        if not s or not d:
            continue
        s_str = str(s)
        names = raw_excl.get(norm_path(s_str)) or raw_excl.get(s_str) or []
        if names:
            remapped[norm_path(str(d))] = list(names)
    return remapped


def _preview_ssh_mirror_delete(src: str, dst: str, excl,
                               cancel: "threading.Event | None" = None) -> "list[str] | None":
    rsync_src = _rsync_src_arg(src, cancel)
    s_key = norm_path(src)
    excludes_abs = abs_excludes(excl, s_key, src)
    rsync_excludes = _rsync_excludes(rsync_src, list(excludes_abs) if excludes_abs else None)
    protect = _mount_protect_rules(dst, cancel)
    if protect is None:
        return None
    cmd = build_rsync_cmd(rsync_src, dst, delete=True, exclude=rsync_excludes, dry_run=True,
                          protect=protect)
    res = _run_capture(cmd, _SSH_PREVIEW_TIMEOUT_S, cancel)
    if res is None:
        logger.warning("SSH mirror delete preview failed for %r \u2192 %r (timeout, cancelled or rsync unavailable)",
                       apply_replacements(src), apply_replacements(dst))
        return None
    returncode, stdout, stderr = res
    if returncode != 0:
        logger.warning(
            "SSH mirror delete preview: rsync --dry-run exited %d for %r \u2192 %r \u2014 %s",
            returncode, apply_replacements(src), apply_replacements(dst),
            (stderr or stdout or "").strip()[:300])
        return None
    deleted: list[str] = []
    for line in stdout.splitlines():
        m = _RSYNC_DELETE_RE.match(line.strip())
        if m:
            deleted.append(_ssh_join(dst, m.group(1).strip()))
    return deleted


def _resolve_ssh_mirror_delete(ssh_pairs: list[tuple[str, str]], excl, title: str,
                               confirm: "ConfirmFn | None", confirm_del: bool,
                               errors: list[DeleteError],
                               cancel: "threading.Event | None") -> bool:
    if not confirm_del:
        return True
    if confirm is None:
        logger.warning("Mirror delete [%s]: confirmation required but no interactive session — "
                       "remote deletions skipped", title)
        return False

    def _unverifiable(_s_str: str, _d_str: str) -> bool:
        if _is_cancelled(cancel):
            return False
        logger.warning(
            "Mirror delete [%s]: could not preview remote deletions for %r \u2192 %r "
            "\u2014 skipping remote --delete for this backup entry for safety",
            title, apply_replacements(_s_str), apply_replacements(_d_str))
        errors.append(DeleteError(
            path=apply_replacements(_d_str), title=title,
            reason=tr("Mirror delete skipped: the remote deletions could not be previewed")))
        return False

    if len(ssh_pairs) == 1:
        s_str, d_str = ssh_pairs[0]
        preview = _preview_ssh_mirror_delete(s_str, d_str, excl, cancel)
        if preview is None:
            return _unverifiable(s_str, d_str)
        all_deleted = preview
    else:
        results: dict[int, list[str] | None] = {}
        results_lock = threading.Lock()
        stop = threading.Event()

        def _run_one(idx: int, _s_str: str, _d_str: str) -> None:
            _preview = _preview_ssh_mirror_delete(_s_str, _d_str, excl, cancel)
            with results_lock:
                results[idx] = _preview
            if _preview is None:
                stop.set()

        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(_SSH_WORKERS, len(ssh_pairs))) as pool:
            futs = [pool.submit(_run_one, i, s, d) for i, (s, d) in enumerate(ssh_pairs)]
            _run_futures(futs, stop, "ssh mirror preview")

        all_deleted = []
        for i, (s_str, d_str) in enumerate(ssh_pairs):
            preview = results.get(i)
            if preview is None:
                return _unverifiable(s_str, d_str)
            all_deleted.extend(preview)

    if _is_cancelled(cancel):
        return False
    if not all_deleted:
        return True

    if confirm(title, all_deleted):
        return True

    logger.info("Mirror delete [%s]: remote deletion cancelled by user", title)
    return False


def _has_entries(path: str) -> bool:
    try:
        with os.scandir(path) as it:
            return next(it, None) is not None
    except OSError:
        return False


def _target_pairs(tasks: list[tuple], is_restore: bool) -> list[tuple[str, str, bool]]:
    pairs: list[tuple[str, str, bool]] = []
    for src_list, dst_list, _title, _excl, _pre, _post, details in tasks:
        src_list = [src_list] if isinstance(src_list, str) else list(src_list)
        dst_list = [dst_list] if isinstance(dst_list, str) else list(dst_list)
        if len(src_list) != len(dst_list):
            continue
        versioned = bool((details or {}).get("versioned_archive")) and not is_restore
        for s, d in zip(src_list, dst_list, strict=True):
            src, dst = norm_path(str(s)), norm_path(str(d))
            pairs.append((src, dst.rstrip("/"), versioned or not is_local(src)))
    return pairs


def _owned_elsewhere(path: str, others: list[tuple[str, str, bool]]) -> bool:
    for src, dst, keep_all in others:
        if path == dst or dst.startswith(path + os.sep):
            return True
        if not path.startswith(dst + os.sep):
            continue
        if keep_all or not _has_entries(src):
            return True
        if os.path.lexists(os.path.join(src, os.path.relpath(path, dst))):
            return True
    return False


def _overlaps_other(dst: str, own: tuple[str, str], pairs: list[tuple[str, str, bool]]) -> bool:
    mine = dst.rstrip("/")
    return any((src, other) != own and (f"{other}/".startswith(f"{mine}/") or f"{mine}/".startswith(f"{other}/"))
               for src, other, _keep in pairs)


def apply_advanced_options(tasks: list[tuple], *, confirm: "ConfirmFn | None" = None,
                           is_restore: bool = False,
                           cancel: "threading.Event | None" = None,
                           progress: "ProgressFn | None" = None) -> AdvancedOptionsResult:
    result = []
    all_deleted: list[DeletedItem] = []
    all_errors: list[DeleteError] = []
    version_plans: dict[str, VersionPlan] = {}
    previous_versions: dict[str, list[str]] = {}
    link_dests: dict[str, tuple[str, ...]] = {}
    pairs = _target_pairs(tasks, is_restore)

    for src_list, dst_list, title, excl, pre_hooks, post_hooks, details in tasks:
        if _is_cancelled(cancel):
            break
        details = details or {}
        src_list = [src_list] if isinstance(src_list, str) else list(src_list)
        dst_list = [dst_list] if isinstance(dst_list, str) else list(dst_list)
        if len(src_list) != len(dst_list):
            logger.warning("apply_advanced_options [%s]: %d source(s) vs %d destination(s) — entry skipped",
                           title, len(src_list), len(dst_list))
            all_errors.append(DeleteError(path=title, title=title,
                                          reason=tr("Source and destination count differ — entry skipped")))
            continue
        versioned = bool(details.get("versioned_archive")) and not is_restore
        mirror = bool(details.get("mirror_delete")) and not versioned and not is_restore
        if is_restore and details.get("versioned_archive"):
            src_list, excl = resolve_restore_sources(
                [str(x) for x in src_list], excl if isinstance(excl, dict) else {},
                [str(x) for x in dst_list])
        if is_restore and details.get("mirror_delete") and not details.get("versioned_archive"):
            logger.info(
                "Mirror delete [%s]: skipped during Restore (only applies to the "
                "backup destination) — restoring without deleting local files", title)
        confirm_del = bool(details.get("confirm_before_delete", True))
        try:
            max_versions = int(details.get("max_versions") or 0)
        except (TypeError, ValueError):
            max_versions = 0

        eff_dst = list(dst_list)
        dropped: set[int] = set()
        mirror_remote = False
        ssh_mirror_pairs: list[tuple[str, str]] = []

        for i, (s, d) in enumerate(zip(src_list, dst_list, strict=True)):
            if _is_cancelled(cancel):
                break
            s_str, d_str = str(s), str(d)
            s_local, d_local = is_local(s_str), is_local(d_str)

            if versioned:
                if d_local:
                    d_abs = os.path.abspath(os.path.expanduser(d_str))
                    try:
                        plan = version_plans.get(d_abs)
                        if plan is None:
                            previous_versions[d_abs] = _link_sources(d_abs)
                            plan = VersionPlan(base=d_abs, path=begin_version(d_abs),
                                               keep=max_versions, title=title)
                            version_plans[d_abs] = plan
                        elif plan.title != title:
                            plan.title = ""
                        previous = previous_versions[d_abs]
                        eff_dst[i] = plan.path
                        if s_local:
                            s_abs = os.path.abspath(os.path.expanduser(s_str))
                            if not os.path.exists(s_abs) or (os.path.isdir(s_abs) and not _has_entries(s_abs)):
                                plan.prune = False
                            elif not os.path.isdir(s_abs):
                                name = os.path.basename(s_abs)
                                eff_dst[i] = os.path.join(plan.path, name)
                                previous = [os.path.join(p, name) for p in previous]
                        if previous:
                            link_dests[eff_dst[i]] = tuple(previous)
                    except OSError as exc:
                        logger.warning(
                            "Versioned archive [%s]: could not prepare %r — destination skipped "
                            "so existing backups are never overwritten (%s)",
                            title, apply_replacements(d_abs), exc)
                        dropped.add(i)
                        all_errors.append(DeleteError(path=apply_replacements(d_abs), title=title,
                                                      reason=str(exc)))
                else:
                    logger.info(
                        "Versioned archive [%s]: destination %r is remote — skipped (local only)",
                        title, apply_replacements(d_str))
                continue

            if not mirror:
                continue

            if s_local and d_local:
                s_abs = os.path.abspath(os.path.expanduser(s_str))
                d_abs = os.path.abspath(os.path.expanduser(d_str))
                if not os.path.isdir(s_abs):
                    if not os.path.exists(s_abs):
                        logger.warning(
                            "Mirror delete [%s]: source %r missing — skipping cleanup for safety",
                            title, apply_replacements(s_abs))
                    continue
                if not _has_entries(s_abs):
                    logger.warning("Mirror delete [%s]: source %r is empty or unreadable (unmounted drive?) — "
                                   "skipping cleanup for safety", title, apply_replacements(s_abs))
                    continue
                real_src, real_dst = os.path.realpath(s_abs), os.path.realpath(d_abs)
                if os.path.commonpath([real_src, real_dst]) == real_dst:
                    logger.warning("Mirror delete [%s]: source %r lies inside the destination — skipping cleanup",
                                   title, apply_replacements(s_abs))
                    all_errors.append(DeleteError(
                        path=apply_replacements(d_abs), title=title,
                        reason=tr("Mirror delete skipped: the source lies inside the destination")))
                    continue
                excludes = abs_excludes(excl, s_abs, s_str)
                others = [p for p in pairs if (p[0], p[1]) != (s_abs, d_abs)]
                extraneous = [p for p in find_extraneous_paths(s_abs, d_abs, excludes, cancel, progress)
                              if not _owned_elsewhere(p, others)]
                if not extraneous or _is_cancelled(cancel):
                    continue
                proceed = True
                if confirm_del:
                    if confirm is None:
                        logger.warning("Mirror delete [%s]: %d item(s) pending but confirmation is required and "
                                       "no interactive session is available — deletion skipped "
                                       "(disable 'confirm before delete' for unattended mirroring)",
                                       title, len(extraneous))
                        proceed = False
                    else:
                        proceed = confirm(title, extraneous)
                if proceed and not _is_cancelled(cancel):
                    items, errs = delete_paths(extraneous, title=title, reason=tr("Mirror delete"),
                                               cancel=cancel, progress=progress)
                    all_deleted.extend(items)
                    all_errors.extend(errs)
                    logger.info("Mirror delete [%s]: removed %d item(s) from %r",
                                title, len(items), apply_replacements(d_abs))
                    for err in errs:
                        logger.warning("Mirror delete [%s]: %s: %s", title, apply_replacements(err.path), err.reason)
                else:
                    logger.info("Mirror delete [%s]: deletion cancelled by user", title)
            elif is_ssh(s_str) or is_ssh(d_str):
                ssh_mirror_pairs.append((s_str, d_str))
            else:
                logger.info("Mirror delete [%s]: SMB destinations are not supported — skipped", title)

        if any(_overlaps_other(norm_path(d), (norm_path(s), norm_path(d).rstrip("/")), pairs)
               for s, d in ssh_mirror_pairs):
            logger.warning("Mirror delete [%s]: remote destination is shared with another source — skipped", title)
            all_errors.append(DeleteError(
                path=title, title=title,
                reason=tr("Mirror delete skipped: several sources share this destination")))
            ssh_mirror_pairs = []

        if ssh_mirror_pairs and not _is_cancelled(cancel):
            if progress is not None:
                progress(STEP_COMPARE, 0, 0)
            mirror_remote = _resolve_ssh_mirror_delete(
                ssh_mirror_pairs, excl, title, confirm, confirm_del, all_errors, cancel)

        if dropped:
            src_list = [x for j, x in enumerate(src_list) if j not in dropped]
            eff_dst = [x for j, x in enumerate(eff_dst) if j not in dropped]
            if not src_list:
                continue

        result.append((src_list, eff_dst, title, excl, pre_hooks, post_hooks, mirror_remote))

    return AdvancedOptionsResult(tasks=result, deleted=all_deleted, errors=all_errors,
                                 version_plans=list(version_plans.values()), link_dests=link_dests)
