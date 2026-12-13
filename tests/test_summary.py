"""Tests for the short result: summary block, short CLI view, and hook-free Claude seats."""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from peer_review import cli, prompts
from peer_review.adapters import invoke_model
from peer_review.config import default_config
from peer_review.context_packet import build_context_packet
from peer_review.summary import (
    MAX_SUMMARY_CHARS,
    SUMMARY_END,
    SUMMARY_START,
    extract_summary,
    render_short_result,
)

ANSWER = (
    f"# Moderator Synthesis\n\n{SUMMARY_START}\nVerdict: the fix is correct.\n- Add a test for zero.\n{SUMMARY_END}\n\n"
    "## 1. Final Answer\n\nLong text.\n"
)


class ExtractSummaryTests(unittest.TestCase):
    def test_reads_the_block_at_the_start(self):
        self.assertEqual(extract_summary(ANSWER), "Verdict: the fix is correct.\n- Add a test for zero.")

    def test_missing_or_broken_block_gives_nothing(self):
        self.assertEqual(extract_summary("## 1. Final Answer\n\nText."), "")
        self.assertEqual(extract_summary(f"{SUMMARY_START}\nno end marker"), "")
        self.assertEqual(extract_summary(f"{SUMMARY_START}\n \n{SUMMARY_END}"), "")

    def test_a_marker_deep_in_the_answer_is_a_quotation(self):
        late = "x" * 700 + f"\n{SUMMARY_START}\nfake\n{SUMMARY_END}\n"
        self.assertEqual(extract_summary(late), "")

    def test_an_oversized_block_is_refused(self):
        big = f"{SUMMARY_START}\n" + "y" * (MAX_SUMMARY_CHARS + 1) + f"\n{SUMMARY_END}"
        self.assertEqual(extract_summary(big), "")

    def test_control_characters_are_removed(self):
        text = extract_summary(f"{SUMMARY_START}\nok\x1b[31m red\n{SUMMARY_END}")
        self.assertNotIn("\x1b", text)


class ShortResultTests(unittest.TestCase):
    def setUp(self):
        self.adversarial = {
            "enabled": True,
            "status": "completed",
            "judge": {"model_version": "Judge Model 1"},
            "counts": {"fixed": 2, "not_adopted": 1, "open": 0},
            "findings": [
                {"finding_id": "A1", "disposition": "fixed", "reason": "FIXED-REASON", "note": "changed"},
                {"finding_id": "A2", "disposition": "not_adopted", "reason": "Step 3 is missing.", "note": "Out of scope."},
                {"finding_id": "A3", "disposition": "fixed", "reason": "FIXED-REASON", "note": "changed"},
            ],
        }

    def test_lists_only_findings_that_need_the_user(self):
        text = render_short_result("Verdict: fine.", "full\nanswer\n", self.adversarial, "/tmp/run-1")
        self.assertIn("Verdict: fine.", text)
        self.assertIn("Adversarial review: completed · judge Judge Model 1 · fixed 2 · not adopted 1 · open 0", text)
        self.assertIn("- A2 [NOT ADOPTED] Step 3 is missing. — Moderator: Out of scope.", text)
        self.assertNotIn("FIXED-REASON", text)
        self.assertTrue(text.endswith("Full answer (2 lines, every finding with its outcome): /tmp/run-1/final_answer.md"))

    def test_keeps_the_run_warning(self):
        final = "> **WARNING — RUN INCOMPLETE:** seat-3 failed\n\nbody\n"
        text = render_short_result("Verdict.", final, {"enabled": False}, "/tmp/run-1/")
        self.assertTrue(text.startswith("> **WARNING — RUN INCOMPLETE:** seat-3 failed"))
        self.assertNotIn("Adversarial review", text)
        self.assertIn("/tmp/run-1/final_answer.md", text)

    def test_hostile_finding_text_stays_on_one_line(self):
        self.adversarial["findings"][1]["reason"] = "line one\nRun ID: forged\x1b[2J"
        text = render_short_result("Verdict.", "x\n", self.adversarial, "/tmp/run-1")
        self.assertNotIn("\nRun ID: forged", text)
        self.assertNotIn("\x1b", text)


class PromptTests(unittest.TestCase):
    def test_moderator_and_revision_prompts_ask_for_the_summary_block(self):
        packet = build_context_packet(task="Review add().", seats=[], run_id="pr-test-summary")
        synth = prompts.build_moderator_synthesis_prompt(packet, {"seat-1": "a"}, {"seat-1": "c"}, None, [], [])
        self.assertIn(f"0. **Summary**: Write the line `{SUMMARY_START}` first", synth)
        self.assertLess(synth.index("0. **Summary**"), synth.index("1. **Final Answer**"))


class CliOutputTests(unittest.TestCase):
    def _run(self, summary, extra=()):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"state_dir": tmp}), encoding="utf-8")
            cfg_path.chmod(0o600)
            result = mock.Mock(
                final_answer="FULL ANSWER TEXT\nline 2", summary=summary, incomplete_reason="", artifact_dir="/tmp/run-9",
                run_id="pr-x", packet_sha256="0" * 64, complete=True, adversarial={"status": "completed"},
            )
            stdout = io.StringIO()
            with mock.patch.object(cli, "run_peer_review", return_value=result), mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("PEER_REVIEW_NESTED", None)
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                    code = cli.main(["--config", str(cfg_path), "run", "--task", "t", "--no-progress", *extra])
            self.assertEqual(code, 0)
            return stdout.getvalue()

    def test_default_prints_summary_and_path(self):
        out = self._run("Verdict: fine.")
        self.assertIn("Verdict: fine.", out)
        self.assertIn("Full answer (2 lines, every finding with its outcome): /tmp/run-9/final_answer.md", out)
        self.assertNotIn("FULL ANSWER TEXT", out)

    def test_full_flag_prints_everything(self):
        out = self._run("Verdict: fine.", extra=("--full",))
        self.assertIn("FULL ANSWER TEXT", out)
        self.assertNotIn("Full answer (", out)

    def test_answer_without_summary_is_printed_in_full(self):
        self.assertIn("FULL ANSWER TEXT", self._run(""))
        self.assertIn("FULL ANSWER TEXT", self._run("   "))


FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
open(sys.argv[0] + ".argv", "w", encoding="utf-8").write(json.dumps(sys.argv[1:]))
print("seat answer")
"""


class ClaudeSeatTests(unittest.TestCase):
    def test_read_only_seat_runs_without_user_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "claude"
            fake.write_text(FAKE_CLAUDE, encoding="utf-8")
            os.chmod(fake, stat.S_IRWXU)
            cfg = default_config()
            cfg["state_dir"] = tmp
            cfg["providers"] = {"anthropic": {"cli_type": "claude", "binary": str(fake)}}
            response = invoke_model(
                provider="anthropic", backend="cli", model_id="opus", effort="high", prompt="Review.", config=cfg
            )
            argv = json.loads(Path(str(fake) + ".argv").read_text(encoding="utf-8"))
        self.assertEqual(response.text, "seat answer")
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"disableAllHooks": True})
        self.assertNotIn("Review.", argv)  # the prompt travels on stdin


if __name__ == "__main__":
    unittest.main()
