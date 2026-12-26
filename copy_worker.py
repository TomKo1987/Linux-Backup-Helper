import concurrent.futures
import os
import shutil
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from PyQt6.QtCore import QThread, pyqtSignal

from advanced_copy import (
    AdvancedOptionsResult, DeleteError, VersionPlan, apply_advanced_options, finalize_version,
    abs_excludes, norm_path,
)
from drive_utils import is_local, is_smb, is_ssh, get_mounts, unmounted_drive_for_path
from copy_progress import (
    COST_FILE, COST_REMOTE_TASK, STEP_CONFIRM, STEP_HOOKS, STEP_PREPARE, STEP_SCAN, STEP_SYNC,
    ProgressMeter, _EntryTracker, _Flusher, _push_errors,
)
from pre_post_hooks import run_hooks as _run_hooks
from state import logger
from translations import tr

from copy_worker_core import (
    _SMB_WORKERS, sync_destinations, terminate_children, _scale_params, _check_destination_space,
    _reset_dir_caches, _parse_smb, _run_futures, set_link_dests, lower_priority, SleepInhibitor,
)
from copy_worker_local import run_local_pipeline, _NF_MARK
from copy_worker_ssh import copy_ssh_tasks, rsync_available
from copy_worker_smb import (
    _get_smb_credentials,
    _SmbDir, _SmbJob, _SmbClient, _SmbScanner, _ShareProcessor
)

if TYPE_CHECKING:
    from copy_worker_smb import _SecurePw


__all__ = ["CopyWorker", "_ConfirmRequest", "_NF_MARK"]


class _ConfirmRequest:
    __slots__ = ("answer", "event")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.answer = False


