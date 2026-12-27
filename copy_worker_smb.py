import concurrent.futures
import contextlib
import os
import re
import selectors
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from functools import partial
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, ClassVar

from copy_worker_core import (
    _SMB_WORKERS, _SMB_TIMEOUT, _SMB_LS_INDEX_TIMEOUT, _SMB_FILE_SECS, _SMB_CHUNK, _SMB_MIN_BYTES_PER_SEC,
    _SMB_BATCH_FILES, _SMB_BATCH_BYTES, _SMB_MAX_LINE,
    _child_procs, _child_procs_lock, _SMB_LINE_RE, _should_skip, drop_stale_sidecars,
    _is_unreachable, _parse_smb, _q, _run_futures, _ensure_dir, _silent_unlink, _write_all,
    _parse_smb_mtime, _SMB_MTIME_TOLERANCE, _tmp_path, _SMB_STATUS_TOKEN_RE, link_dest_candidates
)
from copy_progress import _EntryTracker, _Flusher
from drive_utils import is_smb
from state import logger, frozen_safe_env
from translations import tr


if TYPE_CHECKING:
    from sudo_password import SecureString


def _get_smb_credentials() -> tuple[str, "SecureString | None"]:
    from samba_credentials import SambaPasswordManager
    u, pw, _ = SambaPasswordManager().get_credentials()
    return (u or ""), pw


_SMB_DB_SUFFIXES = (".sqlite", ".sqlite3", ".db")
_SMB_PUT_DONE_RE = re.compile(r"^putting file (?P<local>.+) as (?P<remote>\\.+) \(\s*\S+ kb/s\)")
_SMB_PROTO_RE = re.compile(
    r"protocol negotiation failed|NT_STATUS_INVALID_NETWORK_RESPONSE|NT_STATUS_NOT_SUPPORTED", re.I)
_SMB_MKDIR_LINE_RE = re.compile(r"making remote directory|mkdir failed on directory|creating remote directory", re.I)
_SMB_TOP_MISSING_RE = re.compile(r"^cd .*NT_STATUS_OBJECT_(?:NAME|PATH)_NOT_FOUND")
_SMB_CD_FAIL_RE = re.compile(r"^cd \\.*NT_STATUS_[A-Z0-9_]+", re.MULTILINE)
_SMB_MKDIR_FAIL_RE = re.compile(r"^(?P<status>NT_STATUS_[A-Z0-9_]+) making remote directory (?P<path>\\.*)$")


def _smb_ls_body(line: str) -> str:
    line = line.rstrip()
    return line[2:] if line.startswith("  ") else line.lstrip()


def _smb_entries(stdout: str, base: str = "") -> "Iterator[tuple[str, str, bool, int, str]]":
    cur_dir = base
    for raw_line in stdout.splitlines():
        line = _smb_ls_body(raw_line)
        if not line.strip():
            continue
        if line.startswith("\\"):
            cur_dir = line.strip().replace("\\", "/").strip("/")
            continue
        m = _SMB_LINE_RE.match(line)
        if m:
            name, flags, size_s, ts_s = m.groups()
            name = name.rstrip()
            if name not in (".", ".."):
                yield cur_dir, name, "D" in flags, int(size_s), ts_s


_SMB_PLAIN_ERROR_RE = re.compile(
    r"^(?:\S.* does not exist"
    r"|chdir to .* failed"
    r"|Error (?:opening|reading|writing) (?:local )?file\b.*)$"
)


def _smb_output_problem(stdout: str, stderr: str) -> str:
    for line in f"{stdout}\n{stderr}".splitlines():
        if "creating remote directory" in line:
            continue
        if line.startswith(("putting file ", "getting file ")):
            continue
        if _SMB_PLAIN_ERROR_RE.match(line.rstrip()):
            return line.strip()
        m = _SMB_STATUS_TOKEN_RE.search(line)
        if not m:
            continue
        if m.group(0) == "NT_STATUS_OBJECT_NAME_COLLISION" and _SMB_MKDIR_LINE_RE.search(line):
            continue
        return line.strip()
    return ""


def _smb_cd_failure(stdout: str, stderr: str) -> str:
    m = _SMB_CD_FAIL_RE.search(f"{stdout}\n{stderr}")
    return m.group(0).strip() if m else ""


@contextlib.contextmanager
def _smb_auth_fd(user: str, pw: "SecureString") -> Iterator[int]:
    fd = os.memfd_create("smb-auth", os.MFD_CLOEXEC)
    try:
        user = user.replace("\r", "").replace("\n", "")
        if "\\" in user:
            domain, plain_user = user.split("\\", 1)
            _write_all(fd, f"username = {plain_user}\ndomain = {domain}\n".encode())
        else:
            _write_all(fd, f"username = {user}\n".encode())
        pwd_bytes = pw.get_bytes()
        clean = pwd_bytes.translate(None, b"\r\n")
        try:
            _write_all(fd, b"password = ")
            _write_all(fd, clean)
            _write_all(fd, b"\n")
        finally:
            pwd_bytes[:] = bytes(len(pwd_bytes))
            clean[:] = bytes(len(clean))
        yield fd
    finally:
        with contextlib.suppress(OSError):
            os.pwrite(fd, bytes(os.fstat(fd).st_size), 0)
        os.close(fd)


def _smb_size(text: str) -> int:
    return len(text.encode("utf-8", "surrogateescape"))


