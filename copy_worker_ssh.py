import collections
import concurrent.futures
import contextlib
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from copy_progress import COST_REMOTE_TASK, ProgressMeter, _EntryTracker, _Flusher
from copy_worker_core import _SKIP_GLOBS, _KILL_GRACE_S, _child_procs, _child_procs_lock, _mounts_below, link_dest_candidates
from drive_utils import is_local, is_ssh, build_rsync_cmd, build_rsync_list_cmd, _rsync_remote_spec, _rsync_ssh_opts, _SSH_USER_HOST_RE
from state import logger, frozen_safe_env
from translations import tr


_SSH_WORKERS = 10
_RSYNC_DELETE_RE = re.compile(r"^deleting\s+(.+)$")
_RSYNC_PROGRESS_RE = re.compile(
    r"^\s*([\d,.\u202f\u00a0 ]+?)\s+(\d+)%\s+([\d.,]+\w+/s)\s+([\d:]+)"
)
_RSYNC_ERR_HINT_RE = re.compile(
    r"^(?:rsync|ssh)\b|error|failed|denied|refused|timed out|no such|cannot|unable|unreachable|not permitted|connection",
    re.I)
_RSYNC_ERROR_TAIL = 5
_RSYNC_NO_ATTRS_RE = re.compile(
    r"(?:ACLs|extended attributes|xattrs) are not supported"
    r"|(?:rsync_xal|set_acl|sys_acl)\w*.*(?:not supported|\(95\))", re.I)
_RSYNC_LIST_TIMEOUT = 20
_RSYNC_GLOB_CHARS = re.compile(r"([\\*?\[])")
_LIKELY_FILE_TAIL_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_SSH_TARGET_RE = re.compile(r"^((?:[^/@\s]+@)?(?:\[[^]]+]|[^/@:\s]+)):(?!:)(.*)$")
_SSH_URL_RE = re.compile(r"^(ssh://(?:[^@/]+@)?[^/]+)(/.*)?$")
_RSYNC_LIST_LINE_RE = re.compile(
    r"^([dl\-cbps])[rwxsStT\-]{9}\s+[\d,.]+\s+\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s(.*)$"
)


def rsync_available() -> bool:
    return shutil.which("rsync") is not None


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


def _rsync_excludes(src: str, raw_excludes: "list | None") -> list[str]:
    remote = is_ssh(src)
    root = _ssh_split(src)[1] if remote else src
    base_dir = root.rstrip("/") if root.endswith("/") else os.path.dirname(root.rstrip("/") or root)
    if not base_dir:
        base_dir = os.sep if root.startswith(os.sep) else os.curdir
    split_fn = _ssh_split if remote else None
    return [*_relativize_excludes(raw_excludes, base_dir, split_fn=split_fn), *_RSYNC_SKIP_PATTERNS]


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


def _receiver_mounts(dst: str, cancel: "threading.Event | None") -> "tuple[str, list[str]] | None":
    if is_local(dst):
        root = os.path.realpath(os.path.expanduser(dst))
        try:
            with open("/proc/self/mountinfo", "rb") as table:
                return root, _mounts_below(table.read(), root)
        except OSError as exc:
            logger.warning("cannot read the mount table: %s", exc)
            return None
    spec, port = _rsync_remote_spec(dst)
    m = _SSH_TARGET_RE.match(spec)
    if m is None:
        return None
    host, path = m.group(1).replace("[", "").replace("]", ""), m.group(2)
    path = path.removeprefix("~").lstrip("/") if path == "~" or path.startswith("~/") else path
    script = f"realpath -mz -- {shlex.quote(path or '.')} && cat /proc/self/mountinfo"
    res = _run_capture([*shlex.split(_rsync_ssh_opts(port)), "--", host, script], _RSYNC_LIST_TIMEOUT, cancel)
    if res is None or res[0] != 0:
        return None
    root, separator, listing = res[1].partition("\0")
    return (root, _mounts_below(os.fsencode(listing), root)) if separator else None


