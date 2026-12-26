import threading
import time
from collections import deque
from dataclasses import dataclass

COST_FILE = 128 * 1024
COST_SKIP = 4 * 1024
COST_REMOTE_TASK = 64 * 1024 * 1024
_FLUSH_THRESH = 2_500
_FLUSH_INTERVAL = 0.3
_ENTRY_EMIT_SECS = 0.5
BAR_RANGE = 10_000
HEAD_RANGE = BAR_RANGE // 20
TAIL_RANGE = BAR_RANGE // 10

STEP_PREPARE = "prepare"
STEP_HOOKS = "hooks"
STEP_COMPARE = "compare"
STEP_CONFIRM = "confirm"
STEP_DELETE = "delete"
STEP_SCAN = "scan"
STEP_COPY = "copy"
STEP_SYNC = "sync"
STEP_VERSIONS = "versions"

_MEASURED_STEPS = frozenset({STEP_SCAN, STEP_COPY})
_COUNTED_STEPS = frozenset({STEP_DELETE, STEP_VERSIONS})

_tls = threading.local()


def file_cost(size: int) -> int:
    return COST_FILE + (size if size > 0 else 0)


def set_stream_sink(sink) -> None:
    _tls.sink = sink


def stream_sink():
    return getattr(_tls, "sink", None)


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    mins, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


@dataclass(frozen=True, slots=True)
class Snapshot:
    step: str
    step_done: int
    step_total: int
    scan_complete: bool
    head_reserved: bool
    tail_reserved: bool
    files_done: int
    files_total: int
    work_done: int
    work_total: int
    copied: int
    skipped: int
    errors: int
    deleted: int
    size_copied: int
    size_skipped: int
    size_deleted: int
    bytes_copied: int
    bytes_total: int


class ProgressMeter:

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._plans: dict[str, tuple[int, int, int]] = {}
        self._scan_complete = False
        self._head_reserved = False
        self._tail_reserved = False
        self._step = STEP_PREPARE
        self._step_done = 0
        self._step_total = 0
        self._acc: dict[str, list[int]] = {step: [0, 0] for step in _COUNTED_STEPS}
        self._cur: dict[str, list[int]] = {step: [0, 0] for step in _COUNTED_STEPS}
        self._files_done = 0
        self._work_done = 0
        self._inflight_work = 0
        self._inflight_bytes = 0
        self._copied = 0
        self._skipped = 0
        self._errors = 0
        self._deleted = 0
        self._size_copied = 0
        self._size_skipped = 0
        self._size_deleted = 0

    def plan(self, key: str, files: int, work: int, size: int = 0) -> None:
        with self._lock:
            self._plans[key] = (files, work, size)

    def finish_scan(self) -> None:
        with self._lock:
            self._scan_complete = True
            if self._step == STEP_SCAN:
                self._step = STEP_COPY
                self._step_done = 0
                self._step_total = 0

    def reserve_tail(self) -> None:
        with self._lock:
            self._tail_reserved = True

    def set_step(self, step: str, done: int = 0, total: int = 0) -> None:
        with self._lock:
            self._apply_step(step, done, total)

    def _apply_step(self, step: str, done: int, total: int) -> None:
        if step in _COUNTED_STEPS:
            if step == STEP_DELETE:
                self._head_reserved = True
            cur = self._cur[step]
            acc = self._acc[step]
            if done == 0 and total == 0:
                acc[0] += cur[0]
                acc[1] += cur[1]
                cur[0] = cur[1] = 0
            else:
                cur[0] = done
                cur[1] = max(total, done)
            done = acc[0] + cur[0]
            total = acc[1] + cur[1]
        self._step = step
        self._step_done = done
        self._step_total = total

    def current_step(self) -> str:
        with self._lock:
            return self._step

    def add_inflight(self, work: int, size: int = 0) -> None:
        with self._lock:
            self._inflight_work += work
            self._inflight_bytes += size

    def record(self, ok, sk, er, de, *, work: int, release_work: int = 0, release_size: int = 0) -> None:
        size_ok = size_sk = size_de = 0
        for item in ok:
            if item[2] > 0:
                size_ok += item[2]
        for item in sk:
            if item[2] > 0:
                size_sk += item[2]
        for item in de:
            if item[2] > 0:
                size_de += item[2]
        with self._lock:
            self._files_done += len(ok) + len(sk) + len(er)
            self._work_done += work
            self._inflight_work = max(0, self._inflight_work - release_work)
            self._inflight_bytes = max(0, self._inflight_bytes - release_size)
            self._copied += len(ok)
            self._skipped += len(sk)
            self._errors += len(er)
            self._deleted += len(de)
            self._size_copied += size_ok
            self._size_skipped += size_sk
            self._size_deleted += size_de

    def files_total(self) -> int:
        with self._lock:
            return sum(p[0] for p in self._plans.values())

    def counts(self) -> tuple[int, int, int, int]:
        with self._lock:
            return self._copied, self._skipped, self._errors, self._deleted

    def snapshot(self) -> Snapshot:
        with self._lock:
            files_total = 0
            work_total = 0
            bytes_total = 0
            for files, work, size in self._plans.values():
                files_total += files
                work_total += work
                bytes_total += size
            work_done = self._work_done + self._inflight_work
            if files_total < self._files_done:
                files_total = self._files_done
            if work_total < work_done:
                work_total = work_done
            return Snapshot(
                step=self._step,
                step_done=self._step_done,
                step_total=self._step_total,
                scan_complete=self._scan_complete,
                head_reserved=self._head_reserved,
                tail_reserved=self._tail_reserved,
                files_done=self._files_done,
                files_total=files_total,
                work_done=work_done,
                work_total=work_total,
                copied=self._copied,
                skipped=self._skipped,
                errors=self._errors,
                deleted=self._deleted,
                size_copied=self._size_copied,
                size_skipped=self._size_skipped,
                size_deleted=self._size_deleted,
                bytes_copied=self._size_copied + self._inflight_bytes,
                bytes_total=bytes_total,
            )