def _smb_batches(jobs: "list[_SmbJob]", *, is_get: bool) -> "Iterator[list[_SmbJob]]":
    batch: list[_SmbJob] = []
    size = 0
    for job in sorted(jobs, key=lambda x: x.remote_path):
        file_size = max(job.remote_size if is_get else job.local_size, 0)
        if batch and (len(batch) >= _SMB_BATCH_FILES or size + file_size > _SMB_BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(job)
        size += file_size
    if batch:
        yield batch


def _communicate_idle(proc: subprocess.Popen, data: bytes, idle_timeout: int) -> tuple[bytes, bytes]:
    stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
    if stdin is None or stdout is None or stderr is None:
        raise ValueError("stdin, stdout and stderr must be pipes")
    with contextlib.suppress(BrokenPipeError):
        stdin.write(data)
    with contextlib.suppress(BrokenPipeError):
        stdin.close()
    chunks: dict = {stdout: [], stderr: []}
    try:
        with selectors.DefaultSelector() as selector:
            for stream in chunks:
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                events = selector.select(idle_timeout)
                if not events:
                    raise subprocess.TimeoutExpired(proc.args, idle_timeout)
                for key, _mask in events:
                    chunk = os.read(key.fd, 65536)
                    if chunk:
                        chunks[key.fileobj].append(chunk)
                    else:
                        selector.unregister(key.fileobj)
        proc.wait(timeout=idle_timeout)
    finally:
        for stream in chunks:
            stream.close()
    return b"".join(chunks[stdout]), b"".join(chunks[stderr])


def _smb_path_excluded(full_url: str, excludes: frozenset) -> bool:
    if not excludes:
        return False
    if full_url in excludes:
        return True
    return any(full_url.startswith(ex + "/") for ex in excludes)


@dataclass(frozen=True, slots=True)
class _SmbDir:
    src_path:    str
    host:        str
    share:       str
    remote_path: str
    title:       str = ""


@dataclass
class _SmbJob:
    src_url:      str
    dst_path:     str
    kind:         str
    host:         str
    share:        str
    remote_path:  str
    remote_size:  int = -1
    title:        str = ""
    local_size:   int = -1
    remote_mtime: int = -1
    local_mtime:  int = -1
    tmp_path:     str = ""

    def matches(self, path: str) -> bool:
        if self.kind != "smb_get" or self.remote_size < 0:
            return False
        try:
            st = os.stat(path)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode) or self.remote_size != st.st_size:
            return False
        if self.remote_mtime >= 0:
            return abs(self.remote_mtime - int(st.st_mtime)) <= _SMB_MTIME_TOLERANCE
        return True

    def link_previous(self) -> bool:
        if self.remote_mtime < 0:
            return False
        for previous in link_dest_candidates(self.dst_path):
            if not self.matches(previous) or not _ensure_dir(os.path.dirname(self.dst_path)):
                continue
            try:
                os.link(previous, self.dst_path)
            except OSError as exc:
                logger.debug("cannot link %s: %s", previous, exc)
                continue
            return True
        return False


def _build_smb_get_cmds(jobs: list[_SmbJob]) -> str:
    lines = [f'get "{_q(j.remote_path)}" "{_q(j.tmp_path or j.dst_path)}"'
             for j in sorted(jobs, key=lambda x: x.remote_path)]
    lines.append("exit\n")
    return "\n".join(lines)


