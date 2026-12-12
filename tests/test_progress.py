"""Tests for the start box, the periodic status line, stage timings, and the active-run marker."""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from peer_review import cli
from peer_review import progress as progress_module
from peer_review import review_runner
from peer_review.adapters import AdapterError
from peer_review.config import default_config, load_config
from peer_review.lineup_store import LineupStore
from peer_review.progress import (
    BAR_WIDTH,
    DEFAULT_STAGE_SECONDS,
    HISTORY_SCAN_FACTOR,
    MARKER_DEAD,
    MARKER_LIVE,
    MAX_HISTORY_RUNS,
    STAGE_ORDER,
    ProgressTracker,
    active_marker_path,
    load_stage_estimates,
    marker_state,
    progress_interval_seconds,
    remove_active_marker,
    remove_marker_on_termination,
    stream_emitter,
    write_active_marker,
    write_run_timings,
)
from peer_review.review_runner import run_peer_review
from test_adversarial_review import Harness, _lineup, _resp

FOUR_STAGES = list(STAGE_ORDER[:4])


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _tracker(language: str = "en", **kwargs):
    clock = FakeClock()
    lines: list[str] = []
    tracker = ProgressTracker(
        emit=lines.append, language=language, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS), clock=clock, **kwargs
    )
    return tracker, clock, lines


class StartBoxAndStatusLineTest(unittest.TestCase):
    def test_box_says_no_answer_yet_and_names_the_expected_duration(self) -> None:
        tracker, _, lines = _tracker()
        tracker.begin(STAGE_ORDER, participants=3)
        self.assertEqual(len(lines), 4)
        self.assertIn("PEER REVIEW", lines[0])
        self.assertIn("No answer yet. 3 models are working.", lines[1])
        self.assertIn("Expected duration: about 25 minutes", lines[2])
        self.assertEqual(len({len(line) for line in lines}), 1, lines)
        tracker.begin(STAGE_ORDER, participants=3)  # a second begin prints nothing
        self.assertEqual(len(lines), 4)

    def test_german_box_and_line(self) -> None:
        tracker, clock, lines = _tracker(language="de")
        tracker.begin(STAGE_ORDER, participants=3)
        self.assertIn("Noch keine Antwort. 3 Modelle arbeiten.", lines[1])
        self.assertIn("Erwartete Dauer: rund 25 Minuten", lines[2])
        tracker.start_stage("round1", units=3)
        clock.advance(300)
        tracker.unit_done()
        tracker.unit_done()
        self.assertEqual(
            tracker.render_line(),
            "05:00 " + "█" * 4 + "░" * 16 + " Stufe 1 von 5 · Allein lösen · 2 von 3 fertig · Rest rund 20 min",
        )
        tracker.finish()
        self.assertEqual(lines[-1], "05:00 " + "█" * BAR_WIDTH + " Fertig. Das Ergebnis folgt.")

    def test_line_shows_stage_units_and_rest_from_the_estimates(self) -> None:
        tracker, clock, _ = _tracker()
        tracker.begin(STAGE_ORDER, participants=3)
        self.assertIn("Starting · about 25 min left", tracker.render_line())
        tracker.start_stage("round1", units=3)
        clock.advance(300)
        tracker.unit_done()
        # 120 s left in stage 1 + 300 + 360 + 180 + 240 = 1200 s = 20 min; 300 of 1500 s = 4 of 20 cells.
        self.assertEqual(
            tracker.render_line(),
            "05:00 " + "█" * 4 + "░" * 16 + " Stage 1 of 5 · Solve alone · 1 of 3 done · about 20 min left",
        )
        clock.advance(120)
        tracker.start_stage("critique", units=3)
        clock.advance(300)
        tracker.start_stage("revision", units=3)
        clock.advance(360)
        tracker.start_stage("moderator")
        clock.advance(60)
        line = tracker.render_line()
        self.assertIn("Stage 4 of 5 · Moderator draft · about 6 min left", line)  # 120 s + 240 s
        self.assertNotIn("done", line)  # a single call has no unit counter
        tracker.start_stage("adversarial")
        clock.advance(10)
        self.assertIn("Stage 5 of 5 · Hostile Judge", tracker.render_line())

    def test_overrunning_stage_keeps_a_rest_and_the_bar_is_full_only_at_the_end(self) -> None:
        tracker, clock, lines = _tracker()
        tracker.begin(FOUR_STAGES, participants=3)
        tracker.start_stage("round1", units=3)
        clock.advance(100000)
        line = tracker.render_line()
        self.assertIn("Stage 1 of 4", line)
        self.assertIn("about 15 min left", line)  # 42 s floor + 300 + 360 + 180 = 882 s
        self.assertEqual(line.count("█"), BAR_WIDTH - 1)
        tracker.finish()
        tracker.finish()
        done_lines = [entry for entry in lines if "Done. The result follows." in entry]
        self.assertEqual(len(done_lines), 1)
        self.assertEqual(done_lines[0].count("█"), BAR_WIDTH)

    def test_stage_seconds_are_measured_also_without_an_emitter(self) -> None:
        clock = FakeClock()
        tracker = ProgressTracker(clock=clock)
        tracker.begin(STAGE_ORDER, participants=3)
        tracker.start_stage("round1", units=3)
        clock.advance(7)
        tracker.start_stage("critique", units=3)
        clock.advance(5)
        self.assertEqual(tracker.stage_seconds(), {"round1": 7.0, "critique": 5.0})
        tracker.finish()
        self.assertEqual(tracker.stage_seconds(), {"round1": 7.0, "critique": 5.0})
        self.assertEqual(tracker.total_seconds(), 12.0)

    def test_ticker_thread_prints_lines_and_stops(self) -> None:
        lines: list[str] = []
        tracker = ProgressTracker(emit=lines.append, interval_seconds=0.02, estimates=dict(DEFAULT_STAGE_SECONDS))
        tracker.begin(STAGE_ORDER, participants=3)
        tracker.start_stage("round1", units=3)
        deadline = time.monotonic() + 5.0
        while len(lines) < 6 and time.monotonic() < deadline:
            time.sleep(0.01)
        tracker.finish()
        self.assertGreaterEqual(len(lines), 6)
        self.assertIn("Stage 1 of 5 · Solve alone · 0 of 3 done", lines[4])
        count = len(lines)
        time.sleep(0.1)
        self.assertEqual(len(lines), count)
        self.assertIn("Done. The result follows.", lines[-1])

    def test_emitter_falls_back_to_ascii_and_never_raises(self) -> None:
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii")
        emit = stream_emitter(stream)
        emit("05:00 ██░░ Stufe 1 von 5 · Allein lösen")
        self.assertEqual(raw.getvalue().decode("ascii"), "05:00 ##.. Stufe 1 von 5 - Allein loesen\n")
        stream.close()
        emit("no crash on a closed stream")


