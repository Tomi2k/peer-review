"""Tests for the optional Claude Code stop gate (no verdict while a Peer Review runs)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from peer_review import cli, progress, stop_gate
from peer_review.progress import STAGE_ORDER, ProgressTracker, remove_active_marker, write_active_marker

LONG = "My assessment: the draft has three weak points. " * 12
SHORT = "Peer Review started. Expected duration: about 25 minutes."


def _marker(tmp: str, session: str = "sess-1") -> Path:
    with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": session}):
        return write_active_marker(tmp, 1500)


def _input(message: str | None = LONG, session: str = "sess-1", **extra) -> dict:
    data = {"session_id": session, "hook_event_name": "Stop", "stop_hook_active": False, **extra}
    if message is not None:
        data["last_assistant_message"] = message
    return data


class StopGateDecisionTest(unittest.TestCase):
    def test_long_message_during_an_active_run_blocks_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            decision = stop_gate.decide(_input(), tmp)
            self.assertEqual(decision["decision"], "block")
            self.assertIn("still active", decision["reason"])
            self.assertIn("expected duration about 25 minutes", decision["reason"])
            self.assertIn("disregard", decision["reason"])
            # The continuation that the block caused is never blocked again.
            self.assertIsNone(stop_gate.decide(_input(stop_hook_active=True), tmp))

    def test_status_notes_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            self.assertIsNone(stop_gate.decide(_input(SHORT), tmp))
            self.assertIsNone(stop_gate.decide(_input(""), tmp))
            self.assertIsNone(stop_gate.decide(_input("a\nb\n\nc"), tmp))
            self.assertIsNotNone(stop_gate.decide(_input("a\nb\nc\nd"), tmp))
            self.assertIsNone(stop_gate.decide(_input("x" * 400), tmp))
            self.assertIsNotNone(stop_gate.decide(_input("x" * 401), tmp))

    def test_no_run_other_session_or_unattributed_run_never_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(stop_gate.decide(_input(), tmp))  # no marker at all
            _marker(tmp, session="sess-2")
            self.assertIsNone(stop_gate.decide(_input(), tmp))
            self.assertIsNone(stop_gate.decide(_input(session=""), tmp))
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp, session="")  # run started outside Claude Code
            self.assertIsNone(stop_gate.decide(_input(), tmp))
            self.assertIsNone(stop_gate.decide(_input(session=""), tmp))

    def test_dead_or_expired_or_broken_markers_never_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait()
            active = Path(tmp) / "active"
            active.mkdir()
            now = datetime.now(timezone.utc)
            fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            old = (now - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (active / "run-1.json").write_text(json.dumps({"pid": dead.pid, "started_at_utc": fresh, "session_id": "sess-1"}))
            (active / "run-2.json").write_text(json.dumps({"pid": os.getpid(), "started_at_utc": old, "session_id": "sess-1"}))
            (active / "run-3.json").write_text("{broken")
            (active / "run-4.json").write_text(json.dumps({"pid": True, "started_at_utc": fresh, "session_id": "sess-1"}))
            (active / "run-5.json").write_text(json.dumps({"pid": os.getpid(), "started_at_utc": "yesterday", "session_id": "sess-1"}))
            self.assertIsNone(stop_gate.decide(_input(), tmp))
            (active / "run-6.json").write_text(json.dumps({"pid": os.getpid(), "started_at_utc": fresh, "session_id": "sess-1"}))
            self.assertIsNotNone(stop_gate.decide(_input(), tmp))

    def test_transcript_is_the_fallback_for_the_last_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            transcript = Path(tmp) / "t.jsonl"

            def write(last_text: str) -> None:
                entries = [
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": LONG}]}},
                    {"type": "user", "message": {"content": "go on"}},
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}, {"type": "text", "text": last_text}]}},
                    {"type": "system", "content": "hook"},
                ]
                transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\nnot json\n", encoding="utf-8")

            write(SHORT)
            self.assertIsNone(stop_gate.decide(_input(None, transcript_path=str(transcript)), tmp))
            write(LONG)
            self.assertIsNotNone(stop_gate.decide(_input(None, transcript_path=str(transcript)), tmp))
            # No message and no readable transcript: nothing to judge, so no block.
            self.assertIsNone(stop_gate.decide(_input(None, transcript_path=str(Path(tmp) / "missing.jsonl")), tmp))


class StopGateEntrypointTest(unittest.TestCase):
    def _main(self, tmp: str, raw: bytes) -> tuple[int, str]:
        cfg_path = Path(tmp) / "config.json"
        cfg_path.write_text(json.dumps({"state_dir": tmp}), encoding="utf-8")
        cfg_path.chmod(0o600)
        stdin = mock.Mock()
        stdin.buffer = io.BytesIO(raw)
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"PEER_REVIEW_CONFIG": str(cfg_path)}), mock.patch.object(sys, "stdin", stdin):
            with contextlib.redirect_stdout(out):
                code = stop_gate.main()
        return code, out.getvalue()

    def test_main_prints_the_block_decision_as_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            code, out = self._main(tmp, json.dumps(_input()).encode("utf-8"))
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["decision"], "block")
            code, out = self._main(tmp, json.dumps(_input(SHORT)).encode("utf-8"))
            self.assertEqual((code, out), (0, ""))

    def test_main_never_blocks_on_its_own_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            for raw in (b"", b"not json", b"[1, 2]", b"\xff\xfe"):
                self.assertEqual(self._main(tmp, raw), (0, ""))
            with mock.patch.object(stop_gate, "decide", side_effect=RuntimeError("boom")):
                self.assertEqual(self._main(tmp, json.dumps(_input()).encode("utf-8")), (0, ""))

    def test_script_runs_standalone_in_isolated_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"state_dir": tmp}), encoding="utf-8")
            cfg_path.chmod(0o600)
            script = Path(stop_gate.__file__).resolve()
            env = {**os.environ, "PEER_REVIEW_CONFIG": str(cfg_path)}
            # The marker must belong to a live process: this test process.
            _marker(tmp)
            done = subprocess.run(
                [sys.executable, "-I", str(script)], input=json.dumps(_input()).encode("utf-8"),
                capture_output=True, env=env, timeout=30,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["decision"], "block")


def _plain_marker(tmp: str, name: str, **fields) -> Path:
    """A marker file written by hand, without a lock (PID probe and age limit decide)."""
    active = Path(tmp) / "active"
    active.mkdir(exist_ok=True)
    data = {
        "pid": os.getpid(),
        "started_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session_id": "sess-1",
        **fields,
    }
    path = active / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _transcript(tmp: str, entries: list[dict]) -> str:
    path = Path(tmp) / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    return str(path)


def _assistant(*blocks: dict) -> dict:
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


TOOL_USE = {"type": "tool_use", "name": "Bash"}
TOOL_RESULT = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}
USER_PROMPT = {"type": "user", "message": {"content": "go on"}}


class TranscriptFallbackTest(unittest.TestCase):
    def _decide(self, tmp: str, entries: list[dict]):
        return stop_gate.decide(_input(None, transcript_path=_transcript(tmp, entries)), tmp)

    def test_answer_of_an_earlier_turn_is_never_judged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            # The current turn holds a tool call and no text: there is nothing to judge.
            self.assertIsNone(self._decide(tmp, [_assistant(_text(LONG)), USER_PROMPT, _assistant(TOOL_USE)]))
            prompt_as_blocks = {"type": "user", "message": {"content": [_text("go on")]}}
            self.assertIsNone(self._decide(tmp, [_assistant(_text(LONG)), prompt_as_blocks, _assistant(TOOL_USE), TOOL_RESULT]))

    def test_tool_results_do_not_end_the_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            entries = [USER_PROMPT, _assistant(_text(LONG), TOOL_USE), TOOL_RESULT, _assistant(TOOL_USE), TOOL_RESULT]
            self.assertIsNotNone(self._decide(tmp, entries))

    def test_text_of_one_entry_is_judged_together_and_the_last_entry_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            one_entry = [USER_PROMPT, _assistant(_text(LONG), TOOL_USE, _text(SHORT))]
            self.assertIsNotNone(self._decide(tmp, one_entry))
            # Known limit: a verdict in an earlier entry of the same turn is not seen when the
            # last entry holds a short text.
            separate = [USER_PROMPT, _assistant(_text(LONG)), _assistant(TOOL_USE), TOOL_RESULT, _assistant(_text(SHORT))]
            self.assertIsNone(self._decide(tmp, separate))

    def test_last_entry_larger_than_the_tail_window_gives_nothing_to_judge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            huge = _assistant(_text("x" * (stop_gate.TRANSCRIPT_TAIL_BYTES + 1024)))
            self.assertIsNone(self._decide(tmp, [_assistant(_text(LONG)), USER_PROMPT, huge]))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_named_pipe_as_transcript_does_not_hang(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            fifo = Path(tmp) / "transcript.fifo"
            os.mkfifo(fifo)
            result: list = []
            worker = threading.Thread(
                target=lambda: result.append(stop_gate.decide(_input(None, transcript_path=str(fifo)), tmp)), daemon=True
            )
            worker.start()
            worker.join(5.0)
            self.assertFalse(worker.is_alive(), "the hook waits for a writer on the pipe")
            self.assertEqual(result, [None])


class StatusRuleTest(unittest.TestCase):
    def test_rule_measures_length_and_not_content(self) -> None:
        # Known limit: a short verdict passes; only a labelled set of messages could tell it apart.
        self.assertTrue(stop_gate.is_status_only("Review is running. The draft is flawed."))
        self.assertTrue(stop_gate.is_status_only("Flawed.\nUnsafe.\nReject it."))
        self.assertTrue(stop_gate.is_status_only(""))

    def test_start_box_of_the_runner_may_be_passed_on(self) -> None:
        for language in ("en", "de"):
            tracker = ProgressTracker(language=language)
            tracker.begin(STAGE_ORDER, participants=3)
            box = tracker.render_box(3)
            ascii_box = [progress._plain_ascii(line) for line in box]
            for lines in (box, ascii_box, ["```text", *box, "```"]):
                with self.subTest(language=language, first=lines[0]):
                    self.assertTrue(stop_gate.is_status_only("\n".join(lines)))
            # Frame lines are not content, but the limit of three content lines stays.
            self.assertFalse(stop_gate.is_status_only("\n".join([*box, "My verdict:", "The draft is flawed."])))
        self.assertTrue(stop_gate.is_status_only("a\n---\nb\n| |\nc"))
        self.assertFalse(stop_gate.is_status_only("a\n---\nb\n| |\nc\nd"))


class MarkerLivenessTest(unittest.TestCase):
    def test_lock_decides_for_a_runner_marker_and_not_the_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _marker(tmp)  # locked by this process
            with mock.patch.object(progress, "pid_alive", return_value=False):
                self.assertIsNotNone(stop_gate.decide(_input(), tmp))
            # The same marker without a lock holder, as a killed run leaves it behind. Its PID
            # belongs to a live process (this one): the marker still does not count.
            content = path.read_text(encoding="utf-8")
            remove_active_marker(path)
            path.write_text(content, encoding="utf-8")
            self.assertEqual(progress.marker_state(path, json.loads(content)), progress.MARKER_DEAD)
            self.assertIsNone(stop_gate.decide(_input(), tmp))

    def test_marker_without_lock_falls_back_to_the_pid_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _plain_marker(tmp, f"run-{os.getpid()}.json")
            self.assertIsNotNone(stop_gate.decide(_input(), tmp))
            # Known limit of the fallback: a process of another user (no permission to signal it)
            # counts as alive, so only the age limit ends such a marker.
            with mock.patch.object(progress.os, "kill", side_effect=PermissionError):
                self.assertIsNotNone(stop_gate.decide(_input(), tmp))
            with mock.patch.object(progress.os, "kill", side_effect=ProcessLookupError):
                self.assertIsNone(stop_gate.decide(_input(), tmp))

    def test_age_limit_and_start_time_in_the_future(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            started = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
            _plain_marker(tmp, f"run-{os.getpid()}.json", started_at_utc="2026-12-01T12:00:00Z")
            limit = timedelta(seconds=stop_gate.MAX_MARKER_AGE_SECONDS)
            self.assertIsNotNone(stop_gate.decide(_input(), tmp, now=started))
            self.assertIsNotNone(stop_gate.decide(_input(), tmp, now=started + limit))
            self.assertIsNone(stop_gate.decide(_input(), tmp, now=started + limit + timedelta(seconds=1)))
            self.assertIsNone(stop_gate.decide(_input(), tmp, now=started - timedelta(seconds=1)))

    def test_one_unreadable_marker_does_not_hide_a_valid_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            (Path(tmp) / "active" / "run-0.json").write_text("[[[[", encoding="utf-8")  # sorts before the valid marker
            real_loads = json.loads

            def loads(text, *args, **kwargs):
                if str(text).startswith("[[[["):
                    raise RecursionError("maximum recursion depth exceeded")  # as older interpreters do
                return real_loads(text, *args, **kwargs)

            with mock.patch.object(stop_gate.json, "loads", side_effect=loads):
                self.assertIsNotNone(stop_gate.decide(_input(), tmp))

    def test_expected_duration_is_bounded_and_optional(self) -> None:
        for expected, text in (
            (1500, "expected duration about 25 minutes)"),
            (60, "expected duration about 1 minute)"),
            (0, None), (-5, None), (10**400, None), (True, None), ("600", None), (None, None),
        ):
            with self.subTest(expected=str(expected)[:12]), tempfile.TemporaryDirectory() as tmp:
                _plain_marker(tmp, f"run-{os.getpid()}.json", expected_seconds=expected)
                reason = stop_gate.decide(_input(), tmp)["reason"]
                if text is None:
                    self.assertNotIn("expected duration", reason)
                else:
                    self.assertIn(text, reason)

    def test_session_id_above_the_marker_limit_never_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            long_id = "s" * 129
            _marker(tmp, session=long_id)
            self.assertIsNone(stop_gate.decide(_input(session=long_id), tmp))
            self.assertIsNone(stop_gate.decide(_input(session=long_id[:128]), tmp))  # no match on a cut ID

    def test_every_active_run_of_the_session_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first, second = _marker(tmp), _marker(tmp)
            self.assertIsNotNone(stop_gate.decide(_input(), tmp))
            remove_active_marker(first)
            # Known limit: the answer that reports the first run's result is still held to a status
            # note while the second run is active. The reason tells the model to retract nothing then.
            decision = stop_gate.decide(_input(), tmp)
            self.assertIn("retract nothing", decision["reason"])
            remove_active_marker(second)
            self.assertIsNone(stop_gate.decide(_input(), tmp))

    def test_runs_in_several_state_directories_are_found(self) -> None:
        with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as used:
            _marker(used)
            self.assertIsNone(stop_gate.decide(_input(), empty))
            self.assertIsNotNone(stop_gate.decide(_input(), [empty, used]))


class HookInputTest(unittest.TestCase):
    def test_the_three_confirmed_fields_are_enough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            hook_input = {"session_id": "sess-1", "stop_hook_active": False, "last_assistant_message": LONG}
            self.assertEqual(stop_gate.decide(hook_input, tmp)["decision"], "block")

    def test_other_hook_events_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            self.assertIsNone(stop_gate.decide(_input(hook_event_name="SubagentStop"), tmp))
            self.assertIsNotNone(stop_gate.decide(_input(hook_event_name="Stop"), tmp))

    def test_continuation_after_another_hooks_block_ends_unchecked(self) -> None:
        # Known limit: `stop_hook_active` does not say which hook blocked. The loop guard wins.
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            self.assertIsNone(stop_gate.decide(_input(LONG, stop_hook_active=True), tmp))


def _run_main(tmp: str, raw: bytes, argv: list[str] | None = None, env: dict | None = None) -> tuple[int, str]:
    """Run the hook entrypoint with `tmp` as the configured state directory."""
    cfg_path = Path(tmp) / "config.json"
    cfg_path.write_text(json.dumps({"state_dir": tmp}), encoding="utf-8")
    cfg_path.chmod(0o600)
    stdin = mock.Mock()
    stdin.buffer = io.BytesIO(raw)
    out = io.StringIO()
    with mock.patch.dict("os.environ", {"PEER_REVIEW_CONFIG": str(cfg_path)}), mock.patch.object(sys, "stdin", stdin):
        os.environ.pop("PEER_REVIEW_NESTED", None)
        os.environ.update(env or {})
        with contextlib.redirect_stdout(out):
            code = stop_gate.main(argv)
    return code, out.getvalue()


class EntrypointOptionsTest(unittest.TestCase):
    RAW = json.dumps(_input()).encode("utf-8")

    def test_oversized_input_and_empty_message_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            oversized = json.dumps(_input("x" * stop_gate.MAX_STDIN_BYTES)).encode("utf-8")
            self.assertEqual(_run_main(tmp, oversized), (0, ""))
            self.assertEqual(_run_main(tmp, json.dumps(_input("")).encode("utf-8")), (0, ""))

    def test_reviewer_subprocess_is_never_gated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            self.assertEqual(_run_main(tmp, self.RAW, env={"PEER_REVIEW_NESTED": "1"}), (0, ""))
            self.assertEqual(json.loads(_run_main(tmp, self.RAW)[1])["decision"], "block")

    def test_state_dir_option_reads_the_directory_the_runner_used(self) -> None:
        # The run uses its own config; the hook's default config points to another state directory.
        with tempfile.TemporaryDirectory() as run_state, tempfile.TemporaryDirectory() as hook_state:
            run_cfg = Path(run_state) / "run-config.json"
            run_cfg.write_text(json.dumps({"state_dir": run_state}), encoding="utf-8")
            run_cfg.chmod(0o600)
            seen: dict[str, tuple[int, str]] = {}

            def fake_run(**kwargs):
                seen["default"] = _run_main(hook_state, self.RAW)
                seen["state_dir"] = _run_main(hook_state, self.RAW, ["--state-dir", hook_state, "--state-dir", run_state])
                seen["config"] = _run_main(hook_state, self.RAW, [f"--config={run_cfg}"])
                return mock.Mock(
                    final_answer="ok", incomplete_reason="", artifact_dir=run_state, run_id="pr-x",
                    packet_sha256="0" * 64, complete=True, adversarial={"status": "completed"},
                )

            with mock.patch.object(cli, "run_peer_review", side_effect=fake_run):
                with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sess-1"}):
                    os.environ.pop("PEER_REVIEW_NESTED", None)
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(cli.main(["--config", str(run_cfg), "run", "--task", "t", "--no-progress"]), 0)
            self.assertEqual(seen["default"], (0, ""))  # the mismatch: the hook sees no run
            self.assertEqual(json.loads(seen["state_dir"][1])["decision"], "block")
            self.assertEqual(json.loads(seen["config"][1])["decision"], "block")
            self.assertEqual(_run_main(hook_state, self.RAW, ["--state-dir", run_state]), (0, ""))  # the run is over

    def test_bad_arguments_never_block_and_never_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _marker(tmp)
            broken = Path(tmp) / "broken.json"
            broken.write_text("{broken", encoding="utf-8")
            broken.chmod(0o600)
            for argv in (["--state-dir"], ["--config"], ["--config", str(broken), "--unknown"]):
                with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(_run_main(tmp, self.RAW, argv), (0, ""))

    def test_broken_install_exits_zero(self) -> None:
        # The hook file without the modules it imports: the import fails before any check.
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "peer_review"
            package.mkdir()
            (package / "__init__.py").write_text("", encoding="utf-8")
            script = package / "stop_gate.py"
            shutil.copy(stop_gate.__file__, script)
            done = subprocess.run(
                [sys.executable, "-I", str(script)], input=self.RAW, capture_output=True, timeout=30,
            )
            self.assertEqual((done.returncode, done.stdout), (0, b""), done.stderr)


if __name__ == "__main__":
    unittest.main()