def _mount_protect_rules(dst: str, cancel: "threading.Event | None" = None) -> "list[str] | None":
    found = _receiver_mounts(dst, cancel)
    if found is None:
        logger.warning("could not check %r for mounted file systems", dst)
        return None
    root, mounts = found
    return ["/" + "/".join(map(_rsync_escape_component, os.path.relpath(mounted, root).split(os.sep))) + "/***"
            for mounted in mounts if mounted != root]


@dataclass
class _RsyncRun:
    mirror_dst: "str | None"
    credit: int = 0
    attrs_unsupported: bool = False
    returncode: int = -1
    deleted: list = field(default_factory=list)
    errors: collections.deque = field(default_factory=lambda: collections.deque(maxlen=_RSYNC_ERROR_TAIL))
    tail: collections.deque = field(default_factory=lambda: collections.deque(maxlen=_RSYNC_ERROR_TAIL))

    def _consume(self, line: str, meter: ProgressMeter) -> None:
        if "%" in line and (m := _RSYNC_PROGRESS_RE.match(line)):
            target = COST_REMOTE_TASK * min(int(m.group(2)), 99) // 100
            if target > self.credit:
                meter.add_inflight(target - self.credit)
                self.credit = target
            return
        if self.mirror_dst is not None and (dm := _RSYNC_DELETE_RE.match(line)):
            path = _ssh_join(self.mirror_dst, dm.group(1).strip())
            self.deleted.append((path, tr("Mirror delete (remote)"), 0))
            return
        logger.debug("rsync: %s", line)
        self.tail.append(line)
        if _RSYNC_NO_ATTRS_RE.search(line):
            self.attrs_unsupported = True
        if _RSYNC_ERR_HINT_RE.search(line):
            self.errors.append(line)

    def execute(self, cmd: list[str], meter: ProgressMeter, cancel: threading.Event) -> None:
        logger.debug("rsync command: %s", " ".join(cmd))
        self.attrs_unsupported = False
        self.errors.clear()
        self.tail.clear()
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=frozen_safe_env())
        assert proc.stdout is not None
        tid = threading.get_ident()
        with _child_procs_lock:
            _child_procs[tid] = proc
        try:
            if cancel.is_set():
                proc.terminate()
            try:
                for raw_line in proc.stdout:
                    if cancel.is_set():
                        proc.terminate()
                        break
                    if line := raw_line.strip():
                        self._consume(line, meter)
            except OSError as exc:
                logger.warning("rsync read error: %s", exc)
            try:
                proc.wait(timeout=_KILL_GRACE_S if cancel.is_set() else None)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            self.returncode = proc.returncode
        finally:
            with _child_procs_lock:
                _child_procs.pop(tid, None)
            with contextlib.suppress(OSError):
                proc.stdout.close()