class StageEstimateTest(unittest.TestCase):
    def test_defaults_without_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_stage_estimates(tmp), DEFAULT_STAGE_SECONDS)
            self.assertEqual(sum(DEFAULT_STAGE_SECONDS.values()), 1500.0)

    def test_median_of_measured_stage_durations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for index, round1 in enumerate((100.0, 900.0, 200.0)):
                write_run_timings(
                    Path(tmp) / "runs" / f"pr-2026121{index}-000000-aaaaaaaa",
                    run_id="x", complete=True, total_seconds=round1 + 50, stages={"round1": round1, "adversarial": 50.0},
                )
            estimates = load_stage_estimates(tmp)
            self.assertEqual(estimates["round1"], 200.0)
            self.assertEqual(estimates["adversarial"], 50.0)
            self.assertEqual(estimates["critique"], DEFAULT_STAGE_SECONDS["critique"])  # never measured

    def test_runs_archived_before_stage_timings_scale_the_legacy_stages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"

            def legacy(name: str, started: str, finished: str, complete: bool = True) -> None:
                (runs / name).mkdir(parents=True)
                (runs / name / "run_result.json").write_text(
                    json.dumps({"complete": complete, "started_at_utc": started, "finished_at_utc": finished}),
                    encoding="utf-8",
                )

            legacy("pr-20261201-000000-a", "2026-12-01T00:00:00Z", "2026-12-01T00:42:00Z")  # 2520 s
            legacy("pr-20261202-000000-b", "2026-12-02T00:00:00Z", "2026-12-02T00:10:00Z", complete=False)
            (runs / "pr-20261203-000000-c").mkdir()
            (runs / "pr-20261203-000000-c" / "run_result.json").write_text("{broken", encoding="utf-8")
            estimates = load_stage_estimates(tmp)
            # 2520 s over the four legacy stages (default sum 1260 s) doubles each of them.
            self.assertEqual(estimates["round1"], 840.0)
            self.assertEqual(estimates["moderator"], 360.0)
            self.assertEqual(estimates["adversarial"], DEFAULT_STAGE_SECONDS["adversarial"])

    def test_interval_setting_is_validated(self) -> None:
        self.assertEqual(progress_interval_seconds({}), 300.0)
        self.assertEqual(progress_interval_seconds({"review": {"progress_interval_seconds": 120}}), 120.0)
        for bad in (5, "300", True, float("nan")):
            with self.assertRaises(ValueError):
                progress_interval_seconds({"review": {"progress_interval_seconds": bad}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"state_dir": tmp, "review": {"progress_interval_seconds": 5}}), encoding="utf-8")
            cfg_path.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(cfg_path)


class RunnerProgressTest(unittest.TestCase):
    def _config(self, tmp: str) -> dict:
        from peer_review.config import default_config

        cfg = default_config()
        cfg["state_dir"] = tmp
        cfg["moderator"] = {"mode": "provider", "provider": "anthropic", "backend": "api", "model_id": "mod-1", "effort": "high"}
        LineupStore(tmp).activate(_lineup())
        return cfg

    def test_run_reports_five_stages_and_archives_their_durations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lines: list[str] = []
            units: list[int] = []

            class Counting(ProgressTracker):
                def unit_done(self) -> None:
                    units.append(1)
                    super().unit_done()

            tracker = Counting(emit=lines.append, interval_seconds=0, state_dir=tmp)
            res = run_peer_review(task="Fix add()", config=self._config(tmp), invoker=Harness(), progress=tracker)
            self.assertIn("No answer yet. 3 models are working.", lines[1])
            self.assertIn("Done. The result follows.", lines[-1])
            self.assertEqual(len(units), 9)  # 3 seats in each of the 3 parallel stages
            self.assertEqual(list(res.stage_timings), list(STAGE_ORDER))
            archived = json.loads((Path(res.artifact_dir) / "timings.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(archived["stages"]), sorted(STAGE_ORDER))
            self.assertTrue(archived["complete"])
            self.assertEqual(json.loads((Path(res.artifact_dir) / "run_result.json").read_text(encoding="utf-8"))["stage_timings"], res.stage_timings)
            # The next run reads these durations for its estimate.
            self.assertEqual(load_stage_estimates(tmp)["round1"], archived["stages"]["round1"] or DEFAULT_STAGE_SECONDS["round1"])

    def test_stage_list_shrinks_without_adversarial_step_and_in_caller_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = run_peer_review(task="Fix add()", config=self._config(tmp), invoker=Harness(), skip_adversarial=True)
            self.assertEqual(list(res.stage_timings), FOUR_STAGES)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp)
            cfg["moderator"]["mode"] = "caller"
            lines: list[str] = []
            tracker = ProgressTracker(emit=lines.append, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
            res = run_peer_review(task="Fix add()", config=cfg, invoker=Harness(), progress=tracker)
            self.assertEqual(list(res.stage_timings), list(STAGE_ORDER[:3]))
            self.assertIn("about 18 minutes", lines[2])  # 420 + 300 + 360 s


class ActiveMarkerAndCliTest(unittest.TestCase):
    def test_marker_holds_pid_and_session_and_dead_markers_are_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait()
            active = Path(tmp) / "active"
            active.mkdir()
            stale = active / f"run-{dead.pid}.json"
            stale.write_text("{}", encoding="utf-8")
            with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sess-1"}):
                path = write_active_marker(tmp, 1500.4)
            self.assertFalse(stale.exists())
            marker = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(marker["pid"], os.getpid())
            self.assertEqual(marker["session_id"], "sess-1")
            self.assertEqual(marker["expected_seconds"], 1500)
            self.assertEqual(sorted(marker), ["expected_seconds", "pid", "session_id", "started_at_utc"])
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            remove_active_marker(path)
            remove_active_marker(path)  # idempotent
            self.assertFalse(path.exists())

    def test_cli_sets_marker_during_the_run_and_passes_tracker_and_switches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"state_dir": tmp, "language": "de"}), encoding="utf-8")
            cfg_path.chmod(0o600)
            seen: list[dict] = []

            def fake_run(**kwargs):
                markers = list((Path(tmp) / "active").glob("run-*.json"))
                seen.append({"markers": len(markers), "long_list": kwargs["adversarial_long_list"], "tracker": kwargs["progress"]})
                if kwargs["task"] == "boom":
                    raise RuntimeError("simulated crash")
                return mock.Mock(
                    final_answer="ok", incomplete_reason="", artifact_dir=tmp, run_id="pr-x", packet_sha256="0" * 64, complete=True,
                    adversarial={"status": "completed", "long_list_protocol": {"candidate_count": 35, "adopted_late": 1, "adopted_total": 2, "first_page_size": 12}}
                    if kwargs["adversarial_long_list"]
                    else {"status": "completed"},
                )

            stderr = io.StringIO()
            base = ["--config", str(cfg_path), "run", "--task"]
            with mock.patch.object(cli, "run_peer_review", side_effect=fake_run), mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("PEER_REVIEW_NESTED", None)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    self.assertEqual(cli.main(base + ["t"]), 0)
                    self.assertEqual(cli.main(base + ["t", "--long-list", "--no-progress"]), 0)
                    with self.assertRaises(RuntimeError):
                        cli.main(base + ["boom"])
            self.assertEqual([entry["markers"] for entry in seen], [1, 1, 1])
            self.assertEqual(list((Path(tmp) / "active").glob("run-*.json")), [])  # removed, also after the crash
            self.assertEqual([entry["long_list"] for entry in seen], [False, True, False])
            self.assertIsNotNone(seen[0]["tracker"]._emit)
            self.assertIsNone(seen[1]["tracker"]._emit)
            self.assertEqual(seen[0]["tracker"]._texts["done"], "Fertig. Das Ergebnis folgt.")
            self.assertIn("Long list: 35 candidates, 1 of 2 adopted findings from rank 13 or later", stderr.getvalue())