def _mkdir_lines(dirs: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    lines: list[str] = []
    for d in sorted(dirs):
        if not d:
            continue
        parts = d.split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            if p not in seen:
                seen.add(p)
                lines.append(f'mkdir "{_q(p)}"')
    return lines


def _build_smb_mkdir_cmds(dirs: "list[_SmbDir]") -> str:
    return "\n".join([*_mkdir_lines(d.remote_path for d in dirs), "exit\n"])


def _smb_mkdir_failures(stdout: str, stderr: str) -> "tuple[dict[str, str], bool]":
    failed: dict[str, str] = {}
    other = False
    for line in f"{stdout}\n{stderr}".splitlines():
        line = line.rstrip()
        m = _SMB_MKDIR_FAIL_RE.match(line)
        if m:
            if m.group("status") != "NT_STATUS_OBJECT_NAME_COLLISION":
                failed[m.group("path").replace("\\", "/").strip("/")] = m.group("status")
        elif _SMB_STATUS_TOKEN_RE.search(line):
            other = True
    return failed, other


def _build_smb_put_cmds(jobs: list[_SmbJob]) -> str:
    cmds = _mkdir_lines({os.path.dirname(j.remote_path).replace("\\", "/").strip("/") for j in jobs})
    cmds.extend(f'put "{_q(os.path.abspath(j.src_url))}" "{_q(j.remote_path)}"'
                for j in sorted(jobs, key=lambda x: x.remote_path))
    cmds.append("exit\n")
    return "\n".join(cmds)


class _SmbClient:

    _relaxed_shares: ClassVar[set[tuple[str, str]]] = set()
    _relaxed_shares_lock = threading.Lock()

    def __init__(self, host: str, share: str, user: str, pw: "SecureString | None", guest: bool = False) -> None:
        self.host   = host
        self.share  = share
        self._user  = user
        self._pw    = pw
        self._guest = guest

        self._base = ["smbclient", f"//{host}/{share}"]
        if guest:
            self._base.append("-N")

    def _spawn(self, argv: list[str], input_data: str, timeout: int, cancel: "threading.Event | None" = None,
               pass_fds: tuple[int, ...] = (), *, idle: bool = False) -> "tuple[int | None, str, str]":
        tid = threading.get_ident()
        env = frozen_safe_env({"LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "LANGUAGE": "C"})
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=env, pass_fds=pass_fds)
            with _child_procs_lock:
                _child_procs[tid] = proc
            if cancel is not None and cancel.is_set():
                proc.kill()
            try:
                data = input_data.encode("utf-8", "surrogateescape")
                out, err = (_communicate_idle(proc, data, timeout) if idle
                            else proc.communicate(input=data, timeout=timeout))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                logger.warning("SMB timeout after %ds (//%s/%s)", timeout, self.host, self.share)
                return None, "", "timeout"
            return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            logger.error("SMB run error: %s", exc)
            return None, "", str(exc)
        finally:
            with _child_procs_lock:
                _child_procs.pop(tid, None)

    def _attempt(self, input_data: str, timeout: int, cancel: "threading.Event | None",
                 relaxed: bool, *, idle: bool = False) -> "tuple[int | None, str, str]":
        argv = self._base if relaxed else [*self._base, "-m", "SMB3"]
        if self._guest:
            return self._spawn(argv, input_data, timeout, cancel, idle=idle)
        if not self._pw:
            if self._user:
                logger.warning("SMB //%s/%s: user '%s' set but no password available, falling back to guest.",
                               self.host, self.share, self._user)
            return self._spawn([*argv, "-N"], input_data, timeout, cancel, idle=idle)
        try:
            with _smb_auth_fd(self._user, self._pw) as fd:
                return self._spawn([*argv, "-A", f"/proc/self/fd/{fd}"], input_data, timeout, cancel, (fd,), idle=idle)
        except OSError as exc:
            logger.error("SMB //%s/%s: secure credential file failed (%s) — refusing guest fallback.",
                         self.host, self.share, exc)
            return None, "", tr("SMB credentials could not be provided securely — "
                                "connection aborted instead of falling back to an anonymous session.")

    def _run_with_creds(self, input_data: str, timeout: int,
                        cancel: "threading.Event | None" = None, *,
                        idle: bool = False) -> "tuple[int | None, str, str]":
        if any(_smb_size(line) > _SMB_MAX_LINE for line in input_data.split("\n")):
            return 1, "", tr("Skipped: path is too long for smbclient")
        share_key = (self.host, self.share)
        with self._relaxed_shares_lock:
            relaxed = share_key in self._relaxed_shares

        rc, out, err = self._attempt(input_data, timeout, cancel, relaxed, idle=idle)
        if rc == 0 or relaxed or err == "timeout" or (cancel is not None and cancel.is_set()):
            return rc, out, err
        report = f"{out}\n{err}"
        if not (_is_unreachable(report) or _SMB_PROTO_RE.search(report)):
            return rc, out, err

        rc2, out2, err2 = self._attempt(input_data, timeout, cancel, True, idle=idle)
        if rc2 != 0:
            return rc, out, err
        logger.info("SMB //%s/%s: SMB3 negotiation failed, succeeded via protocol auto-negotiation",
                    self.host, self.share)
        with self._relaxed_shares_lock:
            self._relaxed_shares.add(share_key)
        return rc2, out2, err2

    def run_ex(self, cmds: str, timeout: int,
               cancel: "threading.Event | None" = None) -> tuple[bool, str, str]:
        rc, out, err = self._run_with_creds(cmds, timeout, cancel=cancel)
        if rc is None:
            return False, err, ""
        problem = _smb_output_problem(out, err)
        report = f"{out}\n{err}"
        if rc != 0:
            return False, (problem or err.strip() or f"exit {rc}"), report
        return (False, problem, report) if problem else (True, "", report)

    def run(self, cmds: str, timeout: int, cancel: "threading.Event | None" = None) -> tuple[bool, str]:
        ok, err, _out = self.run_ex(cmds, timeout, cancel)
        return ok, err

    def ls_index_ex(self, base: str, cancel: "threading.Event | None" = None) -> "tuple[dict[str, tuple[int, int]] | None, str]":
        base = base.replace("\\", "/").rstrip("/")
        cmd = (f'recurse on\nprompt off\ncd "{_q(base)}"\nls\n' if base else "recurse on\nprompt off\nls\n")
        rc, stdout, stderr = self._run_with_creds(cmd, _SMB_LS_INDEX_TIMEOUT, cancel=cancel, idle=True)
        if rc is None:
            if stderr == "timeout":
                logger.warning("SMB //%s/%s: listing of %r timed out after %ds - not treated as unreachable",
                               self.host, self.share, base, _SMB_LS_INDEX_TIMEOUT)
                return {}, tr("Directory listing timed out after {s} s", s=_SMB_LS_INDEX_TIMEOUT)
            return None, stderr
        if rc != 0 and _is_unreachable(f"{stdout}\n{stderr}"):
            return None, _smb_output_problem(stdout, stderr) or stderr
        if base and (cd_problem := _smb_cd_failure(stdout, stderr)):
            return {}, cd_problem
        problem = _smb_output_problem(stdout, stderr)
        if rc != 0:
            problem = problem or stderr.strip() or f"exit {rc}"
        index: dict[str, tuple[int, int]] = {}
        for cur_dir, name, is_dir, size, ts_s in _smb_entries(stdout, base):
            index[f"{cur_dir}/{name}".lstrip("/")] = (-1 if is_dir else size, _parse_smb_mtime(ts_s))
        return index, problem

    def stat_path(self, rpath: str, cancel: "threading.Event | None" = None) -> "tuple[str, int, int]":
        rpath = rpath.replace("\\", "/").strip("/")
        if not rpath:
            return "dir", -1, -1
        name = os.path.basename(rpath)
        rc, stdout, stderr = self._run_with_creds(f'ls "{_q(rpath)}"\n', _SMB_TIMEOUT, cancel=cancel)
        if rc is None:
            return "unreachable", -1, -1
        if rc != 0 and _is_unreachable(f"{stdout}\n{stderr}"):
            return "unreachable", -1, -1
        entries = list(_smb_entries(stdout))
        match = (next((e for e in entries if e[1] == name), None)
                 or next((e for e in entries if e[1].casefold() == name.casefold()), None))
        if match is None:
            return "missing", -1, -1
        _cur, _name, is_dir, size, ts_s = match
        return ("dir", -1, -1) if is_dir else ("file", size, _parse_smb_mtime(ts_s))

    def ls_dir(self, rpath: str) -> "tuple[int | None, str, str]":
        cmd = f'cd "/{_q(rpath)}"\nls\n' if rpath else "ls\n"
        rc, stdout, stderr = self._run_with_creds(cmd, _SMB_TIMEOUT)
        if rpath and (cd_problem := _smb_cd_failure(stdout, stderr)):
            return rc, "", cd_problem
        return rc, stdout, stderr

    def _classify_probe_error(self, err: str) -> str:
        if _is_unreachable(err):
            logger.warning("SMB unreachable //%s/%s: %s", self.host, self.share, err)
            return "timeout"
        if "NT_STATUS_BAD_NETWORK_NAME" in err.upper():
            logger.warning("SMB share not found //%s/%s: %s", self.host, self.share, err)
            return "share"
        logger.warning("SMB auth failed //%s/%s: %s", self.host, self.share, err)
        return "auth"

    def probe(self) -> str:
        if self._user and self._pw:
            ok, err = self.run("exit\n", _SMB_TIMEOUT)
            return "ok" if ok else self._classify_probe_error(err)
        ok, err = _SmbClient(self.host, self.share, "", None, guest=True).run("exit\n", _SMB_TIMEOUT)
        return "guest" if ok else self._classify_probe_error(err)


class _SmbScanner:

    def __init__(self, user: str, pw: "SecureString | None", guest: bool, cancel: threading.Event, progress_cb=None,
                 *, is_restore: bool = False) -> None:
        self._is_restore  = is_restore
        self._user        = user
        self._pw          = pw
        self._guest       = guest
        self._cancel      = cancel
        self._progress_cb = progress_cb
        self.skipped: list[tuple[str, str, str]] = []
        self._result_lock = threading.Lock()
        self._counter     = 0
        self._counter_lock = threading.Lock()

    def _client(self, host: str, share: str) -> _SmbClient:
        return _SmbClient(host, share, self._user, self._pw, self._guest)

    def _report(self, n: int) -> None:
        with self._counter_lock:
            self._counter += n
            cur = self._counter
        if self._progress_cb:
            self._progress_cb(cur)

    def resolve(self, jobs) -> tuple[list, list, list]:
        expanded: list = []
        errors: list = []
        dirs: list = []
        seen_get: set = set()
        tasks: list[Callable[[], None]] = []

        for src, dst, *rest in jobs:
            if self._cancel.is_set():
                break
            title = rest[0] if rest else ""
            excludes = rest[1] if len(rest) > 1 and rest[1] else frozenset()
            src_is_smb = is_smb(src)
            host, share, rpath = _parse_smb(src if src_is_smb else dst)

            if src_is_smb:
                key = (host, share, rpath, dst)
                if key in seen_get:
                    continue
                seen_get.add(key)
                tasks.append(partial(self._do_get, host, share, rpath, dst, title, expanded, errors, excludes))
            else:
                if src in excludes:
                    continue
                if not os.path.exists(src):
                    errors.append((src, tr("Path does not exist — skipping"), title))
                    self._report(1)
                    continue
                if os.path.isfile(src):
                    tasks.append(partial(self._do_put_file, src, host, share, rpath, title, expanded))
                else:
                    tasks.append(partial(self._do_put_dir, src, host, share, rpath, title, expanded, errors, dirs,
                                         excludes))

        if self._cancel.is_set():
            return [], [], []

        with concurrent.futures.ThreadPoolExecutor(max_workers=_SMB_WORKERS) as pool:
            futs = [pool.submit(fn) for fn in tasks if not self._cancel.is_set()]
            failures = _run_futures(futs, self._cancel, "SMB scan")
        errors.extend((tr("smb scan error"), str(exc), "") for exc in failures)

        return ([], [], []) if self._cancel.is_set() else (expanded, errors, dirs)

    def _do_get(self, host, share, rpath, dst, title, expanded, errors, excludes: frozenset = frozenset()) -> None:
        if self._cancel.is_set():
            return

        src_url = f"smb://{host}/{share}/{rpath}"
        lexp: list = []
        lerr: list = []

        kind, size, mtime = self._client(host, share).stat_path(rpath, self._cancel)

        if kind == "unreachable":
            lerr.append((src_url, "NT_STATUS_HOST_UNREACHABLE", title))
        elif kind == "missing":
            lerr.append((src_url, tr("Path does not exist — skipping"), title))
        elif kind == "file":
            if not _should_skip(os.path.basename(rpath)) and not _smb_path_excluded(src_url, excludes):
                if os.path.isdir(dst):
                    dst = os.path.join(dst, os.path.basename(rpath))
                lexp.append(_SmbJob(src_url=src_url, dst_path=dst, kind="smb_get", host=host, share=share,
                                    remote_path=rpath, remote_size=size, remote_mtime=mtime, title=title))
        else:
            idx, ls_problem = self._client(host, share).ls_index_ex(rpath, self._cancel)
            if idx is None:
                lerr.append((src_url, "NT_STATUS_HOST_UNREACHABLE", title))
            else:
                _ensure_dir(dst)
                if ls_problem:
                    lerr.append((src_url, tr("Directory listing incomplete: {err}", err=ls_problem), title))
                prefix = rpath.rstrip("/") + "/" if rpath else ""
                prefix_len = len(prefix)
                dir_skip: dict[str, bool] = {"": False}
                for path, (sz, mt) in idx.items():
                    if self._cancel.is_set():
                        break
                    if not rpath:
                        rel = path
                    elif prefix and path.startswith(prefix):
                        rel = path[prefix_len:]
                    else:
                        rel = os.path.basename(path)
                    parent_rel = rel.rpartition("/")[0]
                    skipped_dir = dir_skip.get(parent_rel)
                    if skipped_dir is None:
                        skipped_dir = dir_skip[parent_rel] = any(_should_skip(part) for part in parent_rel.split("/"))
                    if skipped_dir or _should_skip(rel.rpartition("/")[2]):
                        continue
                    if excludes and _smb_path_excluded(f"smb://{host}/{share}/{path}", excludes):
                        continue
                    dst_path = os.path.join(dst, rel)
                    if sz < 0:
                        _ensure_dir(dst_path)
                        continue
                    lexp.append(_SmbJob(src_url=src_url, dst_path=dst_path, kind="smb_get", host=host, share=share,
                                        remote_path=path, remote_size=sz, remote_mtime=mt, title=title))
        with self._result_lock:
            expanded.extend(lexp)
            errors.extend(lerr)
        self._report(len(lexp) + len(lerr))

    def _do_put_file(self, src: str, host: str, share: str, rpath: str, title: str, expanded: list) -> None:
        if _should_skip(os.path.basename(src)):
            return
        if self._is_restore and self._client(host, share).stat_path(rpath, self._cancel)[0] != "dir":
            rp = rpath.strip("/")
        else:
            rp = f"{rpath}/{os.path.basename(src)}".lstrip("/")
        try:
            _st = os.stat(src)
            local_sz = _st.st_size
            local_mt = int(_st.st_mtime)
        except OSError:
            local_sz = -1
            local_mt = -1
        with self._result_lock:
            expanded.append(_SmbJob(src, "", "smb_put", host, share, rp, title=title,
                                    local_size=local_sz, local_mtime=local_mt))
        self._report(1)

    def _do_put_dir(self, src: str, host: str, share: str, rpath: str, title: str, expanded: list, errors: list,
                    dirs: list, excludes: frozenset = frozenset()) -> None:
        lexp: list = []
        ldirs: list = []
        lerr: list = []
        lskip: list = []
        src_prefix_len = len(src) if src.endswith(os.sep) else len(src) + 1

        try:
            st = os.stat(src)
            chain: frozenset = frozenset({(st.st_dev, st.st_ino)})
        except OSError:
            chain = frozenset()
        stack: list = [(src, chain)]

        while stack:
            if self._cancel.is_set():
                break
            current_dir, chain = stack.pop()
            remote_dir = f"{rpath}/{current_dir[src_prefix_len:]}".replace(os.sep, "/").strip("/")
            if remote_dir:
                ldirs.append(_SmbDir(current_dir, host, share, remote_dir, title))
            try:
                with os.scandir(current_dir) as it:
                    for e in it:
                        if _should_skip(e.name) or e.path in excludes:
                            continue
                        try:
                            e_st = e.stat(follow_symlinks=True)
                        except FileNotFoundError:
                            if e.is_symlink():
                                lskip.append((e.path, tr("Broken link — SMB cannot store symbolic links"), title))
                            continue
                        except OSError as exc:
                            lerr.append((e.path, str(exc), title))
                            continue
                        if stat.S_ISDIR(e_st.st_mode):
                            ino = (e_st.st_dev, e_st.st_ino)
                            if ino not in chain:
                                stack.append((e.path, chain | {ino}))
                        elif stat.S_ISREG(e_st.st_mode):
                            rel = e.path[src_prefix_len:]
                            rp = f"{rpath}/{rel}".replace(os.sep, "/").lstrip("/")
                            lexp.append(_SmbJob(e.path, "", "smb_put", host, share, rp, title=title,
                                                local_size=e_st.st_size, local_mtime=int(e_st.st_mtime)))
            except (FileNotFoundError, NotADirectoryError):
                pass
            except PermissionError:
                logger.warning("SMB put scan %s: permission denied", current_dir)
                lerr.append((current_dir, tr("Permission denied — directory not readable"), title))
            except OSError as exc:
                logger.warning("SMB put scan %s: %s", current_dir, exc)
                lerr.append((current_dir, str(exc), title))
        with self._result_lock:
            expanded.extend(lexp)
            dirs.extend(ldirs)
            errors.extend(lerr)
            self.skipped.extend(lskip)
        self._report(len(lexp) + len(lerr) + len(lskip))


class _ShareProcessor:

    def __init__(self, client: _SmbClient, cancel: threading.Event, flusher: _Flusher,
                 tracker: _EntryTracker, ri_cache: dict, ri_lock: threading.Lock) -> None:
        self._client      = client
        self._cancel      = cancel
        self._flusher     = flusher
        self._tracker     = tracker
        self._ri_cache    = ri_cache
        self._ri_lock     = ri_lock
        self._unreachable = threading.Event()
        self._url_title:  dict[str, tuple[str, int]] = {}

    @property
    def host(self) -> str:
        return self._client.host

    @property
    def share(self) -> str:
        return self._client.share

    def process(self, get_jobs: list, put_jobs: list, dirs: "list[_SmbDir] | None" = None) -> None:
        if self._cancel.is_set():
            return

        get_jobs, unsafe_get_errors = self._split_unsafe(get_jobs, is_get=True)
        put_jobs, unsafe_put_errors = self._split_unsafe(put_jobs, is_get=False)
        dirs, unsafe_dir_errors = self._split_unsafe_dirs(dirs or [])
        unsafe_errors = unsafe_get_errors + unsafe_put_errors + unsafe_dir_errors

        sk_immediate: list = []
        get_transfer: list = []

        for j in get_jobs:
            full_url = self._remote_url(j.remote_path)
            self._url_title[full_url] = (j.title, j.remote_size)
            if j.matches(j.dst_path):
                sk_immediate.append((full_url, tr("Up to date")))
            elif j.link_previous():
                sk_immediate.append((full_url, tr("Unchanged — linked to the previous version")))
            else:
                get_transfer.append(j)

        put_transfer: list = []
        put_unreachable_errors: list = []
        ri: dict | None = {}
        if put_jobs or dirs:
            ri = self._remote_index(put_jobs, dirs)
            if ri is None:
                self._unreachable.set()
                for d in dirs:
                    self._url_title[d.src_path] = (d.title, 0)
                    put_unreachable_errors.append((d.src_path, "NT_STATUS_HOST_UNREACHABLE"))
        for j in put_jobs:
            if j.local_size >= 0:
                local_sz = j.local_size
            else:
                try:
                    local_sz = os.stat(j.src_url).st_size
                except OSError:
                    local_sz = 0
            self._url_title[j.src_url] = (j.title, local_sz)
            if ri is None:
                put_unreachable_errors.append((j.src_url, "NT_STATUS_HOST_UNREACHABLE"))
                continue
            remote_sz, remote_mtime = ri.get(j.remote_path.replace("\\", "/").lstrip("/"), (-1, -1))
            same_size = local_sz == remote_sz
            local_mt = j.local_mtime
            if local_mt < 0:
                try:
                    local_mt = int(os.stat(j.src_url).st_mtime)
                except OSError:
                    local_mt = -1
            remote_not_older = (
                remote_mtime >= 0 and local_mt >= 0
                and remote_mtime >= local_mt - _SMB_MTIME_TOLERANCE
            )
            mtime_unknown = remote_mtime < 0 or local_mt < 0
            if same_size and (remote_not_older or mtime_unknown):
                sk_immediate.append((j.src_url, tr("Up to date")))
            else:
                put_transfer.append(j)

        all_errors = unsafe_errors + put_unreachable_errors
        if all_errors and not self._cancel.is_set():
            self._record([], [], all_errors)

        for i in range(0, len(sk_immediate), _SMB_CHUNK):
            if self._cancel.is_set():
                break
            self._record([], sk_immediate[i: i + _SMB_CHUNK], [])

        if get_transfer and not self._cancel.is_set():
            for d in {os.path.dirname(j.dst_path) for j in get_transfer}:
                if d:
                    _ensure_dir(d)
            self._run_batches(get_transfer, is_get=True)

        if dirs and ri is not None and not self._cancel.is_set():
            self._make_dirs(self._missing_dirs(dirs, ri, put_transfer))

        if put_transfer and not self._cancel.is_set():
            self._run_batches(put_transfer, is_get=False)

        if ri and not self._cancel.is_set():
            self._delete_stale_sidecars(put_jobs, put_transfer, ri)

    def _delete_stale_sidecars(self, put_jobs: list, put_transfer: list, ri: dict) -> None:
        present = {j.remote_path.strip("/") for j in put_jobs}
        stale = [path + suffix
                 for path in (j.remote_path.strip("/") for j in put_transfer)
                 if path.lower().endswith(_SMB_DB_SUFFIXES)
                 for suffix in ("-wal", "-journal")
                 if path + suffix in ri and path + suffix not in present]
        if not stale:
            return
        cmds = "\n".join([*(f'del "{_q(path)}"' for path in stale), "exit\n"])
        ok, err = self._client.run(cmds, max(_SMB_TIMEOUT, len(stale) * _SMB_FILE_SECS), cancel=self._cancel)
        if not ok and not self._cancel.is_set():
            self._record([], [], [(self._remote_url(path), err) for path in stale])

    def _run_batches(self, jobs: list, *, is_get: bool) -> None:
        batches = list(_smb_batches(jobs, is_get=is_get))

        def run_batch(batch: list) -> None:
            if self._cancel.is_set():
                return
            ok_c, er_c = self._transfer(batch, is_get=is_get)
            self._record(ok_c, [], er_c)

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(batches))) as pool:
            futs = [pool.submit(run_batch, b) for b in batches if not self._cancel.is_set()]
            tag = "smb get batch" if is_get else "smb put batch"
            for exc in _run_futures(futs, self._cancel, tag):
                self._flusher.push(er=[(f"//{self.host}/{self.share}", str(exc), 0)], force=True)

    def _split_unsafe(self, jobs: list, *, is_get: bool) -> "tuple[list, list]":
        safe: list = []
        errors: list = []
        for j in jobs:
            local = j.dst_path if is_get else j.src_url
            reason = self._unsafe_reason(j.remote_path, local)
            if not reason:
                safe.append(j)
                continue
            url = self._remote_url(j.remote_path) if is_get else j.src_url
            self._url_title[url] = (j.title, j.remote_size if is_get else max(j.local_size, 0))
            errors.append((url, reason))
        return safe, errors

    @staticmethod
    def _unsafe_reason(remote: str, local: str = "") -> str:
        if '"' in remote or '"' in local:
            return tr('Skipped: filename contains a double quote (") which smbclient cannot safely escape')
        if "\\" in remote or "\\" in local:
            return tr('Skipped: filename contains a backslash (\\) which SMB cannot store')
        if any(c in text for text in (remote, local) for c in "\r\n"):
            return tr('Skipped: filename contains a line break which smbclient cannot safely escape')
        if _smb_size(_q(remote) + _q(local)) + 128 > _SMB_MAX_LINE:
            return tr("Skipped: path is too long for smbclient")
        return ""

    def _split_unsafe_dirs(self, dirs: "list[_SmbDir]") -> "tuple[list[_SmbDir], list]":
        safe: list[_SmbDir] = []
        errors: list = []
        seen: set[str] = set()
        for d in dirs:
            if d.remote_path in seen:
                continue
            seen.add(d.remote_path)
            reason = self._unsafe_reason(d.remote_path)
            if not reason:
                safe.append(d)
                continue
            self._url_title[d.src_path] = (d.title, 0)
            errors.append((d.src_path, reason))
        return safe, errors

    @staticmethod
    def _missing_dirs(dirs: "list[_SmbDir]", ri: dict, put_transfer: "list[_SmbJob]") -> "list[_SmbDir]":
        implied: set[str] = set()
        for j in put_transfer:
            d = os.path.dirname(j.remote_path).replace("\\", "/").strip("/")
            while d and d not in implied:
                implied.add(d)
                d = d.rpartition("/")[0]
        return [d for d in dirs if d.remote_path not in implied and ri.get(d.remote_path, (0, 0))[0] >= 0]

    def _dir_errors(self, items: "list[tuple[_SmbDir, str]]") -> None:
        er_c: list = []
        for d, reason in items:
            self._url_title[d.src_path] = (d.title, 0)
            er_c.append((d.src_path, reason))
        if er_c:
            self._record([], [], er_c)

    def _make_dirs(self, dirs: "list[_SmbDir]") -> None:
        stack = [dirs[i: i + _SMB_CHUNK] for i in range(0, len(dirs), _SMB_CHUNK)]
        stack.reverse()
        while stack:
            batch = stack.pop()
            if self._cancel.is_set():
                return
            if self._unreachable.is_set():
                self._dir_errors([(d, "NT_STATUS_HOST_UNREACHABLE") for d in batch])
                continue
            ok, err, out = self._client.run_ex(_build_smb_mkdir_cmds(batch),
                                               max(_SMB_TIMEOUT, len(batch) * _SMB_FILE_SECS), cancel=self._cancel)
            if self._cancel.is_set():
                return
            if ok:
                continue
            if _is_unreachable(err):
                self._unreachable.set()
                self._dir_errors([(d, "NT_STATUS_HOST_UNREACHABLE") for d in batch])
                continue
            failed, other = _smb_mkdir_failures(out, err)
            if failed and not other:
                roots: list[str] = []
                items: list = []
                for d in sorted(batch, key=lambda x: x.remote_path):
                    if any(d.remote_path.startswith(r + "/") for r in roots):
                        continue
                    parts = d.remote_path.split("/")
                    status = next((failed[q] for q in ("/".join(parts[:i]) for i in range(1, len(parts) + 1))
                                   if q in failed), None)
                    if status is not None:
                        roots.append(d.remote_path)
                        items.append((d, status))
                self._dir_errors(items)
            elif len(batch) == 1:
                self._dir_errors([(batch[0], err)])
            else:
                mid = len(batch) // 2
                stack.append(batch[mid:])
                stack.append(batch[:mid])

    def _remote_index(self, put_jobs: "list[_SmbJob]", dirs: "list[_SmbDir] | None" = None) -> "dict | None":
        needed: set[str] = set()
        for pj in put_jobs:
            rdir: str = os.path.dirname(pj.remote_path).replace("\\", "/")
            needed.add(rdir.split("/")[0])
        for d in dirs or ():
            needed.add(d.remote_path.split("/")[0])
        if "" in needed:
            needed = {""}
        merged: dict = {}
        for top in needed:
            key = f"{self.host}:{self.share}:{top}"
            with self._ri_lock:
                cached = self._ri_cache.get(key)
            if cached is None:
                listing, problem = self._client.ls_index_ex(top, self._cancel)
                if listing is None:
                    logger.warning("SMB remote index unreachable //%s/%s (top=%r)", self.host, self.share, top)
                    return None
                if problem:
                    log = logger.debug if _SMB_TOP_MISSING_RE.match(problem) else logger.warning
                    log("SMB remote index //%s/%s (top=%r) incomplete: %s", self.host, self.share, top, problem)
                with self._ri_lock:
                    self._ri_cache[key] = listing
                cached = listing
            merged.update(cached)
        return merged

    def _remote_url(self, remote_path: str) -> str:
        return f"smb://{self.host}/{self.share}/{remote_path}"

    def _job_src(self, job: "_SmbJob", is_get: bool) -> str:
        return self._remote_url(job.remote_path) if is_get else job.src_url

    @staticmethod
    def _batch_timeout(batch: list, *, is_get: bool) -> int:
        total_bytes = sum(max(j.remote_size if is_get else j.local_size, 0) for j in batch)
        return max(_SMB_TIMEOUT, len(batch) * _SMB_FILE_SECS, total_bytes // _SMB_MIN_BYTES_PER_SEC)

    def _transfer(self, jobs: list, *, is_get: bool) -> tuple[list, list]:
        build_fn = _build_smb_get_cmds if is_get else _build_smb_put_cmds
        ok_list: list = []
        er_list: list = []
        stack   = [list(jobs)]
        started = time.time() - 2
        if is_get:
            for j in jobs:
                if not j.tmp_path:
                    j.tmp_path = _tmp_path(j.dst_path, ".smb.part")

        while stack:
            batch = stack.pop()
            if self._cancel.is_set():
                break
            if not batch:
                continue
            if self._unreachable.is_set():
                er_list.extend((self._job_src(j, is_get), "NT_STATUS_HOST_UNREACHABLE") for j in batch)
                continue

            ok, err, out = self._client.run_ex(build_fn(batch), self._batch_timeout(batch, is_get=is_get),
                                               cancel=self._cancel)
            if self._cancel.is_set():
                break
            if ok:
                for j in batch:
                    src = self._job_src(j, is_get)
                    dst = j.dst_path if is_get else self._remote_url(j.remote_path)
                    if is_get:
                        problem = self._finalize_download(j)
                        if problem:
                            er_list.append((src, problem))
                            continue
                    ok_list.append((src, dst))
                if is_get:
                    self._drop_local_sidecars(batch, jobs)
            elif _is_unreachable(err):
                self._unreachable.set()
                er_list.extend((self._job_src(j, is_get), "NT_STATUS_HOST_UNREACHABLE") for j in batch)
            elif len(batch) == 1:
                er_list.append((self._job_src(batch[0], is_get), err))
            else:
                if is_get:
                    batch = self._salvage_downloads(batch, ok_list, er_list, started)
                else:
                    batch = self._salvage_uploads(batch, out, ok_list)
                if len(batch) == 1:
                    er_list.append((self._job_src(batch[0], is_get), err))
                elif batch:
                    mid = len(batch) // 2
                    stack.append(batch[mid:])
                    stack.append(batch[:mid])

        if is_get:
            for j in jobs:
                _silent_unlink(j.tmp_path)
        return ok_list, er_list

    @staticmethod
    def _drop_local_sidecars(done: list, jobs: list) -> None:
        wanted = {j.dst_path for j in jobs}
        for j in done:
            drop_stale_sidecars(j.dst_path, lambda suffix, path=j.dst_path: path + suffix in wanted)

    def _salvage_uploads(self, batch: list, stdout: str, ok_list: list) -> list:
        done: set[str] = set()
        for line in stdout.splitlines():
            m = _SMB_PUT_DONE_RE.match(line.strip())
            if m:
                done.add(m.group("remote").replace("\\", "/").lstrip("/"))
        if not done:
            return batch
        pending: list = []
        for j in batch:
            if j.remote_path.replace("\\", "/").lstrip("/") in done:
                ok_list.append((j.src_url, self._remote_url(j.remote_path)))
            else:
                pending.append(j)
        return pending

    def _salvage_downloads(self, batch: list, ok_list: list, er_list: list, started: float) -> list:
        pending: list = []
        for j in batch:
            if j.remote_size < 0:
                pending.append(j)
                continue
            try:
                st = os.stat(j.tmp_path)
            except OSError:
                pending.append(j)
                continue
            if st.st_size != j.remote_size or st.st_ctime < started:
                pending.append(j)
                continue
            problem = self._finalize_download(j)
            if problem:
                er_list.append((self._job_src(j, True), problem))
            else:
                ok_list.append((self._job_src(j, True), j.dst_path))
        return pending

    @staticmethod
    def _finalize_download(job: "_SmbJob") -> str:
        tmp = job.tmp_path or job.dst_path
        try:
            st = os.stat(tmp)
        except OSError:
            return tr("Download incomplete: local file is missing")
        if 0 <= job.remote_size != st.st_size:
            _silent_unlink(tmp)
            return tr("Download incomplete: {got} of {want} bytes",
                      got=st.st_size, want=job.remote_size)
        if job.remote_mtime >= 0:
            try:
                os.utime(tmp, (job.remote_mtime, job.remote_mtime))
            except OSError as exc:
                logger.debug("could not set mtime on %s: %s", tmp, exc)
        if tmp != job.dst_path:
            try:
                os.replace(tmp, job.dst_path)
            except OSError as exc:
                _silent_unlink(tmp)
                return str(exc)
        return ""

    def _record(self, ok_c: list, sk_c: list, er_c: list) -> None:
        def _meta(url: str) -> tuple[str, int]:
            return self._url_title.get(url, ("", 0))

        batch_counts: dict = {}

        def _count(_title: str, slot: int) -> None:
            if _title:
                batch_counts.setdefault(_title, [0, 0, 0])[slot] += 1

        ok_w = []
        for s, d in ok_c:
            title, sz = _meta(s)
            ok_w.append((s, d, sz))
            _count(title, 0)

        sk_w = []
        for s, r in sk_c:
            title, sz = _meta(s)
            sk_w.append((s, r, sz))
            _count(title, 1)

        er_w = [(s, e, 0) for s, e in er_c]
        for s, _e, _ in er_w:
            _count(_meta(s)[0], 2)

        self._flusher.push(ok=ok_w, sk=sk_w, er=er_w)
        self._tracker.batch_update(batch_counts)