class CopyWorker(QThread):
    batch_update = pyqtSignal(object, object, object, object, arguments=[])
    finished_work = pyqtSignal(int, int, int, int, bool, arguments=[])
    entry_status = pyqtSignal(str, int, int, int, int, arguments=[])
    prepared = pyqtSignal(object, object, arguments=[])
    confirm_delete = pyqtSignal(str, list, object, arguments=[])
    space_warnings = pyqtSignal(list, arguments=[])

    def __init__(self, tasks, *, is_restore: bool = False, interactive: bool = True) -> None:
        super().__init__()
        self.meter = ProgressMeter()
        self._cancel = threading.Event()
        self._raw_tasks: list = list(tasks)
        self._is_restore = is_restore
        self._interactive = interactive
        self._hooks: dict[str, tuple[list, list]] = {}
        self._mirror_pairs: set[tuple[str, str]] = set()
        self.tasks: list[tuple[str, str, str, frozenset]] = []
        self._pre_fired_titles: set[str] = set()
        self._post_fired_titles: set[str] = set()
        self._started_titles: set[str] = set()
        self._version_plans: list[VersionPlan] = []
        self._finish_args: tuple[int, int, int, int, bool] | None = None
        self._incomplete = False

    def _emit_finished(self, copied: int, skipped: int, errors: int, deleted: int, cancelled: bool) -> None:
        if self._finish_args is None:
            self._finish_args = (copied, skipped, errors, deleted, cancelled)

    def _configure(self, tasks) -> None:
        self._mirror_pairs = self._extract_mirror_pairs(tasks)
        self.tasks = self._normalize_tasks(tasks, [(p.path, p.base) for p in self._version_plans])

    @classmethod
    def _iter_pairs(cls, task):
        src_raw, dst_raw = task[0], task[1]
        srcs = [src_raw] if isinstance(src_raw, str) else src_raw
        dsts = [dst_raw] if isinstance(dst_raw, str) else dst_raw
        if not srcs or not dsts or len(srcs) != len(dsts):
            return
        for s, d in zip(srcs, dsts, strict=True):
            if s and d:
                s_str, d_str = str(s), str(d)
                yield s_str, d_str, norm_path(s_str), norm_path(d_str)

    @classmethod
    def _extract_mirror_pairs(cls, tasks) -> set[tuple[str, str]]:
        result: set[tuple[str, str]] = set()
        for t in tasks:
            if not isinstance(t, (list, tuple)) or len(t) < 7 or t[6] is not True:
                continue
            for _s, _d, s_norm, d_norm in cls._iter_pairs(t):
                result.add((s_norm, d_norm))
        return result

    @staticmethod
    def _extract_hooks(tasks) -> dict[str, tuple[list, list]]:
        result: dict[str, tuple[list, list]] = {}
        for t in tasks:
            if not isinstance(t, (list, tuple)) or len(t) < 3:
                continue
            title = str(t[2])
            if not title or title in result:
                continue
            pre = list(t[4]) if len(t) > 4 and isinstance(t[4], list) else []
            post = list(t[5]) if len(t) > 5 and isinstance(t[5], list) else []
            if pre or post:
                result[title] = (pre, post)
        return result

    @staticmethod
    def _dst_inside_src_guard(src: str, dst: str) -> frozenset:
        if is_smb(src) or is_ssh(src) or is_smb(dst) or is_ssh(dst):
            return frozenset()
        try:
            if not os.path.isdir(src):
                return frozenset()
            real_src = os.path.realpath(src)
            real_dst = os.path.realpath(dst)
            if real_dst == real_src or os.path.commonpath([real_src, real_dst]) != real_src:
                return frozenset()
        except (OSError, ValueError):
            return frozenset()
        logger.warning("destination %r lies inside source %r — it is excluded from the scan", dst, src)
        rel = os.path.relpath(real_dst, real_src)
        return frozenset({dst, os.path.join(src, rel)})

    @classmethod
    def _normalize_tasks(cls, tasks, versions: list[tuple[str, str]]) -> list[tuple[str, str, str, frozenset]]:
        result = []
        for t in tasks:
            if not isinstance(t, (list, tuple)) or len(t) < 2:
                continue
            title = str(t[2]) if len(t) > 2 else ""
            raw_excl = t[3] if len(t) > 3 else {}
            for s_str, _d_str, s_norm, d_norm in cls._iter_pairs(t):
                exc_set = abs_excludes(raw_excl, s_norm, s_str)
                guard_root = next((base for path, base in versions
                                   if d_norm == path or d_norm.startswith(path + os.sep)), d_norm)
                exc_set |= cls._dst_inside_src_guard(s_norm, guard_root)
                result.append((s_norm, d_norm, title, exc_set))
        return result

    @staticmethod
    def _guard_unmounted(tasks: list) -> "tuple[list, list[tuple[str, str, str]]]":
        kept: list = []
        errors: list[tuple[str, str, str]] = []
        mounts = None
        for t in tasks:
            if not isinstance(t, (list, tuple)) or len(t) < 2:
                kept.append(t)
                continue
            srcs = [t[0]] if isinstance(t[0], str) else list(t[0])
            dsts = [t[1]] if isinstance(t[1], str) else list(t[1])
            title = str(t[2]) if len(t) > 2 else ""
            if len(srcs) != len(dsts):
                kept.append(t)
                continue
            if mounts is None:
                mounts = get_mounts(max_age=0.0)
            ok_s: list = []
            ok_d: list = []
            for s_, d_ in zip(srcs, dsts, strict=True):
                drive = unmounted_drive_for_path(str(d_), mounts) if d_ else None
                if drive:
                    errors.append((str(d_), tr("Destination drive '{drive}' is not mounted — entry skipped",
                                               drive=drive), title))
                    continue
                ok_s.append(s_)
                ok_d.append(d_)
            if not ok_s:
                continue
            if len(ok_s) == len(srcs):
                kept.append(t)
                continue
            kept.append((ok_s, ok_d, *t[2:]))
        return kept, errors

    def cancel(self) -> None:
        self._cancel.set()
        terminate_children()

    @staticmethod
    def _fire_hooks(entry_title: str, phase: str, hooks: list[str], abort: bool,
                    cancel: "threading.Event | None" = None) -> bool:
        if not hooks:
            return True
        ok, errors = _run_hooks(hooks, abort_on_error=abort, label=f"{entry_title}/{phase}", cancel=cancel)
        if errors:
            for err in errors:
                logger.error("Hook error [%s]: %s", entry_title, err)
        return ok or not abort

    def _run_pre_hooks(self, tasks: list) -> list[str]:
        failed: list[str] = []
        seen: set[str] = set()
        for task in tasks:
            if self._cancel.is_set():
                break
            title = str(task[2]) if len(task) > 2 else ""
            if not title or title in seen:
                continue
            seen.add(title)
            pre, _ = self._hooks.get(title, ([], []))
            if not pre:
                continue
            self.meter.set_step(STEP_HOOKS)
            self._pre_fired_titles.add(title)
            if not self._fire_hooks(title, "pre", pre, abort=True, cancel=self._cancel):
                failed.append(title)
        return failed

    def _run_post_hooks(self, tasks: list) -> None:
        seen: set[str] = set()
        for _s, _d, _t, _exc in tasks:
            if _t and _t not in seen:
                seen.add(_t)
                self._run_post_hooks_for_title(_t)

    def _run_post_hooks_for_title(self, title: str) -> None:
        if not title or title in self._post_fired_titles:
            return
        self._post_fired_titles.add(title)
        _, _post = self._hooks.get(title, ([], []))
        if _post:
            self.meter.set_step(STEP_HOOKS)
            self._fire_hooks(title, "post", _post, abort=False)

    def _run_pending_post_hooks(self) -> None:
        pending = (self._pre_fired_titles | self._started_titles) - self._post_fired_titles
        for title in sorted(pending):
            self._run_post_hooks_for_title(title)

    def run(self) -> None:
        _reset_dir_caches()
        rsync_available.cache_clear()
        lower_priority()
        inhibitor = SleepInhibitor()
        inhibitor.acquire("Backup in progress")
        failure: Exception | None = None
        try:
            if not self._prepare():
                return
            self._run_impl()
        except Exception as exc:
            failure = exc
            logger.error("CopyWorker aborted: %s", exc, exc_info=True)
        finally:
            set_link_dests(None)
            try:
                self._finalize_versions(None, None)
            except Exception as exc:
                logger.error("Finalizing versioned archives failed: %s", exc, exc_info=True)
            try:
                self._run_pending_post_hooks()
            except Exception as exc:
                logger.error("Post-hooks failed: %s", exc, exc_info=True)
            finish_args = self._finish_args
            if finish_args is None:
                if failure is not None:
                    self.prepared.emit([], [DeleteError(path=tr("Preparing…"), title="", reason=str(failure))])
                finish_args = (0, 0, 0, 0, self._cancel.is_set())
            inhibitor.release()
            self.finished_work.emit(*finish_args)

    def _ask_confirm(self, title: str, paths: list[str]) -> bool:
        request = _ConfirmRequest()
        previous = self.meter.current_step()
        self.meter.set_step(STEP_CONFIRM)
        try:
            self.confirm_delete.emit(title, paths, request)
            while not request.event.wait(0.2):
                if self._cancel.is_set():
                    return False
            return request.answer
        finally:
            self.meter.set_step(previous)

    def _fail_prepare(self, what: str, exc: Exception) -> bool:
        logger.error("%s failed: %s", what, exc, exc_info=True)
        self.prepared.emit([], [DeleteError(path=tr("Preparing…"), title="", reason=str(exc))])
        self._emit_finished(0, 0, 0, 0, False)
        return False

    def _prepare(self) -> bool:
        raw, self._raw_tasks = self._raw_tasks, []
        self.meter.set_step(STEP_PREPARE)
        try:
            self._hooks = self._extract_hooks(raw)
            failed_titles = self._run_pre_hooks(raw)
            self.meter.set_step(STEP_PREPARE)
            if failed_titles:
                raw = [t for t in raw if (str(t[2]) if len(t) > 2 else "") not in failed_titles]
            raw, guard_errors = self._guard_unmounted(raw)
        except Exception as exc:
            return self._fail_prepare("Pre-hooks", exc)
        if self._cancel.is_set():
            self._emit_finished(0, 0, 0, 0, True)
            return False
        try:
            result: AdvancedOptionsResult = apply_advanced_options(
                raw,
                confirm=self._ask_confirm if self._interactive else None,
                is_restore=self._is_restore,
                cancel=self._cancel,
                progress=self.meter.set_step,
            )
        except Exception as exc:
            return self._fail_prepare("Advanced options", exc)
        self._version_plans = list(result.version_plans)
        set_link_dests(result.link_dests)
        if self._version_plans:
            self.meter.reserve_tail()
        errors = [DeleteError(path=t, title=t, reason=tr("Pre-hook failed — entry skipped"))
                  for t in failed_titles]
        errors += [DeleteError(path=p, title=t, reason=m) for p, m, t in guard_errors]
        self.prepared.emit(result.deleted, errors + list(result.errors))
        if self._cancel.is_set():
            self._emit_finished(0, 0, 0, 0, True)
            return False
        self._configure(result.tasks)
        return True

    def _report_crashes(self, futs: list, tag: str, flusher: _Flusher) -> None:
        for exc in _run_futures(futs, self._cancel, tag):
            self._incomplete = True
            flusher.push(er=[(tag, str(exc), 0)], force=True)

    def _finalize_versions(self, flusher: _Flusher | None, tracker: _EntryTracker | None) -> None:
        plans, self._version_plans = self._version_plans, []
        if not plans:
            return
        aborted = self._cancel.is_set() or self._incomplete
        removed: list = []
        for plan in plans:
            if aborted or tracker is None:
                ok = False
            elif plan.title:
                ok = tracker.error_count(plan.title) == 0
            else:
                ok = flusher is not None and flusher.counts()[2] == 0
            deleted, errors = finalize_version(plan, ok, self._cancel, self.meter.set_step)
            removed.extend((d.path, d.reason, d.size) for d in deleted)
            for err in errors:
                logger.warning("Versioned archive [%s]: %s: %s", plan.title, err.path, err.reason)
        if removed and flusher is not None:
            flusher.push(de=removed, force=True)

    def _sync_local_destinations(self, flusher: _Flusher) -> None:
        dests = sorted({d for _s, d, _t, _x in self.tasks if is_local(d)})
        if not dests:
            return
        self.meter.set_step(STEP_SYNC)
        for path, err in sync_destinations(dests):
            logger.error("syncfs %s: %s", path, err)
            self._incomplete = True
            flusher.push(er=[(path, tr("Could not flush data to the destination device: {err}", err=err), 0)],
                         force=True)

    def _run_impl(self) -> None:
        pw: _SecurePw | None = None
        meter = self.meter
        flusher = _Flusher(self.batch_update, meter)
        tracker = _EntryTracker(self.entry_status)
        try:
            smb_tasks, ssh_tasks, local_tasks = [], [], []
            for s, d, t, exc in self.tasks:
                if is_smb(s) or is_smb(d):
                    smb_tasks.append((s, d, t, exc))
                elif is_ssh(s) or is_ssh(d):
                    ssh_tasks.append((s, d, t, exc))
                else:
                    local_tasks.append((s, d, t, exc))

            user = ""
            smb_tool_missing = False
            if smb_tasks:
                user, pw = _get_smb_credentials()
                smb_tool_missing = shutil.which("smbclient") is None
                if smb_tool_missing:
                    logger.error("smbclient binary not found — SMB task(s) will be reported as errors")

            space_warnings = _check_destination_space(self.tasks)
            if space_warnings:
                self.space_warnings.emit(space_warnings)

            all_tasks = local_tasks + ssh_tasks + smb_tasks
            self._started_titles = {t for _s, _d, t, _x in all_tasks if t}
            meter.set_step(STEP_SCAN)

            if not all_tasks:
                meter.finish_scan()
                self._emit_finished(0, 0, 0, 0, self._cancel.is_set())
                return

            ssh_units    = len(ssh_tasks)
            scan_lock    = threading.Lock()
            scan_pending = [(1 if local_tasks else 0) + (1 if smb_tasks else 0) + (1 if ssh_tasks else 0)]
            scan_emitted = [False]

            if ssh_units:
                meter.plan("ssh", ssh_units, ssh_units * COST_REMOTE_TASK)

            def _rescale() -> None:
                flusher.set_flush_thresh(_scale_params(meter.files_total())[1])

            def _on_local_plan(files: int, work: int, size: int) -> None:
                meter.plan("local", files, work, size)
                _rescale()

            def _on_smb_found(n: int) -> None:
                meter.plan("smb", n, n * COST_FILE)
                _rescale()

            def _scan_phase_done() -> None:
                with scan_lock:
                    scan_pending[0] -= 1
                    ready = scan_pending[0] <= 0 and not scan_emitted[0]
                    if ready:
                        scan_emitted[0] = True
                if ready:
                    _rescale()
                    if not self._cancel.is_set():
                        meter.finish_scan()

            def _phase_marker() -> "Callable[[], None]":
                fired = [False]

                def _mark() -> None:
                    if fired[0]:
                        return
                    fired[0] = True
                    _scan_phase_done()

                return _mark

            local_mark = _phase_marker()
            smb_mark = _phase_marker()

            def _local_pipeline() -> None:
                try:
                    if not self._cancel.is_set():
                        run_local_pipeline(
                            local_tasks, flusher, tracker,
                            meter=meter, cancel=self._cancel, report=self._report_crashes,
                            on_plan_change=_on_local_plan,
                            on_scan_done=local_mark,
                        )
                finally:
                    local_mark()

            def _ssh_pipeline() -> None:
                _scan_phase_done()
                if not self._cancel.is_set():
                    copy_ssh_tasks(ssh_tasks, mirror_pairs=self._mirror_pairs, is_restore=self._is_restore,
                                   flusher=flusher, tracker=tracker, meter=meter, cancel=self._cancel,
                                   report=self._report_crashes)

            def _smb_pipeline() -> None:
                try:
                    self._run_smb_pipeline(
                        smb_tasks, user, pw, smb_tool_missing,
                        flusher, tracker, _on_smb_found, smb_mark,
                    )
                finally:
                    smb_mark()

            pipelines = []
            if local_tasks:
                pipelines.append(_local_pipeline)
            if smb_tasks:
                pipelines.append(_smb_pipeline)
            if ssh_tasks:
                pipelines.append(_ssh_pipeline)

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(pipelines)) as pool:
                futs = [pool.submit(fn) for fn in pipelines]
                self._report_crashes(futs, "backend pipeline", flusher)

            if not scan_emitted[0] and not self._cancel.is_set():
                _rescale()
                meter.finish_scan()

            flusher.flush()
            tracker.emit_final()
            if self._version_plans:
                self._sync_local_destinations(flusher)
            self._finalize_versions(flusher, tracker)
            self._sync_local_destinations(flusher)
            self._run_post_hooks(all_tasks)
            flusher.flush()
            tracker.emit_final()
            self._emit_finished(*flusher.counts(), self._cancel.is_set())
        except Exception as exc:
            logger.error("CopyWorker critical: %s", exc, exc_info=True)
            self._incomplete = True
            try:
                flusher.push(er=[("CopyWorker", str(exc), 0)], force=True)
                tracker.emit_final()
                self._finalize_versions(flusher, tracker)
                self._sync_local_destinations(flusher)
                flusher.flush()
            except Exception as e:
                logger.debug("Error during fallback cleanup: %s", e)
            self._emit_finished(*flusher.counts(), self._cancel.is_set())
        finally:
            if pw is not None:
                pw.clear()

    def _run_smb_pipeline(self, smb_tasks: list, user: str, pw: "_SecurePw | None",
                          smb_tool_missing: bool, flusher: _Flusher, tracker: _EntryTracker,
                          on_found, scan_phase_done) -> None:
        if self._cancel.is_set():
            scan_phase_done()
            return

        if smb_tool_missing:
            msg = tr("'smbclient' not found — install the Samba client tools (e.g. package "
                     "'smbclient' / 'samba-client') to enable SMB backups")
            errors = [(s_ if is_smb(s_) else d_, msg, t_) for s_, d_, t_, *_ in smb_tasks]
            on_found(len(errors))
            scan_phase_done()
            _push_errors(flusher, tracker, errors)
            return

        unreachable, auth_failed, guest, no_share = self._probe_shares(smb_tasks, user, pw)
        dead = unreachable | auth_failed | no_share
        alive_tasks = smb_tasks
        smb_errors: list[tuple[str, str, str]] = []
        if dead:
            alive_tasks, pre_err = self._filter_dead_tasks(smb_tasks, dead, unreachable, no_share)
            smb_errors.extend(pre_err)

        expanded: list[_SmbJob] = []
        scan_errors: list = []
        smb_dirs: list[_SmbDir] = []
        if alive_tasks and not self._cancel.is_set():
            scanner = _SmbScanner(user, pw, guest, self._cancel, on_found, is_restore=self._is_restore)
            expanded, scan_errors, smb_dirs = scanner.resolve(alive_tasks)
        smb_errors.extend(scan_errors)

        on_found(len(expanded) + len(smb_errors))
        scan_phase_done()

        if self._cancel.is_set():
            return

        self._copy_smb_all(expanded, smb_errors, smb_dirs, user, pw, guest, flusher, tracker)

    def _probe_shares(self, smb_tasks, user, pw) -> tuple[set, set, bool, set]:
        unreachable: set[tuple[str, str]] = set()
        auth_failed: set[tuple[str, str]] = set()
        no_share: set[tuple[str, str]] = set()
        guest = False
        seen: set[tuple[str, str]] = set()
        shares: list = []

        for s, d, *_ in smb_tasks:
            if self._cancel.is_set():
                break
            h, sh, _ = _parse_smb(s if is_smb(s) else d)
            if (h, sh) not in seen:
                seen.add((h, sh))
                shares.append((h, sh))

        if not shares:
            return unreachable, auth_failed, guest, no_share

        lock = threading.Lock()

        def probe_one(_h: str, _sh: str) -> None:
            nonlocal guest
            if self._cancel.is_set():
                return
            result = _SmbClient(_h, _sh, user, pw).probe()
            with lock:
                if result == "timeout":
                    unreachable.add((_h, _sh))
                elif result == "auth":
                    auth_failed.add((_h, _sh))
                elif result == "share":
                    no_share.add((_h, _sh))
                elif result == "guest":
                    guest = True

        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(_SMB_WORKERS, len(shares))) as pool:
            futs = [pool.submit(probe_one, h, sh) for h, sh in shares]
            _run_futures(futs, self._cancel, "probe")

        return unreachable, auth_failed, guest, no_share

    @staticmethod
    def _filter_dead_tasks(smb_tasks: list,
                           dead_shares: "set | frozenset",
                           unreachable_shares: "set | frozenset",
                           missing_shares: "set | frozenset" = frozenset()) -> tuple[list, list]:
        alive: list = []
        errors: list = []
        for s, d, t, *rest in smb_tasks:
            excl = rest[0] if rest else frozenset()
            h, sh, _ = _parse_smb(s if is_smb(s) else d)
            if (h, sh) in dead_shares:
                if (h, sh) in unreachable_shares:
                    reason = "NT_STATUS_HOST_UNREACHABLE"
                elif (h, sh) in missing_shares:
                    reason = tr("Share not found")
                else:
                    reason = tr("Authentication failed")
                errors.append((s if is_smb(s) else d, reason, t))
            else:
                alive.append((s, d, t, excl))
        return alive, errors

    def _copy_smb_all(self, smb_expanded: list, smb_errors: list, smb_dirs: "list[_SmbDir]", user: str,
                      pw: "_SecurePw | None", guest: bool, flusher: _Flusher, tracker: _EntryTracker) -> None:
        cancel = self._cancel

        _push_errors(flusher, tracker, smb_errors)

        if not (smb_expanded or smb_dirs) or cancel.is_set():
            return

        share_groups: dict = {}
        for job in smb_expanded:
            grp = share_groups.setdefault((job.host, job.share), {"get": [], "put": [], "dirs": []})
            grp["get" if job.kind == "smb_get" else "put"].append(job)
        for d in smb_dirs:
            share_groups.setdefault((d.host, d.share), {"get": [], "put": [], "dirs": []})["dirs"].append(d)

        ri_cache: dict = {}
        ri_lock = threading.Lock()

        def run_share(host: str, share: str) -> None:
            group = share_groups[(host, share)]
            try:
                client = _SmbClient(host, share, user, pw, guest)
                processor = _ShareProcessor(client, cancel, flusher, tracker, ri_cache, ri_lock)
                processor.process(group["get"], group["put"], group["dirs"])
            except Exception as exc:
                logger.error("SMB share error //%s/%s: %s", host, share, exc)
                reason = tr("Share processing crashed: {exc}", exc=exc)
                _push_errors(flusher, tracker, [
                    ((_job.src_url if _job.kind == "smb_put"
                      else f"smb://{host}/{share}/{_job.remote_path}"), reason, _job.title)
                    for _job in group["get"] + group["put"]
                ] + [(_dir.src_path, reason, _dir.title) for _dir in group["dirs"]])

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(_SMB_WORKERS, len(share_groups))) as pool:
            futs = [pool.submit(run_share, h, sh) for h, sh in share_groups if not cancel.is_set()]
            self._report_crashes(futs, "SMB share thread", flusher)
