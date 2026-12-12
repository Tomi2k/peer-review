"""Progress reporting for long Peer Review runs.

A run takes 10 to 40 minutes. This module tells the user three things and nothing else:
there is no answer yet (start box), where the run stands (one status line per interval, with a
bar, the stage, and the estimated rest), and that it finished (final line).

No model output ever passes through this module: every line is built from fixed labels, counts,
and clock readings. The rest-time estimate uses the median stage durations of earlier runs in the
same state directory and falls back to built-in defaults.

Everything here is optional for the result. A display, an estimate, a timings file, or a marker
that fails must never abort a run or keep its result from being stored, so the functions that a
run calls catch their own errors.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import select
import signal
import stat
import statistics
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, TextIO

try:
    import fcntl
except ImportError:  # no advisory file locks on this platform
    fcntl = None  # type: ignore[assignment]

from .config import ensure_private_dir, read_regular_file_bounded, validate_run_id, write_private_file

STAGE_ROUND1 = "round1"
STAGE_CRITIQUE = "critique"
STAGE_REVISION = "revision"
STAGE_MODERATOR = "moderator"
STAGE_ADVERSARIAL = "adversarial"
STAGE_ORDER = (STAGE_ROUND1, STAGE_CRITIQUE, STAGE_REVISION, STAGE_MODERATOR, STAGE_ADVERSARIAL)
# Stages that existed before the adversarial step; runs archived without stage timings cover these.
LEGACY_STAGES = (STAGE_ROUND1, STAGE_CRITIQUE, STAGE_REVISION, STAGE_MODERATOR)
# Optional stage (at most one round per run). It is not planned, has no estimate, and is shown
# without a stage number.
STAGE_CLARIFICATION = "clarification"
# A named part of a running stage, shown in place of the stage label.
STEP_MODERATOR_REVISION = "moderator_revision"

# Used until the state directory holds measured runs. Sum: 1500 s = 25 minutes.
DEFAULT_STAGE_SECONDS = {
    STAGE_ROUND1: 420.0,
    STAGE_CRITIQUE: 300.0,
    STAGE_REVISION: 360.0,
    STAGE_MODERATOR: 180.0,
    STAGE_ADVERSARIAL: 240.0,
}
DEFAULT_INTERVAL_SECONDS = 300.0
MIN_INTERVAL_SECONDS = 10.0
MAX_INTERVAL_SECONDS = 24 * 60 * 60.0
# A longer stage duration in the history is not a measurement but damage; it is left out.
MAX_STAGE_SECONDS = 6 * 60 * 60.0
MAX_HISTORY_RUNS = 20
# At most this many directories are opened for each run that may count, so that directories
# without usable timings cannot make the scan long.
HISTORY_SCAN_FACTOR = 5
MAX_HISTORY_FILE_BYTES = 64 * 1024 * 1024
MAX_TIMINGS_FILE_BYTES = 64 * 1024
TIMINGS_FILENAME = "timings.json"
BAR_WIDTH = 20
BOX_INNER_WIDTH = 55
# Longest wait for the ticker thread, and for a status line that is being written before the
# final line is given up.
EMIT_WAIT_SECONDS = 2.0

_TEXTS = {
    "en": {
        "labels": {
            STAGE_ROUND1: "Solve alone",
            STAGE_CRITIQUE: "Peer critique",
            STAGE_REVISION: "Revise",
            STAGE_MODERATOR: "Moderator draft",
            STAGE_ADVERSARIAL: "Hostile Judge",
            STAGE_CLARIFICATION: "Clarification round",
            STEP_MODERATOR_REVISION: "Moderator revision",
        },
        "box_title": "PEER REVIEW",
        "box_no_answer": "No answer yet. {n} models are working.",
        "box_no_answer_one": "No answer yet. 1 model is working.",
        "box_duration": "Expected duration: about {m} minutes",
        "box_duration_one": "Expected duration: about 1 minute",
        "stage": "Stage {i} of {n}",
        "units": "{d} of {t} done",
        "rest": "about {m} min left",
        "overrun": "longer than expected",
        "starting": "Starting",
        "done": "Done. The result follows.",
    },
    "de": {
        "labels": {
            STAGE_ROUND1: "Allein lösen",
            STAGE_CRITIQUE: "Kritik",
            STAGE_REVISION: "Überarbeiten",
            STAGE_MODERATOR: "Entwurf Moderator",
            STAGE_ADVERSARIAL: "Gegenprüfer",
            STAGE_CLARIFICATION: "Klärungsrunde",
            STEP_MODERATOR_REVISION: "Revision Moderator",
        },
        "box_title": "PEER REVIEW",
        "box_no_answer": "Noch keine Antwort. {n} Modelle arbeiten.",
        "box_no_answer_one": "Noch keine Antwort. 1 Modell arbeitet.",
        "box_duration": "Erwartete Dauer: rund {m} Minuten",
        "box_duration_one": "Erwartete Dauer: rund 1 Minute",
        "stage": "Stufe {i} von {n}",
        "units": "{d} von {t} fertig",
        "rest": "Rest rund {m} min",
        "overrun": "länger als erwartet",
        "starting": "Start",
        "done": "Fertig. Das Ergebnis folgt.",
    },
}

_ASCII_FALLBACK = str.maketrans(
    {
        "█": "#", "░": ".", "·": "-", "┌": "+", "┐": "+", "└": "+", "┘": "+", "─": "-", "│": "|",
        "ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss",
    }
)


def progress_interval_seconds(config: dict[str, Any]) -> float:
    """Read `review.progress_interval_seconds` (default 300). Only a number >= 10 is accepted.

    A value above one day counts as one day: the ticker cannot wait for an unbounded time.
    """
    raw = (config.get("review") or {}).get("progress_interval_seconds", DEFAULT_INTERVAL_SECONDS)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("review.progress_interval_seconds must be a number")
    try:
        value = float(raw)
    except OverflowError:  # an integer too large for a float
        value = math.inf
    if not math.isfinite(value):
        raise ValueError("review.progress_interval_seconds must be a number")
    if value < MIN_INTERVAL_SECONDS:
        raise ValueError(f"review.progress_interval_seconds must be >= {int(MIN_INTERVAL_SECONDS)}")
    return min(value, MAX_INTERVAL_SECONDS)


def _plain_ascii(text: str) -> str:
    return text.translate(_ASCII_FALLBACK).encode("ascii", "replace").decode("ascii")


def _writable_now(target: Any) -> bool:
    """False when a write would block, for example on a full pipe that nobody reads."""
    try:
        fd = target.fileno()
    except Exception:  # noqa: BLE001 - no descriptor (in-memory stream): write as usual
        return True
    try:
        return bool(select.select([], [fd], [], 0)[1])
    except Exception:  # noqa: BLE001 - select cannot judge this descriptor here: write as usual
        return True


def stream_emitter(stream: TextIO | None = None) -> Callable[[str], None]:
    """Line writer for a terminal stream (default: stderr). Never raises into the run.

    A line is dropped when there is no stream at all or when the stream cannot take it right now
    (a full pipe): progress output must not hold up the run.
    """

    def _emit(text: str) -> None:
        target = stream if stream is not None else sys.stderr
        if target is None:
            return
        try:
            if not _writable_now(target):
                return
            encoding = getattr(target, "encoding", None)
            if encoding:
                # A stream opened with errors="backslashreplace" would not raise but print escape
                # codes, so the check is made here.
                try:
                    text.encode(encoding)
                except (UnicodeError, LookupError):
                    text = _plain_ascii(text)
            try:
                target.write(text + "\n")
            except UnicodeEncodeError:
                target.write(_plain_ascii(text) + "\n")
            target.flush()
        except Exception:  # noqa: BLE001 - by design: the display never raises into the run
            pass

    return _emit


def _parse_utc(raw: Any) -> datetime | None:
    try:
        return datetime.strptime(str(raw), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _positive_seconds(raw: Any) -> float | None:
    """A plausible duration in seconds, or None (not a number, not positive, or beyond the limit)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        value = float(raw)
    except OverflowError:
        return None
    return value if math.isfinite(value) and 0 < value <= MAX_STAGE_SECONDS else None