@dataclass(frozen=True, slots=True)
class ProgressView:
    step: str
    determinate: bool
    value: int
    pct: "int | None"
    files_done: int
    files_total: int
    step_done: int
    step_total: int
    speed_bps: "float | None"
    files_per_s: "float | None"
    eta_s: "int | None"


class ProgressModel:
    WINDOW_S = 8.0
    MIN_SPAN_S = 1.0

    def __init__(self) -> None:
        self._samples: deque[tuple[float, int, int, int]] = deque()
        self._floor = 0

    def update(self, snap: Snapshot, now: float, *, finished: bool = False, cancelled: bool = False) -> ProgressView:
        step = snap.step
        determinate = False
        value = 0
        pct: "int | None" = None

        low = HEAD_RANGE if snap.head_reserved else 0
        high = BAR_RANGE - TAIL_RANGE if snap.tail_reserved else BAR_RANGE
        ceiling = BAR_RANGE - 1

        if finished and not cancelled:
            determinate = True
            value = BAR_RANGE
            pct = 100
            self._floor = BAR_RANGE
        else:
            candidate = -1
            if step == STEP_DELETE and snap.step_total > 0:
                fraction = min(snap.step_done, snap.step_total)
                candidate = fraction * HEAD_RANGE // snap.step_total
            elif step == STEP_VERSIONS and snap.tail_reserved and snap.step_total > 0:
                fraction = min(snap.step_done, snap.step_total)
                candidate = high + fraction * TAIL_RANGE // snap.step_total
            elif snap.scan_complete and (step == STEP_COPY or finished):
                if snap.work_total > 0:
                    candidate = low + min(snap.work_done, snap.work_total) * (high - low) // snap.work_total
                elif step == STEP_COPY:
                    candidate = high
            if candidate >= 0:
                self._floor = max(self._floor, min(ceiling, candidate))
            if self._floor > 0:
                determinate = True
                value = self._floor
                pct = value // 100

        speed = None
        per_s = None
        eta = None
        if step in _MEASURED_STEPS and not finished:
            samples = self._samples
            samples.append((now, snap.bytes_copied, snap.files_done, snap.work_done))
            while len(samples) > 2 and now - samples[0][0] > self.WINDOW_S:
                samples.popleft()
            t0, b0, f0, w0 = samples[0]
            span = now - t0
            if span >= self.MIN_SPAN_S:
                if snap.bytes_copied > b0:
                    speed = (snap.bytes_copied - b0) / span
                if snap.files_done > f0:
                    per_s = (snap.files_done - f0) / span
                if step == STEP_COPY and snap.scan_complete and w0 < snap.work_done < snap.work_total:
                    eta = int((snap.work_total - snap.work_done) * span / (snap.work_done - w0))
        elif step not in _MEASURED_STEPS:
            self._samples.clear()

        return ProgressView(
            step=step,
            determinate=determinate,
            value=value,
            pct=pct,
            files_done=snap.files_done,
            files_total=snap.files_total,
            step_done=snap.step_done,
            step_total=snap.step_total,
            speed_bps=speed,
            files_per_s=per_s,
            eta_s=eta,
        )


