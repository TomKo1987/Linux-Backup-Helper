import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, field

from copy_worker_core import _is_skipped_name
from copy_worker_local import _is_symlink_up_to_date, _is_up_to_date_local

__all__ = ["CompareResult", "compare_pair"]

_BLOCK_SIZE = 4 * 1024 * 1024


@dataclass
class CompareResult:
    new: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    same: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    corrupt: list[str] = field(default_factory=list)


def _same_content(src: str, dst: str, cancelled: Callable[[], bool]) -> bool:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with open(os.open(src, flags), "rb") as src_file, open(os.open(dst, flags), "rb") as dst_file:
        os.posix_fadvise(dst_file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        while not cancelled():
            block = src_file.read(_BLOCK_SIZE)
            if block != dst_file.read(_BLOCK_SIZE):
                return False
            if not block:
                break
    return True


def _classify(src: str, dst: str, name: str, result: CompareResult,
              cancelled: Callable[[], bool], verify_content: bool) -> None:
    try:
        src_st = os.lstat(src)
        if stat.S_ISLNK(src_st.st_mode):
            current = _is_symlink_up_to_date(dst, os.readlink(src))
        elif stat.S_ISREG(src_st.st_mode):
            current = _is_up_to_date_local(dst, src_st, probe=False, src=src)
            if current and verify_content and not _same_content(src, dst, cancelled):
                result.corrupt.append(name)
                return
        else:
            return
    except OSError as exc:
        result.errors.append((name, str(exc)))
        return
    if current:
        result.same.append(name)
    elif os.path.lexists(dst):
        result.modified.append(name)
    else:
        result.new.append(name)


def compare_pair(src: str, dst: str, excluded: frozenset[str], result: CompareResult,
                 cancelled: Callable[[], bool], *, verify_content: bool = False) -> None:
    if not os.path.isdir(src):
        _classify(src, dst, os.path.basename(src), result, cancelled, verify_content)
        return
    root = os.path.realpath(src)
    skip = {os.path.join(root, os.path.relpath(p, src)) for p in excluded}
    real_dst = os.path.realpath(dst)
    if real_dst != root and os.path.commonpath([root, real_dst]) == root:
        skip.add(real_dst)
    stack = [(root, dst)]
    while stack and not cancelled():
        src_dir, dst_dir = stack.pop()
        try:
            with os.scandir(src_dir) as it:
                entries = list(it)
        except OSError as exc:
            result.errors.append((src_dir, str(exc)))
            continue
        for entry in entries:
            if cancelled():
                return
            if entry.path in skip or _is_skipped_name(entry.name):
                continue
            target = os.path.join(dst_dir, entry.name)
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError as exc:
                result.errors.append((entry.path, str(exc)))
                continue
            if is_dir:
                stack.append((entry.path, target))
            else:
                _classify(entry.path, target, os.path.relpath(entry.path, root), result,
                          cancelled, verify_content)