def _read_json(path: Path, max_bytes: int = MAX_HISTORY_FILE_BYTES) -> dict[str, Any] | None:
    try:
        obj = json.loads(read_regular_file_bounded(path, max_bytes).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


# Generated run IDs start with their UTC start time, so these names sort by age.
_GENERATED_RUN_ID_RE = re.compile(r"^pr-[0-9]{8}-[0-9]{6}-")


def _history_run_dirs(runs_root: Path) -> list[Path]:
    """Archived run directories, newest first; directories with other names come last."""
    found: list[Path] = []
    for path in runs_root.iterdir():
        try:
            validate_run_id(path.name)
        except ValueError:
            continue
        if path.is_dir():
            found.append(path)
    return sorted(found, key=lambda p: (bool(_GENERATED_RUN_ID_RE.match(p.name)), p.name), reverse=True)


def _stage_samples(timings: dict[str, Any]) -> dict[str, float] | None:
    """Stage durations of one run that say something about a normal run.

    None: the object holds no stage durations at all. A stage in which a call failed is left
    out (an expired login ends a stage after seconds). Timings written without that list count
    only when the whole run was complete.
    """
    stages = timings.get("stages")
    if not isinstance(stages, dict):
        return None
    seconds: dict[str, float] = {}
    for key in STAGE_ORDER:
        value = _positive_seconds(stages.get(key))
        if value is not None:
            seconds[key] = value
    if not seconds:
        return None
    failed = timings.get("failed_stages")
    if isinstance(failed, list):
        return {key: value for key, value in seconds.items() if key not in failed}
    return seconds if timings.get("complete") is True else {}


def _run_samples(run_dir: Path) -> tuple[dict[str, float], float | None]:
    """(measured stage seconds, total seconds of a run archived before stage timings) of one run."""
    timings = _read_json(run_dir / TIMINGS_FILENAME, MAX_TIMINGS_FILE_BYTES)
    samples = _stage_samples(timings) if timings is not None else None
    if samples is not None:
        return samples, None
    result = _read_json(run_dir / "run_result.json")
    if result is None:
        return {}, None
    samples = _stage_samples({"complete": result.get("complete"), "stages": result.get("stage_timings")})
    if samples is not None:
        return samples, None
    if "stage_timings" in result or result.get("complete") is not True:
        return {}, None
    started, finished = _parse_utc(result.get("started_at_utc")), _parse_utc(result.get("finished_at_utc"))
    if started and finished:
        total = (finished - started).total_seconds()
        if 0 < total <= len(LEGACY_STAGES) * MAX_STAGE_SECONDS:
            return {}, total
    return {}, None


def _estimates_from_history(runs_root: Path, max_runs: int) -> dict[str, float]:
    estimates = dict(DEFAULT_STAGE_SECONDS)
    try:
        run_dirs = _history_run_dirs(runs_root)
    except OSError:
        return estimates

    samples: dict[str, list[float]] = {key: [] for key in STAGE_ORDER}
    legacy_totals: list[float] = []
    counted = 0
    for run_dir in run_dirs[: HISTORY_SCAN_FACTOR * max_runs]:
        if counted >= max_runs:
            break
        measured, legacy_total = _run_samples(run_dir)
        if measured:
            for key, seconds in measured.items():
                samples[key].append(seconds)
            counted += 1
        elif legacy_total is not None:
            legacy_totals.append(legacy_total)
            counted += 1

    legacy_scale = None
    if legacy_totals:
        legacy_scale = statistics.median(legacy_totals) / sum(DEFAULT_STAGE_SECONDS[key] for key in LEGACY_STAGES)
    for key in STAGE_ORDER:
        if samples[key]:
            estimates[key] = float(statistics.median(samples[key]))
        elif legacy_scale is not None and key in LEGACY_STAGES:
            estimates[key] = DEFAULT_STAGE_SECONDS[key] * legacy_scale
    if not all(math.isfinite(value) and value > 0 for value in estimates.values()):
        return dict(DEFAULT_STAGE_SECONDS)
    return estimates


def load_stage_estimates(state_dir: str | Path, max_runs: int = MAX_HISTORY_RUNS) -> dict[str, float]:
    """Expected seconds per stage, from the newest archived runs in `<state_dir>/runs`.

    1. A stage with measured durations (`timings.json` of earlier runs, else `stage_timings` in
       their `run_result.json`) gets their median. Stages in which a call failed do not count.
    2. A legacy stage without measurements is scaled so that the four legacy stages add up to the
       median total duration of complete runs archived before stage timings existed.
    3. Everything else keeps the built-in default.

    Never raises: history that is unreadable, oversized, or implausible is left out.
    """
    try:
        return _estimates_from_history(Path(state_dir).expanduser() / "runs", max(0, int(max_runs)))
    except Exception:  # noqa: BLE001 - by design: an estimate must never stop a run
        return dict(DEFAULT_STAGE_SECONDS)


def write_run_timings(
    run_dir: Path,
    *,
    run_id: str,
    complete: bool,
    total_seconds: float,
    stages: dict[str, float],
    failed_stages: Iterable[str] = (),
) -> None:
    """Archive the stage durations of one run; later runs read them for their rest-time estimate.

    `failed_stages` names the stages in which a call failed; later estimates leave those out.
    """
    ensure_private_dir(run_dir)
    payload = {
        "run_id": run_id,
        "complete": bool(complete),
        "total_seconds": round(float(total_seconds), 1),
        "stages": {key: round(float(value), 1) for key, value in stages.items()},
        "failed_stages": sorted({str(key) for key in failed_stages}),
    }
    write_private_file(run_dir / TIMINGS_FILENAME, json.dumps(payload, indent=2) + "\n")


class ProgressTracker:
    """Records stage timings and, when given an emitter, prints the box and the status lines.

    The runner drives it (`begin`, `start_stage`, `unit_done`, `stop_clock`, `announce_done`).
    Without an emitter it is silent and only measures, so every run archives its stage durations.
    An emitter that raises is ignored: output is never allowed to end the run.
    """

    def __init__(
        self,
        *,
        emit: Callable[[str], None] | None = None,
        language: str = "en",
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        state_dir: str | Path | None = None,
        estimates: dict[str, float] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._emit = emit
        self._texts = _TEXTS.get(str(language or "en").strip().lower()[:2], _TEXTS["en"])
        try:
            # A wait longer than the platform limit would end the ticker thread with an error.
            self._interval = min(float(interval_seconds), MAX_INTERVAL_SECONDS)
        except OverflowError:
            self._interval = MAX_INTERVAL_SECONDS
        self._state_dir = state_dir
        self._fixed_estimates = dict(estimates) if estimates is not None else None
        self._clock = clock
        self._lock = threading.Lock()
        # Held while a line is written, so that the final line cannot overtake a status line.
        self._emit_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._stages: list[str] = []
        self._estimates: dict[str, float] = dict(DEFAULT_STAGE_SECONDS)
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._done_announced = False
        self._current: str | None = None
        self._current_started: float = 0.0
        self._step: str | None = None
        self._durations: dict[str, float] = {}
        self._failed: set[str] = set()
        self._units_total = 0
        self._units_done = 0

    # ----- driven by the runner -------------------------------------------------------------

    def begin(self, stages: Iterable[str], participants: int) -> None:
        """Fix the stage list, load the estimates, print the start box, start the ticker."""
        planned = set(stages)
        wanted = [key for key in STAGE_ORDER if key in planned]
        estimates = self._load_estimates()
        with self._lock:
            if self._started_at is not None:
                return
            self._stages = wanted
            self._estimates = estimates
            self._started_at = self._clock()
        if self._emit is None:
            return
        try:
            box = self.render_box(participants)
        except Exception:  # noqa: BLE001 - by design: the display never raises into the run
            box = []
        for line in box:
            self._safe_emit(line)
        if self._interval > 0:
            thread = threading.Thread(target=self._tick_loop, name="peer-review-progress", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                return  # no thread to be had: the run goes on without the periodic line
            self._thread = thread

    def start_stage(self, key: str, units: int = 0) -> None:
        """Close the running stage and open `key`. `units` is the number of parallel calls in it."""
        with self._lock:
            now = self._clock()
            self._close_current(now)
            self._current = key
            self._current_started = now
            self._step = None
            self._units_total = max(0, int(units))
            self._units_done = 0

    def unit_done(self) -> None:
        with self._lock:
            if self._units_done < self._units_total:
                self._units_done += 1

    def set_step(self, step: str) -> None:
        """Name the part of the running stage that is at work; it replaces the stage label."""
        with self._lock:
            self._step = step

    def skip_stages(self, *keys: str) -> None:
        """Take planned stages out of the plan that can no longer run (stages that ran stay)."""
        with self._lock:
            self._stages = [
                key
                for key in self._stages
                if key not in keys or key in self._durations or key == self._current
            ]

    def mark_failed(self, key: str | None = None) -> None:
        """Note that a call failed in `key` (default: the running stage).

        The duration of such a stage says nothing about a normal run, so it is archived with a
        flag and later estimates leave it out.
        """
        with self._lock:
            stage = key or self._current
            if stage:
                self._failed.add(stage)

    def stop_clock(self) -> None:
        """Close the last stage and stop the ticker. The measurement ends here; nothing is printed."""
        self._stop.set()  # first, so that no tick renders the closed state
        with self._lock:
            if self._finished_at is None:
                now = self._clock()
                self._close_current(now)
                self._finished_at = now
        self._stop_ticker()

    def announce_done(self) -> None:
        """Print the final line (once). The runner calls it after the result is stored."""
        with self._lock:
            if self._done_announced or self._finished_at is None or self._started_at is None:
                return
            self._done_announced = True
            total = max(0.0, self._finished_at - self._started_at)
        if self._emit is None:
            return
        # A status line that is being written right now comes first. When its write hangs, the
        # final line is dropped: a missing line is better than lines in the wrong order.
        if not self._emit_lock.acquire(timeout=EMIT_WAIT_SECONDS):
            return
        try:
            self._safe_emit(f"{self._stamp(total)} {'█' * BAR_WIDTH} {self._texts['done']}")
        finally:
            self._emit_lock.release()

    def finish(self) -> None:
        """Close the last stage, stop the ticker, print the final line (once)."""
        self.stop_clock()
        self.announce_done()

    def close(self) -> None:
        """Stop the ticker without a final line (used when the run raised)."""
        self._stop_ticker()

    # ----- readings ---------------------------------------------------------------------------

    def stage_seconds(self) -> dict[str, float]:
        """Measured seconds per stage that ran (the running stage counts up to now)."""
        with self._lock:
            out = dict(self._durations)
            if self._current is not None:
                out[self._current] = out.get(self._current, 0.0) + (self._clock() - self._current_started)
            return out

    def failed_stages(self) -> list[str]:
        """Stages in which at least one call failed."""
        with self._lock:
            return sorted(self._failed)

    def total_seconds(self) -> float:
        with self._lock:
            if self._started_at is None:
                return 0.0
            end = self._finished_at if self._finished_at is not None else self._clock()
            return max(0.0, end - self._started_at)

    def expected_total_seconds(self) -> float:
        with self._lock:
            return sum(self._estimates.get(key, 0.0) for key in self._stages)

    def render_box(self, participants: int) -> list[str]:
        texts = self._texts
        minutes = max(1, int(round(self.expected_total_seconds() / 60.0)))
        first = (
            texts["box_no_answer_one"]
            if int(participants) == 1
            else texts["box_no_answer"].format(n=int(participants))
        )
        duration = texts["box_duration_one"] if minutes == 1 else texts["box_duration"].format(m=minutes)
        width = BOX_INNER_WIDTH - 2
        title = f"─ {texts['box_title']} "
        top = "┌" + title + "─" * max(0, BOX_INNER_WIDTH - len(title)) + "┐"
        rows = [f"│ {row[:width]:<{width}} │" for row in (first, duration)]
        return [top, *rows, "└" + "─" * BOX_INNER_WIDTH + "┘"]

    def render_line(self) -> str:
        """One status line: elapsed time, bar, stage, finished calls, estimated rest."""
        with self._lock:
            return self._render_line_locked()

    # ----- internals --------------------------------------------------------------------------

    def _load_estimates(self) -> dict[str, float]:
        estimates = dict(DEFAULT_STAGE_SECONDS)
        if self._fixed_estimates is not None:
            for key, raw in self._fixed_estimates.items():
                seconds = _positive_seconds(raw)
                if seconds is not None:
                    estimates[key] = seconds
        elif self._state_dir is not None:
            estimates = load_stage_estimates(self._state_dir)
        return estimates

    def _safe_emit(self, text: str) -> None:
        if self._emit is None:
            return
        try:
            self._emit(text)
        except Exception:  # noqa: BLE001 - by design: a failing emitter never ends the run
            pass

    def _render_line_locked(self) -> str:
        texts = self._texts
        now = self._clock()
        started = self._started_at if self._started_at is not None else now
        elapsed = max(0.0, now - started)
        remaining = self._remaining_locked(now)
        current = self._current
        total = elapsed + remaining
        filled = int(BAR_WIDTH * elapsed / total) if total > 0 else 0
        filled = max(0, min(BAR_WIDTH - 1, filled))  # the full bar belongs to the final line
        bar = "█" * filled + "░" * (BAR_WIDTH - filled)
        label = texts["labels"].get(self._step or "") or texts["labels"].get(current or "")
        overrun = False
        if current in self._stages:
            parts = [texts["stage"].format(i=self._stages.index(current) + 1, n=len(self._stages)), label]
            overrun = (now - self._current_started) > self._estimates.get(current, 0.0)
        elif label:
            parts = [label]  # an optional stage has no number
        else:
            parts = [texts["starting"]]
        if current is not None and label and self._units_total > 1:
            parts.append(texts["units"].format(d=self._units_done, t=self._units_total))
        parts.append(texts["rest"].format(m=max(1, math.ceil(remaining / 60.0))))
        if overrun:
            # The rest keeps its floor (below), so the line says why it no longer shrinks.
            parts.append(texts["overrun"])
        return f"{self._stamp(elapsed)} {bar} " + " · ".join(parts)

    def _close_current(self, now: float) -> None:
        if self._current is not None:
            self._durations[self._current] = self._durations.get(self._current, 0.0) + (now - self._current_started)
            self._current = None

    def _remaining_locked(self, now: float) -> float:
        if not self._stages:
            return 0.0
        if self._current in self._stages:
            index = self._stages.index(self._current)
            expected = self._estimates.get(self._current, 0.0)
            in_stage = now - self._current_started
            # A stage that overruns its estimate keeps a small rest instead of dropping to zero.
            rest = max(expected - in_stage, min(expected, max(30.0, 0.1 * expected)))
            later = self._stages[index + 1 :]
        else:
            rest = 0.0
            later = [key for key in self._stages if key not in self._durations]
        return rest + sum(self._estimates.get(key, 0.0) for key in later)

    @staticmethod
    def _stamp(seconds: float) -> str:
        whole = max(0, int(seconds))
        return f"{whole // 60:02d}:{whole % 60:02d}"

    def _tick_loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                with self._emit_lock:
                    with self._lock:
                        if self._stop.is_set() or self._finished_at is not None:
                            return
                        line = self._render_line_locked()
                    self._safe_emit(line)
            except Exception:  # noqa: BLE001 - by design: one bad tick does not end the ticker
                continue

    def _stop_ticker(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=EMIT_WAIT_SECONDS)
        self._thread = None


# ----- active-run marker (read by the optional Claude Code stop gate) ---------------------------

ACTIVE_DIRNAME = "active"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
MAX_MARKER_BYTES = 64 * 1024
MAX_SESSION_ID_CHARS = 128
MAX_EXPECTED_SECONDS = len(STAGE_ORDER) * MAX_STAGE_SECONDS
MARKER_LIVE = "live"
MARKER_DEAD = "dead"
MARKER_UNKNOWN = "unknown"

# `run-<pid>-<token>.json` is written under an advisory lock that its process holds until the run
# ends; `run-<pid>.json` (no token) is the form for platforms without such locks.
_MARKER_NAME_RE = re.compile(r"^run-([0-9]{1,10})(?:-([0-9a-f]{16}))?\.json$")
# Open descriptors that hold the locks of this process's markers, by marker path.
_MARKER_LOCKS: dict[str, int] = {}


def active_marker_path(state_dir: str | Path) -> Path:
    """Path for the marker of the next run of this process. Creates nothing.

    A caller that fixes the path first can remove the marker on every way out, also when the
    run is interrupted while the marker is being written.
    """
    token = f"-{secrets.token_hex(8)}" if fcntl is not None else ""
    return Path(state_dir).expanduser() / ACTIVE_DIRNAME / f"run-{os.getpid()}{token}.json"


def _pending_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.pending")


def _marker_seconds(raw: Any) -> int:
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(value):
        return 0
    return int(min(max(0.0, value), MAX_EXPECTED_SECONDS))


def write_active_marker(state_dir: str | Path, expected_seconds: float, path: Path | None = None) -> Path:
    """Record that this process runs a Peer Review, so a stop gate can hold back early verdicts.

    The marker holds no task text: only the PID, the start time, the expected duration, and the
    calling Claude Code session ID when the environment names one. A session ID longer than 128
    characters is not recorded: a cut ID would match no session, or the wrong one.

    Where advisory locks exist, the marker is locked before it becomes visible and stays locked
    until `remove_active_marker` or the end of the process. Readers then know a marker without a
    lock holder as left behind, whatever became of its PID.
    """
    active_dir = ensure_private_dir(Path(state_dir).expanduser() / ACTIVE_DIRNAME)
    _prune_dead_markers(active_dir)
    path = Path(path) if path is not None else active_dir / active_marker_path(state_dir).name
    name = _MARKER_NAME_RE.match(path.name)
    if name is None:
        raise ValueError(f"Not a marker file name: {path.name!r}")
    session = str(os.environ.get(SESSION_ENV, ""))
    payload = {
        "pid": os.getpid(),
        "started_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expected_seconds": _marker_seconds(expected_seconds),
        "session_id": session if len(session) <= MAX_SESSION_ID_CHARS else "",
    }
    content = json.dumps(payload, indent=2) + "\n"
    if name.group(2) is None:
        write_private_file(path, content)
        return path
    if fcntl is None:
        raise OSError("advisory file locks are not available on this platform")
    pending = _pending_path(path)
    key = str(path)
    fd = -1
    try:
        write_private_file(pending, content)
        fd = os.open(pending, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _MARKER_LOCKS[key] = fd  # registered before the marker becomes visible
        os.replace(pending, path)
    except BaseException:
        _MARKER_LOCKS.pop(key, None)
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            pending.unlink()
        except OSError:
            pass
        raise
    return path


def pid_alive(pid: int) -> bool:
    """False only when it is certain that no process has this PID.

    On Windows `os.kill(pid, 0)` would terminate the process, so no probe is made there and
    every PID counts as alive (the stop gate then relies on the marker's age limit alone).
    """
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError, ValueError):
        return False
    except OSError:
        return True
    return True


def marker_pid(path: Path, marker: Any) -> int | None:
    """The PID a marker stands for: the recorded one, or the one in the file name when the
    content records none. A recorded PID that is not a positive integer gives None."""
    if isinstance(marker, dict) and "pid" in marker:
        pid = marker["pid"]
        return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None
    name = _MARKER_NAME_RE.match(Path(path).name)
    if name is None or int(name.group(1)) <= 0:
        return None
    return int(name.group(1))


def _lock_holder_exists(path: Path) -> bool | None:
    """True when a process holds the lock of this marker, False when nobody does, None when
    that cannot be told (no lock support, not a regular file, not readable)."""
    if fcntl is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False  # closing the descriptor releases the probe lock
    except OSError:
        return None
    finally:
        os.close(fd)


def marker_state(path: Path, marker: Any) -> str:
    """`live`, `dead`, or `unknown`: the one liveness rule for the clean-up and the stop gate.

    A lock-protected marker is live exactly as long as its process holds the lock. That also
    covers a killed run whose PID went to another process. Every other marker falls back to the
    PID probe of `pid_alive`. `marker` is the parsed content (None when unreadable).
    """
    path = Path(path)
    name = _MARKER_NAME_RE.match(path.name)
    if name is not None and name.group(2) is not None:
        held = _lock_holder_exists(path)
        if held is not None:
            return MARKER_LIVE if held else MARKER_DEAD
    pid = marker_pid(path, marker)
    if pid is None:
        return MARKER_UNKNOWN
    return MARKER_LIVE if pid_alive(pid) else MARKER_DEAD


def _prune_dead_markers(active_dir: Path) -> None:
    """Drop markers of runs that no longer exist (a killed run cannot remove its own)."""
    try:
        paths = list(active_dir.glob("run-*.json"))
    except OSError:
        return
    for path in paths:
        if marker_state(path, _read_json(path, MAX_MARKER_BYTES)) == MARKER_DEAD:
            remove_active_marker(path)


def remove_active_marker(path: Path | None) -> None:
    """Remove a marker and release its lock. Safe to call twice and for a marker never written."""
    if path is None:
        return
    path = Path(path)
    for target in (path, _pending_path(path)):
        try:
            target.unlink()
        except OSError:
            pass
    fd = _MARKER_LOCKS.pop(str(path), None)
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def remove_marker_on_termination(path: Path) -> Callable[[], None]:
    """Remove the marker when SIGTERM or SIGHUP ends the process; returns the undo function.

    These signals end the interpreter without running `finally` blocks, so the marker would stay
    behind. The handler removes it, puts the default action back, and sends the signal again, so
    the process ends at once as it would without a handler (it does not wait for running calls).
    A signal that already has a handler or is ignored is left alone. Outside the main thread
    nothing is installed.
    """
    installed: list[int] = []

    def _handler(signum: int, _frame: Any) -> None:
        remove_active_marker(path)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    if os.name != "nt":
        for name in ("SIGTERM", "SIGHUP"):
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                if signal.getsignal(signum) is signal.SIG_DFL:
                    signal.signal(signum, _handler)
                    installed.append(signum)
            except (ValueError, OSError):  # not the main thread
                break

    def _restore() -> None:
        for signum in installed:
            try:
                if signal.getsignal(signum) is _handler:
                    signal.signal(signum, signal.SIG_DFL)
            except (ValueError, OSError):
                pass

    return _restore