def _bump_count(tc: dict, title: str, idx: int) -> None:
    counts = tc.get(title)
    if counts is None:
        counts = tc[title] = [0, 0, 0, 0]
    counts[idx] += 1


class _EntryTracker:

    __slots__ = ("_counts", "_emitted", "_last_emit", "_lock", "_signal")

    def __init__(self, signal=None) -> None:
        self._lock   = threading.Lock()
        self._signal = signal
        self._counts:  dict[str, list[int]] = {}
        self._emitted: dict[str, list[int]] = {}
        self._last_emit = time.monotonic()

    def batch_update(self, counts: dict) -> None:
        if not counts:
            return
        with self._lock:
            for title, vals in counts.items():
                if not title:
                    continue
                c = self._counts.get(title)
                if c is None:
                    c = self._counts[title] = [0, 0, 0, 0]
                c[0] += vals[0]
                c[1] += vals[1]
                c[2] += vals[2]
                c[3] += vals[3] if len(vals) > 3 else 0
        self.emit_deltas()

    def emit_deltas(self, *, force: bool = False) -> None:
        signal = self._signal
        if signal is None:
            return
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_emit) < _ENTRY_EMIT_SECS:
                return
            self._last_emit = now
            pending: list[tuple[str, list[int]]] = []
            for title, cur in self._counts.items():
                prev = self._emitted.get(title)
                if prev is None:
                    prev = self._emitted[title] = [0, 0, 0, 0]
                delta = [cur[i] - prev[i] for i in range(4)]
                if any(delta):
                    prev[:] = cur
                    pending.append((title, delta))
        for title, d in pending:
            signal.emit(title, d[0], d[1], d[2], d[3])

    def emit_final(self) -> None:
        self.emit_deltas(force=True)

    def error_count(self, title: str) -> int:
        with self._lock:
            c = self._counts.get(title)
            return c[2] if c else 0


class _Flusher:
    __slots__ = ("_de", "_er", "_flush_thresh", "_last_flush_t", "_lock", "_meter", "_ok", "_signal", "_sk")

    def __init__(self, signal, meter: ProgressMeter, flush_thresh: int = _FLUSH_THRESH) -> None:
        self._signal       = signal
        self._meter        = meter
        self._flush_thresh = flush_thresh
        self._lock         = threading.Lock()
        self._ok: list     = []
        self._sk: list     = []
        self._er: list     = []
        self._de: list     = []
        self._last_flush_t = time.monotonic()

    def counts(self) -> tuple[int, int, int, int]:
        return self._meter.counts()

    def set_flush_thresh(self, thresh: int) -> None:
        with self._lock:
            self._flush_thresh = thresh

    def push(self, ok=(), sk=(), er=(), de=(), *, work: "int | None" = None,
             release_work: int = 0, release_size: int = 0, force: bool = False) -> None:
        if ok or sk or er or de or release_work or release_size:
            if work is None:
                work = COST_FILE * (len(ok) + len(sk) + len(er))
            self._meter.record(ok, sk, er, de, work=work, release_work=release_work, release_size=release_size)
        now = time.monotonic()
        with self._lock:
            self._ok.extend(ok)
            self._sk.extend(sk)
            self._er.extend(er)
            self._de.extend(de)
            n = len(self._ok) + len(self._sk) + len(self._er) + len(self._de)
            if n == 0:
                return
            timed_out = (now - self._last_flush_t) >= _FLUSH_INTERVAL
            if not force and n < self._flush_thresh and not timed_out:
                return
            payload_ok, self._ok = self._ok, []
            payload_sk, self._sk = self._sk, []
            payload_er, self._er = self._er, []
            payload_de, self._de = self._de, []
            self._last_flush_t = now
        self._signal.emit(payload_ok, payload_sk, payload_er, payload_de)

    def flush(self) -> None:
        self.push(force=True)


def _push_errors(flusher: _Flusher, tracker: _EntryTracker,
                 errors: "list[tuple[str, str, str]]") -> None:
    if not errors:
        return
    flusher.push(er=[(src, msg, 0) for src, msg, _t in errors], force=True)
    counts: dict = {}
    for _src, _msg, title in errors:
        if title:
            counts.setdefault(title, [0, 0, 0, 0])[2] += 1
    if counts:
        tracker.batch_update(counts)