def _provider_config(tmp: str) -> dict:
    cfg = default_config()
    cfg["state_dir"] = tmp
    cfg["moderator"] = {"mode": "provider", "provider": "anthropic", "backend": "api", "model_id": "mod-1", "effort": "high"}
    LineupStore(tmp).activate(_lineup())
    return cfg


def _history_run(tmp: str, name: str, *, timings: str | dict | None = None, result: dict | None = None) -> Path:
    run_dir = Path(tmp) / "runs" / name
    run_dir.mkdir(parents=True)
    if timings is not None:
        text = timings if isinstance(timings, str) else json.dumps(timings)
        (run_dir / "timings.json").write_text(text, encoding="utf-8")
    if result is not None:
        (run_dir / "run_result.json").write_text(json.dumps(result), encoding="utf-8")
    return run_dir


def _cli_config(tmp: str, **settings) -> Path:
    cfg_path = Path(tmp) / "config.json"
    cfg_path.write_text(json.dumps({"state_dir": tmp, **settings}), encoding="utf-8")
    cfg_path.chmod(0o600)
    return cfg_path


def _cli_result(tmp: str) -> mock.Mock:
    return mock.Mock(
        final_answer="ok", incomplete_reason="", artifact_dir=tmp, run_id="pr-x", packet_sha256="0" * 64,
        complete=True, adversarial={"status": "completed"},
    )


def _run_cli(argv: list[str], fake_run) -> int:
    with mock.patch.object(cli, "run_peer_review", side_effect=fake_run), mock.patch.dict("os.environ", {}, clear=False) as env:
        env.pop("PEER_REVIEW_NESTED", None)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.main(argv)


def _markers(tmp: str) -> list[Path]:
    return sorted((Path(tmp) / "active").glob("run-*.json"))


class TickingHarness(Harness):
    """Mock invoker that moves a fake clock by one second per model call, so stage durations are exact."""

    def __init__(self, clock: FakeClock, **kwargs) -> None:
        super().__init__(**kwargs)
        self.clock = clock
        self._clock_lock = threading.Lock()

    def __call__(self, **kwargs):
        with self._clock_lock:
            self.clock.advance(1.0)
        return super().__call__(**kwargs)


HOSTILE_TIMINGS = {
    "number too large for a float": '{"complete": true, "stages": {"round1": 1' + "0" * 400 + "}}",
    "nesting too deep to parse": "[" * 60000,
    "durations that add up to infinity": '{"complete": true, "stages": {"round1": 1e308, "critique": 1e308}}',
    "stages as a list": '{"complete": true, "stages": [1, 2]}',
    "empty object": "{}",
    "file above the size limit": '{"complete": true, "stages": {"round1": 5.0}}' + " " * (64 * 1024),
}


