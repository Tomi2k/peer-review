"""Tests for the Antigravity CLI adapter: long prompts travel in parts, answers are read per turn."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from peer_review import adapters
from peer_review.adapters import AdapterError, _agy_messages, _parse_agy_stream_json, _split_for_agy, invoke_model
from peer_review.config import default_config


def _result(response: str = "", **extra) -> str:
    return json.dumps({"event": "result", "result": {"response": response, "status": "SUCCESS", **extra}})


def _delta(text: str) -> str:
    return json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": text}})


class SplitTests(unittest.TestCase):
    def test_short_prompt_is_one_unchanged_message(self):
        self.assertEqual(_split_for_agy("hello\nworld", 100), ["hello\nworld"])
        self.assertEqual(_agy_messages("hello", 100), ["hello"])

    def test_parts_join_back_and_respect_the_limit(self):
        prompt = "".join(f"line {i} with some text\n" for i in range(400))
        parts = _split_for_agy(prompt, 1000)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), prompt)
        for part in parts:
            self.assertLessEqual(len(part.encode("utf-8")), 1000)
        for part in parts[:-1]:
            self.assertTrue(part.endswith("\n"))

    def test_text_without_line_breaks_and_multibyte_characters(self):
        prompt = "ä€😀" * 500  # 2-, 3- and 4-byte characters, no line break
        parts = _split_for_agy(prompt, 64)
        self.assertEqual("".join(parts), prompt)
        for part in parts:
            self.assertLessEqual(len(part.encode("utf-8")), 64)

    def test_default_limit_is_below_the_measured_cut(self):
        self.assertLess(adapters.AGY_MAX_MESSAGE_BYTES + 1000, 192_000)

    def test_messages_carry_numbered_transport_notes(self):
        prompt = "".join(f"row {i}\n" for i in range(300))
        messages = _agy_messages(prompt, 800)
        total = len(messages)
        self.assertGreater(total, 2)
        self.assertIn(f"part 1 of {total}", messages[0])
        self.assertIn(f"part {total} of {total}, the last part", messages[-1])
        bodies = [m.split("]\n", 1)[1] for m in messages]
        self.assertEqual("".join(bodies), prompt)

    def test_transport_notes_carry_one_random_code(self):
        prompt = "".join(f"row {i}\n" for i in range(300))
        first = _agy_messages(prompt, 800)
        second = _agy_messages(prompt, 800)
        code = first[0].split()[2].rstrip(":")
        self.assertRegex(code, r"^[0-9a-f]{12}$")
        for message in first:
            self.assertTrue(message.startswith(f"[Transport note {code}: "))
        self.assertIn(f"Reply with exactly: ACK {code} 1.", first[0])
        self.assertNotEqual(first[0].split()[2], second[0].split()[2])
        fixed = _agy_messages(prompt, 800, token="abc123")
        self.assertTrue(fixed[-1].startswith("[Transport note abc123: "))

    def test_too_many_parts_are_refused(self):
        prompt = "x" * (adapters.AGY_MAX_PARTS * 100 + 1)
        with self.assertRaisesRegex(AdapterError, "parts for agy"):
            _agy_messages(prompt, 100)
        self.assertEqual(len(_agy_messages("x" * (adapters.AGY_MAX_PARTS * 100), 100)), adapters.AGY_MAX_PARTS)

    def test_lone_surrogate_does_not_break_the_split(self):
        prompt = "a\ud800b\n" * 40
        parts = _split_for_agy(prompt, 64)
        self.assertEqual("".join(parts), prompt)
        self.assertEqual(_agy_messages("a\ud800b"), ["a\ud800b"])


class ParseTests(unittest.TestCase):
    def test_one_turn_reads_the_response(self):
        text, usage = _parse_agy_stream_json(_delta("par") + "\n" + _result("answer", usage={"input_tokens": 5}))
        self.assertEqual(text, "answer")
        self.assertEqual(usage, {"input_tokens": 5})

    def test_one_turn_falls_back_to_streamed_text(self):
        text, _ = _parse_agy_stream_json(_delta("par") + "\n" + _delta("tial") + "\n" + _result(""))
        self.assertEqual(text, "partial")

    def test_one_turn_error_without_response_is_refused(self):
        with self.assertRaises(AdapterError):
            _parse_agy_stream_json(_delta("x") + "\n" + _result("", status="ERROR", error="boom"))

    def test_print_timeout_is_refused(self):
        with self.assertRaises(AdapterError):
            _parse_agy_stream_json(_result("half", finished_reason="print_timeout"))

    def test_parts_answer_is_the_last_turn_and_usage_is_summed(self):
        raw = "\n".join(
            [
                _delta("ACK 1"),
                _result("ACK 1", usage={"input_tokens": 10, "output_tokens": 1}),
                _delta("final "),
                _delta("answer"),
                _result("final answer", usage={"input_tokens": 30, "output_tokens": 7}),
            ]
        )
        text, usage = _parse_agy_stream_json(raw, expected_turns=2)
        self.assertEqual(text, "final answer")
        self.assertEqual(usage, {"input_tokens": 40, "output_tokens": 8})

    def test_parts_never_return_an_acknowledgement_as_the_answer(self):
        raw = "\n".join([_delta("ACK 1"), _result("ACK 1"), _result("")])
        with self.assertRaises(AdapterError):
            _parse_agy_stream_json(raw, expected_turns=2)

    def test_parts_acknowledgement_as_last_answer_is_refused(self):
        for last in ("ACK 2", "ACK 3f9c2ab41d07 2", "  ACK\n"):
            raw = "\n".join([_result("ACK 1"), _result(last)])
            with self.assertRaisesRegex(AdapterError, "acknowledgement instead of an answer", msg=last):
                _parse_agy_stream_json(raw, expected_turns=2)
        raw = "\n".join([_result("ACK 1"), _result("ACK is the wrong word here.\nThe review follows.")])
        self.assertTrue(_parse_agy_stream_json(raw, expected_turns=2)[0].startswith("ACK is"))

    def test_one_turn_keeps_the_last_usage_and_all_streamed_text(self):
        raw = "\n".join([_delta("a"), _result("", usage={"input_tokens": 5}), _delta("b"), _result("", usage={"input_tokens": 7})])
        text, usage = _parse_agy_stream_json(raw)
        self.assertEqual(text, "ab")
        self.assertEqual(usage, {"input_tokens": 7})

    def test_parts_missing_turn_is_refused(self):
        with self.assertRaisesRegex(AdapterError, "1 of 2 prompt parts"):
            _parse_agy_stream_json(_result("ACK 1"), expected_turns=2)

    def test_parts_failed_early_turn_is_refused(self):
        raw = "\n".join([_result("", status="ERROR", error="quota"), _result("answer")])
        with self.assertRaisesRegex(AdapterError, "prompt part 1 of 2"):
            _parse_agy_stream_json(raw, expected_turns=2)


FAKE_AGY = """#!/usr/bin/env python3
import json, sys
log = open(sys.argv[0] + ".log", "w", encoding="utf-8")
lines = [l for l in sys.stdin.read().splitlines() if l.strip()]
for n, line in enumerate(lines, start=1):
    content = json.loads(line)["message"]["content"]
    log.write(json.dumps({"bytes": len(content.encode("utf-8")), "head": content[:60]}) + "\\n")
    reply = "REVIEW DONE" if n == len(lines) else f"ACK {n}"
    print(json.dumps({"event": "result", "result": {"response": reply, "status": "SUCCESS",
                                                    "usage": {"input_tokens": len(content)}}}))