def _copy_one_ssh_task(src: str, dst: str, title: str, excl: frozenset, *, mirror: bool, is_restore: bool,
                       flusher: _Flusher, tracker: _EntryTracker,
                       meter: ProgressMeter, cancel: threading.Event) -> None:
    def _track(ok: int, skip: int, err: int, _deleted: int = 0) -> None:
        if title:
            tracker.batch_update({title: (ok, skip, err, _deleted)})

    if cancel.is_set():
        return

    if not rsync_available():
        logger.error("rsync binary not found — remote task '%s' reported as error", title or src)
        flusher.push(er=[(src, tr("'rsync' not found — install it (package 'rsync') to enable SSH backups"), 0)],
                     work=COST_REMOTE_TASK)
        _track(0, 0, 1)
        return

    rsync_src = _rsync_src_arg(src, cancel)
    excludes = _rsync_excludes(rsync_src, list(excl))

    if mirror:
        blocked = _mirror_guard(src, rsync_src, cancel)
        if blocked is not None:
            logger.warning("mirror skipped for '%s': %s", src, blocked)
            flusher.push(er=[(src, blocked, 0)], work=COST_REMOTE_TASK)
            _track(0, 0, 1)
            return

    protect = _mount_protect_rules(dst, cancel) if mirror else None
    if mirror and protect is None:
        if cancel.is_set():
            return
        mirror = False
        flusher.push(er=[(src, tr("Mirror delete skipped: mounted file systems in the destination could not be checked — files are copied without deleting"), 0)], work=0, force=True)
        _track(0, 0, 1)

    command = partial(
        build_rsync_cmd, rsync_src, dst, exclude=excludes, delete=mirror,
        drop_sidecars=not is_restore and not is_local(dst),
        link_dests=None if is_local(src) else link_dest_candidates(dst),
        protect=protect)
    run = _RsyncRun(mirror_dst=dst if mirror else None)
    try:
        run.execute(command(), meter, cancel)
        if run.returncode != 0 and run.attrs_unsupported and not cancel.is_set():
            logger.warning("ACLs or extended attributes are not supported for '%s' — retrying without them", dst)
            run.execute(command(preserve_attrs=False), meter, cancel)
    except OSError as exc:
        logger.error("rsync launch failed for '%s': %s", src, exc)
        flusher.push(er=[(src, str(exc), 0)], work=COST_REMOTE_TASK, release_work=run.credit)
        _track(0, 0, 1)
        return

    deleted = len(run.deleted)
    if run.deleted:
        flusher.push(de=run.deleted, force=True)
    if cancel.is_set():
        if deleted:
            _track(0, 0, 0, deleted)
        return

    if run.returncode in (0, 24):
        if run.returncode == 24:
            logger.warning("rsync: some source files vanished during transfer (exit 24): %s", src)
        flusher.push(ok=[(src, dst, 0)], work=COST_REMOTE_TASK, release_work=run.credit)
        _track(1, 0, 0, deleted)
        logger.info("rsync OK: %s → %s", src, dst)
    else:
        detail = "; ".join(run.errors or run.tail) or None
        msg = (tr("rsync exit {code}: {detail}", code=run.returncode, detail=detail)
               if detail else tr("rsync exit {code}", code=run.returncode))
        flusher.push(er=[(src, msg, 0)], work=COST_REMOTE_TASK, release_work=run.credit)
        _track(0, 0, 1, deleted)
        logger.error("rsync exit %d: %s → %s (%s)", run.returncode, src, dst, detail or "no output captured")


def _mirror_guard(src: str, rsync_src: str, cancel: threading.Event) -> "str | None":
    empty_msg = tr("Source directory is empty — mirror deletion skipped to protect the destination")
    if is_ssh(src):
        if not rsync_src.endswith("/"):
            return None
        empty = _ssh_dir_is_empty(rsync_src, cancel)
        if empty is None:
            return tr("Mirror delete skipped: the remote deletions could not be previewed")
        return empty_msg if empty else None
    try:
        if os.path.isdir(src):
            with os.scandir(src) as it:
                if next(it, None) is None:
                    return empty_msg
    except OSError as exc:
        return str(exc)
    return None


def copy_ssh_tasks(tasks: list[tuple[str, str, str, frozenset]], *, mirror_pairs: "set[tuple[str, str]]",
                   is_restore: bool, flusher: _Flusher, tracker: _EntryTracker, meter: ProgressMeter,
                   cancel: threading.Event, report: "Callable[[list, str, _Flusher], None]") -> None:
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(_SSH_WORKERS, len(tasks))) as pool:
        futs = [pool.submit(_copy_one_ssh_task, src, dst, title, excl,
                            mirror=(src, dst) in mirror_pairs, is_restore=is_restore,
                            flusher=flusher, tracker=tracker, meter=meter, cancel=cancel)
                for src, dst, title, excl in tasks]
        report(futs, "rsync task", flusher)