class HostileHistoryTest(unittest.TestCase):
    """A damaged or manipulated timings file must never stop a run."""

    def _hostile_state(self, tmp: str, text: str) -> None:
        for index in range(2):
            _history_run(tmp, f"pr-2026121{index}-000000-aaaaaaaa", timings=text)

    def test_unusable_timings_fall_back_to_the_defaults(self) -> None:
        for label, text in HOSTILE_TIMINGS.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                self._hostile_state(tmp, text)
                self.assertEqual(load_stage_estimates(tmp), DEFAULT_STAGE_SECONDS)

    def test_recursion_error_of_the_parser_counts_as_unreadable(self) -> None:
        # Older interpreters raise RecursionError for deeply nested JSON; newer ones parse it.
        with tempfile.TemporaryDirectory() as tmp:
            self._hostile_state(tmp, '{"complete": true, "stages": {"round1": 5.0}}')
            path = Path(tmp) / "runs" / "pr-20261210-000000-aaaaaaaa" / "timings.json"
            with mock.patch.object(progress_module.json, "loads", side_effect=RecursionError("maximum recursion depth exceeded")):
                self.assertIsNone(progress_module._read_json(path))
                self.assertEqual(load_stage_estimates(tmp), DEFAULT_STAGE_SECONDS)
            self.assertEqual(load_stage_estimates(tmp)["round1"], 5.0)

    def test_implausible_duration_is_left_out_and_the_rest_of_the_history_counts(self) -> None:
        for value, kept in ((10**400, None), (1e308, None), (21601, None), (-1, None), (True, None), (21600, 21600.0), (0.5, 0.5)):
            self.assertEqual(progress_module._positive_seconds(value), kept)
        with tempfile.TemporaryDirectory() as tmp:
            _history_run(tmp, "pr-20261210-000000-aaaaaaaa", timings='{"complete": true, "stages": {"round1": 1' + "0" * 400 + ', "critique": 200.0}}')
            _history_run(tmp, "pr-20261211-000000-aaaaaaaa", timings={"complete": True, "stages": {"round1": 100.0}})
            estimates = load_stage_estimates(tmp)
            self.assertEqual((estimates["round1"], estimates["critique"]), (100.0, 200.0))

    def test_cli_run_starts_with_unusable_timings(self) -> None:
        for label, text in HOSTILE_TIMINGS.items():
            for extra in ([], ["--no-progress"]):
                with self.subTest(label, extra=extra), tempfile.TemporaryDirectory() as tmp:
                    self._hostile_state(tmp, text)
                    seen: list[dict] = []

                    def fake_run(**kwargs):
                        seen.append(json.loads(_markers(tmp)[0].read_text(encoding="utf-8")))
                        return _cli_result(tmp)

                    argv = ["--config", str(_cli_config(tmp)), "run", "--task", "t", *extra]
                    self.assertEqual(_run_cli(argv, fake_run), 0)
                    self.assertEqual(seen[0]["expected_seconds"], 1500)
                    self.assertEqual(_markers(tmp), [])

    def test_run_with_a_history_reading_tracker_completes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _provider_config(tmp)
            self._hostile_state(tmp, HOSTILE_TIMINGS["durations that add up to infinity"])
            lines: list[str] = []
            tracker = ProgressTracker(emit=lines.append, interval_seconds=0, state_dir=tmp)
            res = run_peer_review(task="Fix add()", config=cfg, invoker=Harness(), progress=tracker)
            self.assertTrue(res.complete)
            self.assertIn("about 25 minutes", lines[2])

    def test_estimates_given_by_a_caller_are_checked_too(self) -> None:
        lines: list[str] = []
        tracker = ProgressTracker(
            emit=lines.append, interval_seconds=0, estimates={"round1": float("inf"), "critique": float("nan"), "revision": -1}
        )
        tracker.begin(STAGE_ORDER, participants=3)
        self.assertIn("about 25 minutes", lines[2])
        self.assertEqual(tracker.expected_total_seconds(), 1500.0)