"""


class EndToEndTests(unittest.TestCase):
    def _run(self, prompt: str) -> tuple[str, list[dict]]:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "agy"
            fake.write_text(FAKE_AGY, encoding="utf-8")
            os.chmod(fake, stat.S_IRWXU)
            cfg = default_config()
            cfg["state_dir"] = tmp
            cfg["providers"] = {"google": {"cli_type": "agy", "binary": str(fake)}}
            response = invoke_model(
                provider="google", backend="cli", model_id="gemini-4-neon", effort="high", prompt=prompt, config=cfg
            )
            log = [json.loads(l) for l in Path(str(fake) + ".log").read_text(encoding="utf-8").splitlines()]
            return response.text, log

    def test_long_prompt_reaches_the_cli_whole_in_parts(self):
        prompt = "".join(f"L{i:06d} some review context\n" for i in range(12_000))  # about 360 kB
        text, log = self._run(prompt)
        self.assertEqual(text, "REVIEW DONE")
        self.assertEqual(len(log), 3)
        for entry in log:
            self.assertLess(entry["bytes"], 192_000)
        self.assertIn("part 1 of 3", log[0]["head"])
        self.assertTrue(log[0]["head"].startswith("[Transport note "))

    def test_short_prompt_is_sent_as_one_plain_message(self):
        text, log = self._run("Review this.")
        self.assertEqual(text, "REVIEW DONE")
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["head"], "Review this.")


if __name__ == "__main__":
    unittest.main()