class EstimateSourceTest(unittest.TestCase):
    def test_exact_stage_durations_feed_the_next_estimate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            res = run_peer_review(
                task="Fix add()", config=_provider_config(tmp), invoker=TickingHarness(clock), progress=ProgressTracker(clock=clock)
            )
            # One second per call: 3 seats per parallel stage, the clarification check counts to the
            # revision stage, and the last stage holds the judge call and the Moderator revision.
            measured = {"round1": 3.0, "critique": 3.0, "revision": 4.0, "moderator": 1.0, "adversarial": 2.0}
            archived = json.loads((Path(res.artifact_dir) / "timings.json").read_text(encoding="utf-8"))
            self.assertEqual(archived["stages"], measured)
            self.assertEqual(archived["failed_stages"], [])
            self.assertEqual(load_stage_estimates(tmp), measured)

    def test_stage_with_a_failed_call_is_flagged_and_left_out(self) -> None:
        class OneCritiqueFails(TickingHarness):
            def __call__(self, **kwargs):
                if "Peer Critique" in kwargs["prompt"].splitlines()[0] and kwargs["provider"] == "google":
                    raise AdapterError("login expired")
                return super().__call__(**kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            res = run_peer_review(
                task="Fix add()", config=_provider_config(tmp), invoker=OneCritiqueFails(clock), progress=ProgressTracker(clock=clock)
            )
            self.assertFalse(res.complete)
            archived = json.loads((Path(res.artifact_dir) / "timings.json").read_text(encoding="utf-8"))
            self.assertEqual(archived["failed_stages"], ["critique"])
            estimates = load_stage_estimates(tmp)
            self.assertEqual(estimates["critique"], DEFAULT_STAGE_SECONDS["critique"])
            self.assertEqual(estimates["round1"], 3.0)  # the stages without a failure still count

    def test_incomplete_run_without_failure_flags_does_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(3):  # three runs that died in stage 1 after 5 s
                _history_run(tmp, f"pr-2026121{index}-000000-aaaaaaaa", timings={"complete": False, "stages": {"round1": 5.0}})
            self.assertEqual(load_stage_estimates(tmp), DEFAULT_STAGE_SECONDS)
            _history_run(tmp, "pr-20261220-000000-aaaaaaaa", timings={"complete": True, "stages": {"round1": 500.0}})
            self.assertEqual(load_stage_estimates(tmp)["round1"], 500.0)

    def test_stage_timings_of_the_run_result_come_before_the_legacy_scaling(self) -> None:
        stages = {"round1": 400.0, "critique": 300.0, "revision": 350.0, "moderator": 200.0, "adversarial": 250.0}
        result = {"complete": True, "started_at_utc": "2026-12-01T00:00:00Z", "finished_at_utc": "2026-12-01T00:25:00Z", "stage_timings": stages}
        for timings in (None, "{}", "{broken"):
            with self.subTest(timings=timings), tempfile.TemporaryDirectory() as tmp:
                _history_run(tmp, "pr-20261201-000000-aaaaaaaa", timings=timings, result=result)
                estimates = load_stage_estimates(tmp)
                self.assertEqual(estimates, stages)
                self.assertEqual(sum(estimates.values()), 1500.0)  # the adversarial stage is not added twice

    def test_run_result_with_empty_stage_timings_is_not_scaled_as_a_legacy_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = {"complete": True, "started_at_utc": "2026-12-01T00:00:00Z", "finished_at_utc": "2026-12-01T00:42:00Z", "stage_timings": {}}
            _history_run(tmp, "pr-20261201-000000-aaaaaaaa", result=result)
            self.assertEqual(load_stage_estimates(tmp), DEFAULT_STAGE_SECONDS)

    def test_foreign_and_empty_directories_do_not_crowd_out_measured_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _history_run(tmp, "pr-20261201-000000-aaaaaaaa", timings={"complete": True, "stages": {"round1": 111.0}})
            for index in range(30):
                _history_run(tmp, f"zz-test-{index:02d}")  # sorts after every generated run ID
                _history_run(tmp, f"pr-20261202-0000{index:02d}-bbbbbbbb")  # newer, but holds no timings
            (Path(tmp) / "runs" / "not a run id").mkdir()
            self.assertEqual(load_stage_estimates(tmp)["round1"], 111.0)

    def test_history_scan_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(HISTORY_SCAN_FACTOR * MAX_HISTORY_RUNS + 20):
                _history_run(tmp, f"pr-20261202-{index:06d}-bbbbbbbb")
            with mock.patch.object(progress_module, "_run_samples", wraps=progress_module._run_samples) as reader:
                self.assertEqual(load_stage_estimates(tmp), DEFAULT_STAGE_SECONDS)
            self.assertEqual(reader.call_count, HISTORY_SCAN_FACTOR * MAX_HISTORY_RUNS)


class DisplayNeverStopsTheRunTest(unittest.TestCase):
    """Output problems must not abort a run, block it, or keep its result from being stored."""

    def test_missing_stderr_is_silent(self) -> None:
        with mock.patch.object(sys, "stderr", None):
            emit = stream_emitter(None)
            emit("no stream to write to")
            tracker = ProgressTracker(emit=emit, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
            tracker.begin(STAGE_ORDER, participants=3)
            tracker.start_stage("round1", units=3)
            tracker.finish()

    def test_ascii_form_is_used_when_the_stream_would_print_escape_codes(self) -> None:
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii", errors="backslashreplace")  # as a redirected stderr is opened
        stream_emitter(stream)("05:00 ██░░ Stufe 1 von 5 · Allein lösen")
        self.assertEqual(raw.getvalue().decode("ascii"), "05:00 ##.. Stufe 1 von 5 - Allein loesen\n")

    @unittest.skipUnless(hasattr(os, "set_blocking"), "needs POSIX pipes")
    def test_full_pipe_drops_the_line_instead_of_blocking(self) -> None:
        read_fd, write_fd = os.pipe()
        try:
            stream = os.fdopen(write_fd, "w", encoding="utf-8", closefd=False)
            emit = stream_emitter(stream)
            emit("first line")  # a pipe with room takes the line
            self.assertEqual(os.read(read_fd, 100), b"first line\n")
            os.set_blocking(write_fd, False)
            chunk = b"x" * 65536
            while chunk:  # fill the pipe to the last byte; nobody reads it
                try:
                    os.write(write_fd, chunk)
                except BlockingIOError:
                    chunk = chunk[: len(chunk) // 2]
            os.set_blocking(write_fd, True)
            worker = threading.Thread(target=emit, args=("05:00 status line",), daemon=True)
            worker.start()
            worker.join(5.0)
            self.assertFalse(worker.is_alive(), "the emitter blocked on a full pipe")
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_emitter_that_raises_never_costs_the_result(self) -> None:
        def always(text: str) -> None:
            raise OSError("stream is gone")

        def at_the_end(text: str) -> None:
            if "Done." in text:
                raise OSError("stream is gone")

        def not_an_os_error(text: str) -> None:
            raise AttributeError("'NoneType' object has no attribute 'write'")

        for emit in (always, at_the_end, not_an_os_error):
            with self.subTest(emit=emit.__name__), tempfile.TemporaryDirectory() as tmp:
                tracker = ProgressTracker(emit=emit, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
                res = run_peer_review(task="Fix add()", config=_provider_config(tmp), invoker=Harness(), progress=tracker)
                self.assertTrue(res.complete)
                self.assertTrue((Path(res.artifact_dir) / "final_answer.md").is_file())
                self.assertTrue((Path(res.artifact_dir) / "timings.json").is_file())

    def test_final_line_comes_after_the_result_is_stored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stored: list[int] = []

            def emit(text: str) -> None:
                if "Done." in text:
                    stored.append(len(list((Path(tmp) / "runs").glob("*/final_answer.md"))))

            tracker = ProgressTracker(emit=emit, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
            run_peer_review(task="Fix add()", config=_provider_config(tmp), invoker=Harness(), progress=tracker)
            self.assertEqual(stored, [1])

    def test_failing_timings_file_does_not_cost_the_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lines: list[str] = []
            tracker = ProgressTracker(emit=lines.append, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
            with mock.patch.object(review_runner, "write_run_timings", side_effect=OSError("No space left on device")):
                res = run_peer_review(task="Fix add()", config=_provider_config(tmp), invoker=Harness(), progress=tracker)
            self.assertTrue(res.complete)
            run_dir = Path(res.artifact_dir)
            self.assertTrue((run_dir / "final_answer.md").is_file())
            self.assertTrue((run_dir / "run_result.json").is_file())
            self.assertFalse((run_dir / "timings.json").exists())
            self.assertIn("Done. The result follows.", lines[-1])

    def test_no_final_line_when_storing_the_result_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lines: list[str] = []
            tracker = ProgressTracker(emit=lines.append, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
            real_write = review_runner.write_private_file

            def failing_write(path, content):
                if Path(path).name == "final_answer.md":
                    raise OSError("No space left on device")
                real_write(path, content)

            with mock.patch.object(review_runner, "write_private_file", side_effect=failing_write):
                with self.assertRaises(OSError):
                    run_peer_review(task="Fix add()", config=_provider_config(tmp), invoker=Harness(), progress=tracker)
            self.assertEqual(len(lines), 4)  # the start box only: "Done" must not promise a result

    def test_ticker_stops_when_an_error_leaves_the_runner(self) -> None:
        def unexpected(**kwargs):
            raise TypeError("not one of the errors a stage isolates")

        with tempfile.TemporaryDirectory() as tmp:
            lines: list[str] = []
            tracker = ProgressTracker(emit=lines.append, interval_seconds=0.01, estimates=dict(DEFAULT_STAGE_SECONDS))
            with self.assertRaises(TypeError):
                run_peer_review(task="Fix add()", config=_provider_config(tmp), invoker=unexpected, progress=tracker)
            self.assertIsNone(tracker._thread)
            count = len(lines)
            time.sleep(0.1)
            self.assertEqual(len(lines), count)
            self.assertFalse(any("Done." in line for line in lines))

    def test_run_goes_on_when_the_ticker_thread_cannot_start(self) -> None:
        lines: list[str] = []
        tracker = ProgressTracker(emit=lines.append, interval_seconds=30, estimates=dict(DEFAULT_STAGE_SECONDS))
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            tracker.begin(STAGE_ORDER, participants=3)
        tracker.start_stage("round1", units=3)
        tracker.close()
        tracker.finish()
        self.assertEqual(len(lines), 5)
        self.assertIn("Done. The result follows.", lines[-1])


class TickerOrderTest(unittest.TestCase):
    def test_ticker_reports_the_running_stage(self) -> None:
        lines: list[str] = []
        reported = threading.Event()

        def emit(text: str) -> None:
            lines.append(text)
            if "Stage 1 of 5" in text:
                reported.set()

        tracker = ProgressTracker(emit=emit, interval_seconds=0.01, estimates=dict(DEFAULT_STAGE_SECONDS))
        tracker.begin(STAGE_ORDER, participants=3)
        tracker.start_stage("round1", units=3)
        self.assertTrue(reported.wait(5.0))
        tracker.finish()
        status = lines[4:-1]
        first = next(index for index, line in enumerate(status) if "Stage 1 of 5" in line)
        self.assertTrue(all("Stage 1 of 5 · Solve alone · 0 of 3 done" in line for line in status[first:]), status)
        self.assertIn("Done. The result follows.", lines[-1])

    def test_tick_that_woke_just_before_the_end_prints_nothing(self) -> None:
        lines: list[str] = []
        tracker = ProgressTracker(emit=lines.append, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
        tracker.begin(STAGE_ORDER, participants=3)
        tracker.start_stage("round1", units=3)
        tracker.stop_clock()
        # A tick whose wait ended in the moment before the clock stopped: it must not render the
        # closed state as a "Starting" line.
        tracker._stop = mock.Mock(wait=mock.Mock(side_effect=[False, True]), is_set=mock.Mock(return_value=False))
        tracker._tick_loop()
        self.assertEqual(len(lines), 4)
        tracker.announce_done()
        self.assertIn("Done. The result follows.", lines[-1])

    def test_final_line_never_overtakes_a_status_line_that_hangs(self) -> None:
        lines: list[str] = []
        entered, release = threading.Event(), threading.Event()

        def emit(text: str) -> None:
            if threading.current_thread().name == "peer-review-progress":
                entered.set()
                release.wait(10.0)  # the stream does not take the status line
            lines.append(text)

        tracker = ProgressTracker(emit=emit, interval_seconds=0.01, estimates=dict(DEFAULT_STAGE_SECONDS))
        with mock.patch.object(progress_module, "EMIT_WAIT_SECONDS", 0.05):
            tracker.begin(STAGE_ORDER, participants=3)
            tracker.start_stage("round1", units=3)
            self.assertTrue(entered.wait(5.0))
            ticker = tracker._thread
            started = time.monotonic()
            tracker.finish()  # must come back although the status line still hangs
            self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(len(lines), 4)
        release.set()
        ticker.join(5.0)
        self.assertEqual(len(lines), 5)
        self.assertIn("Stage 1 of 5", lines[-1])  # the late status line; no "Done" before or after it
        self.assertFalse(any("Done." in line for line in lines))
        tracker.finish()
        self.assertEqual(len(lines), 5)

    def test_ticker_survives_a_tick_that_fails(self) -> None:
        reported = threading.Event()

        def emit(text: str) -> None:
            if "left" in text:  # a status line, not the start box
                reported.set()

        tracker = ProgressTracker(emit=emit, interval_seconds=0.01, estimates=dict(DEFAULT_STAGE_SECONDS))
        real_render = tracker._render_line_locked
        calls = {"count": 0}

        def flaky() -> str:
            calls["count"] += 1
            if calls["count"] == 1:
                raise ZeroDivisionError("render failed once")
            return real_render()

        tracker._render_line_locked = flaky
        tracker.begin(STAGE_ORDER, participants=3)
        self.assertTrue(reported.wait(5.0))
        tracker.finish()
        self.assertGreaterEqual(calls["count"], 2)


class StagePlanAndLabelTest(unittest.TestCase):
    def test_overrun_is_named_and_the_rest_keeps_its_floor(self) -> None:
        for language, hint in (("en", "longer than expected"), ("de", "länger als erwartet")):
            with self.subTest(language=language):
                tracker, clock, _ = _tracker(language=language)
                tracker.begin(STAGE_ORDER, participants=3)
                tracker.start_stage("round1", units=3)
                clock.advance(420)
                self.assertNotIn(hint, tracker.render_line())
                clock.advance(1380)  # 30 minutes in a stage estimated at 7
                line = tracker.render_line()
                self.assertTrue(line.endswith(" · " + hint), line)
                self.assertIn("19 min", line)  # 42 s floor + 1080 s for the later stages

    def test_box_uses_the_singular_and_keeps_its_width(self) -> None:
        for language, text in (("en", "Expected duration: about 1 minute "), ("de", "Erwartete Dauer: rund 1 Minute ")):
            lines: list[str] = []
            tracker = ProgressTracker(emit=lines.append, language=language, interval_seconds=0, estimates={key: 10.0 for key in STAGE_ORDER})
            tracker.begin(STAGE_ORDER, participants=3)
            self.assertIn(text, lines[2])
        tracker, _, lines = _tracker()
        tracker.begin(STAGE_ORDER, participants=10**70)
        self.assertEqual(len({len(line) for line in lines}), 1, lines)

    def test_stage_list_may_be_an_iterator(self) -> None:
        tracker, _, _ = _tracker()
        tracker.begin(iter(STAGE_ORDER), participants=3)
        tracker.start_stage("adversarial")
        self.assertIn("Stage 5 of 5", tracker.render_line())

    def test_interval_has_an_upper_bound(self) -> None:
        for bad in (10**400, float("inf")):  # ValueError like every other bad setting, not OverflowError
            with self.assertRaises(ValueError):
                progress_interval_seconds({"review": {"progress_interval_seconds": bad}})
        for long_wait in (86400, 86401, 1e12):  # still accepted; the ticker waits one day at most
            self.assertEqual(progress_interval_seconds({"review": {"progress_interval_seconds": long_wait}}), 86400.0)
        for huge in (10**400, 1e300):  # a caller that skips the validation still gets a ticker that can wait
            self.assertLessEqual(ProgressTracker(interval_seconds=huge)._interval, threading.TIMEOUT_MAX)

    def test_skipped_stages_leave_the_plan_but_finished_ones_stay(self) -> None:
        tracker, clock, _ = _tracker()
        tracker.begin(STAGE_ORDER, participants=3)
        tracker.start_stage("round1", units=3)
        clock.advance(60)
        tracker.skip_stages("round1", "critique", "revision")
        tracker.start_stage("moderator")
        self.assertIn("Stage 2 of 3 · Moderator draft · about 7 min left", tracker.render_line())  # 180 + 240 s
        self.assertEqual(tracker.expected_total_seconds(), 840.0)

    def test_single_seat_lineup_plans_no_critique_and_no_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _provider_config(tmp)
            one_seat = dataclasses.replace(_lineup(), seats=_lineup().seats[:1])
            lines: list[str] = []
            tracker = ProgressTracker(emit=lines.append, interval_seconds=0, estimates=dict(DEFAULT_STAGE_SECONDS))
            res = run_peer_review(task="Fix add()", config=cfg, invoker=Harness(), lineup=one_seat, progress=tracker)
            self.assertIn("No answer yet. 1 model is working.", lines[1])
            self.assertIn("about 14 minutes", lines[2])  # 420 + 180 + 240 s
            self.assertEqual(list(res.stage_timings), ["round1", "moderator", "adversarial"])

    def test_stages_that_failures_rule_out_leave_the_plan_during_the_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen: dict[str, str] = {}
            tracker = ProgressTracker(estimates=dict(DEFAULT_STAGE_SECONDS))

            class TwoSeatsFail(Harness):
                def __call__(self, **kwargs):
                    head = kwargs["prompt"].splitlines()[0]
                    if "Round 1" in head and kwargs["provider"] != "anthropic":
                        raise AdapterError("login expired")
                    if head.startswith("You are the Moderator synthesizing"):
                        seen["moderator"] = tracker.render_line()
                    return super().__call__(**kwargs)

            res = run_peer_review(task="Fix add()", config=_provider_config(tmp), invoker=TwoSeatsFail(), progress=tracker)
            self.assertIn("Stage 2 of 3 · Moderator draft", seen["moderator"])
            self.assertEqual(list(res.stage_timings), ["round1", "moderator", "adversarial"])

    def test_clarification_round_and_moderator_revision_are_visible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen: dict[str, str] = {}
            tracker = ProgressTracker(estimates=dict(DEFAULT_STAGE_SECONDS))

            class Clarifying(Harness):
                def __call__(self, **kwargs):
                    head = kwargs["prompt"].splitlines()[0]
                    answer = (kwargs["provider"], kwargs["model_id"], kwargs["effort"])
                    if head.startswith("You are the Hostile Judge"):
                        seen["judge"] = tracker.render_line()
                    elif "Adversarial Revision step" in head:
                        seen["revision"] = tracker.render_line()
                    elif head.startswith("You are the Moderator of"):  # the clarification check
                        decision = {"needs_clarification": True, "dispute_summary": "None inputs", "targeted_question": "Raise TypeError?"}
                        return _resp(json.dumps(decision), *answer)
                    elif "Clarification Round" in head:
                        seen.setdefault("clarification", tracker.render_line())
                        return _resp("Yes, raise TypeError.", *answer)
                    return super().__call__(**kwargs)

            res = run_peer_review(task="Fix add()", config=_provider_config(tmp), invoker=Clarifying(), progress=tracker)
            self.assertTrue(res.clarification_triggered)
            # The optional round has no stage number; the rest counts the two stages still to come.
            self.assertRegex(seen["clarification"], r"░ Clarification round · \d of 3 done · about 7 min left$")
            self.assertIn("Stage 5 of 5 · Hostile Judge", seen["judge"])
            self.assertIn("Stage 5 of 5 · Moderator revision", seen["revision"])
            self.assertEqual(list(res.stage_timings), ["round1", "critique", "revision", "clarification", "moderator", "adversarial"])
            self.assertEqual(sorted(load_stage_estimates(tmp)), sorted(STAGE_ORDER))  # the optional round is never estimated


class CliEndToEndTest(unittest.TestCase):
    def test_cli_run_with_mock_models_reports_in_order_and_leaves_no_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            moderator = {"mode": "provider", "provider": "anthropic", "backend": "api", "model_id": "mod-1", "effort": "high"}
            cfg_path = _cli_config(tmp, moderator=moderator)
            LineupStore(tmp).activate(_lineup())
            stdout, stderr = io.StringIO(), io.StringIO()
            offline = mock.patch.object(
                cli, "run_peer_review", side_effect=lambda **kwargs: run_peer_review(invoker=Harness(), **kwargs)
            )
            with offline, mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("PEER_REVIEW_NESTED", None)
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = cli.main(["--config", str(cfg_path), "run", "--task", "Fix add()"])
            self.assertEqual(code, 0)
            err = stderr.getvalue()
            self.assertLess(err.index("No answer yet. 3 models are working."), err.index("Done. The result follows."))
            self.assertLess(err.index("Done. The result follows."), err.index("Run ID:"))
            self.assertIn("## Final Answer", stdout.getvalue())
            self.assertNotIn("No answer yet", stdout.getvalue())  # stdout carries only the result
            self.assertEqual(_markers(tmp), [])
            self.assertEqual(len(list((Path(tmp) / "runs").glob("*/timings.json"))), 1)


class MarkerLifecycleTest(unittest.TestCase):
    def test_cli_reads_the_history_once_and_the_marker_is_gone_before_the_result_is_printed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _history_run(tmp, "pr-20261201-000000-aaaaaaaa", timings={"complete": True, "stages": {"round1": 120.0}})
            seen: dict = {}

            def fake_run(**kwargs):
                seen["tracker"] = kwargs["progress"]
                seen["marker"] = json.loads(_markers(tmp)[0].read_text(encoding="utf-8"))
                return _cli_result(tmp)

            def printed(text: str) -> str:
                seen["markers_at_print"] = len(_markers(tmp))
                return text

            argv = ["--config", str(_cli_config(tmp)), "run", "--task", "t"]
            with mock.patch.object(cli, "load_stage_estimates", wraps=cli.load_stage_estimates) as loader:
                with mock.patch.object(cli, "sanitize_terminal_text", side_effect=printed):
                    self.assertEqual(_run_cli(argv, fake_run), 0)
            self.assertEqual(loader.call_count, 1)
            self.assertIsNone(seen["tracker"]._state_dir)  # the tracker got the loaded estimates, not the directory
            self.assertEqual(seen["tracker"]._fixed_estimates["round1"], 120.0)
            self.assertEqual(seen["marker"]["expected_seconds"], 1200)  # 120 s + the four other defaults
            self.assertEqual(seen["markers_at_print"], 0)

    def test_marker_is_removed_when_the_ticker_thread_could_not_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def fake_run(**kwargs):
                with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                    kwargs["progress"].begin(STAGE_ORDER, participants=3)
                raise RuntimeError("simulated crash")

            cfg_path = _cli_config(tmp, review={"progress_interval_seconds": 10})
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                _run_cli(["--config", str(cfg_path), "run", "--task", "t"], fake_run)
            self.assertEqual(_markers(tmp), [])

    def test_marker_is_removed_when_stopping_the_ticker_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def fake_run(**kwargs):
                kwargs["progress"].close = mock.Mock(side_effect=RuntimeError("cannot stop the ticker"))
                return _cli_result(tmp)

            with self.assertRaisesRegex(RuntimeError, "cannot stop the ticker"):
                _run_cli(["--config", str(_cli_config(tmp)), "run", "--task", "t"], fake_run)
            self.assertEqual(_markers(tmp), [])

    def test_marker_is_removed_when_the_run_is_interrupted_while_it_is_written(self) -> None:
        real_write = cli.write_active_marker

        def interrupted_after(*args, **kwargs):
            real_write(*args, **kwargs)
            raise KeyboardInterrupt

        real_replace = os.replace

        def interrupted_before_visible(src, dst, **kwargs):
            if str(src).endswith(".pending"):
                raise KeyboardInterrupt
            return real_replace(src, dst, **kwargs)

        cases = {
            "after the marker is visible": mock.patch.object(cli, "write_active_marker", side_effect=interrupted_after),
            "before the marker is visible": mock.patch.object(progress_module.os, "replace", side_effect=interrupted_before_visible),
        }
        for label, case in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                argv = ["--config", str(_cli_config(tmp)), "run", "--task", "t"]
                with case, self.assertRaises(KeyboardInterrupt):
                    _run_cli(argv, lambda **kwargs: _cli_result(tmp))
                self.assertEqual(list((Path(tmp) / "active").iterdir()), [])

    def test_two_runs_of_one_process_keep_separate_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first, second = write_active_marker(tmp, 60), write_active_marker(tmp, 60)
            self.assertNotEqual(first, second)
            self.assertEqual(_markers(tmp), sorted([first, second]))  # the second start did not prune the first
            remove_active_marker(first)
            self.assertEqual(_markers(tmp), [second])
            self.assertEqual(marker_state(second, json.loads(second.read_text(encoding="utf-8"))), MARKER_LIVE)
            remove_active_marker(second)
            self.assertEqual(list((Path(tmp) / "active").iterdir()), [])

    def test_marker_values_are_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for session, recorded in (("s" * 128, "s" * 128), ("s" * 129, "")):  # a cut ID would match the wrong session
                with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": session}):
                    path = write_active_marker(tmp, float("inf"))
                marker = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(marker["session_id"], recorded)
                self.assertEqual(marker["expected_seconds"], 0)
                remove_active_marker(path)
            path = write_active_marker(tmp, float("nan"))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["expected_seconds"], 0)
            remove_active_marker(path)

    def test_marker_path_is_fixed_before_anything_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = active_marker_path(tmp)
            self.assertFalse((Path(tmp) / "active").exists())
            self.assertEqual(write_active_marker(tmp, 60, path=path), path)
            self.assertEqual(_markers(tmp), [path])
            remove_active_marker(path)

    @unittest.skipIf(progress_module.fcntl is None, "needs advisory file locks")
    def test_marker_of_a_killed_run_counts_as_dead_whatever_its_pid_does(self) -> None:
        script = (
            "import subprocess, sys, time\n"
            "from peer_review.progress import write_active_marker\n"
            "path = write_active_marker(sys.argv[1], 60)\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])  # a model call\n"
            "print(path, flush=True)\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        repo_root = Path(cli.__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            runner = subprocess.Popen([sys.executable, "-c", script, tmp], cwd=repo_root, stdout=subprocess.PIPE, text=True)
            child_pid = None
            try:
                path = Path(runner.stdout.readline().strip())
                child_pid = int(runner.stdout.readline().strip())
                marker = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(marker_state(path, marker), MARKER_LIVE)
                runner.kill()  # SIGKILL: no handler, no clean-up
                runner.wait(10.0)
                os.kill(child_pid, 0)  # the child still lives, and it did not inherit the lock
                self.assertTrue(path.exists())
                with mock.patch.object(progress_module, "pid_alive", return_value=True):  # as if the PID were taken again
                    self.assertEqual(marker_state(path, marker), MARKER_DEAD)
                    own = write_active_marker(tmp, 60)  # the next start clears the leftover
                self.assertEqual(_markers(tmp), [own])
                remove_active_marker(own)
            finally:
                runner.kill()
                runner.stdout.close()
                if child_pid is not None:
                    with contextlib.suppress(OSError):
                        os.kill(child_pid, signal.SIGKILL)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_termination_signal_removes_the_marker_and_ends_the_process_at_once(self) -> None:
        script = (
            "import sys, time\n"
            "from concurrent.futures import ThreadPoolExecutor, as_completed\n"
            "from peer_review.progress import active_marker_path, remove_marker_on_termination, write_active_marker\n"
            "marker = active_marker_path(sys.argv[1])\n"
            "remove_marker_on_termination(marker)\n"
            "write_active_marker(sys.argv[1], 60, path=marker)\n"
            "with ThreadPoolExecutor(max_workers=1) as pool:\n"
            "    calls = [pool.submit(time.sleep, 60)]  # a model call that hangs\n"
            "    print('ready', flush=True)\n"
            "    for _ in as_completed(calls):\n"
            "        pass\n"
        )
        repo_root = Path(cli.__file__).resolve().parent.parent
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum.name), tempfile.TemporaryDirectory() as tmp:
                runner = subprocess.Popen([sys.executable, "-c", script, tmp], cwd=repo_root, stdout=subprocess.PIPE, text=True)
                try:
                    self.assertEqual(runner.stdout.readline().strip(), "ready")
                    self.assertEqual(len(_markers(tmp)), 1)
                    runner.send_signal(signum)
                    self.assertEqual(runner.wait(10.0), -signum)  # ended by the signal, not after the 60 s call
                    self.assertEqual(list((Path(tmp) / "active").iterdir()), [])
                finally:
                    runner.kill()
                    runner.stdout.close()

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_signal_handlers_are_put_back_and_foreign_ones_are_left_alone(self) -> None:
        before_term = signal.getsignal(signal.SIGTERM)
        before_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as under nohup
        try:
            restore = remove_marker_on_termination(Path("unused"))
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            if before_term is signal.SIG_DFL:
                self.assertTrue(callable(signal.getsignal(signal.SIGTERM)))
            restore()
            self.assertIs(signal.getsignal(signal.SIGTERM), before_term)
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, before_hup)


if __name__ == "__main__":
    unittest.main()
