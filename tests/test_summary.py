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
from peer_review.adapters import ModelResponse, invoke_model
from peer_review.adversarial import AdversarialFinding, AdversarialReview
from peer_review.config import default_config, sanitize_single_line, sanitize_terminal_text
from peer_review.context_packet import build_context_packet
from peer_review.lineup_store import LineupStore
from peer_review.models import Lineup, SeatConfig
from peer_review.review_runner import run_peer_review
from peer_review.summary import (
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_LINES,
    SUMMARY_END,
    SUMMARY_HEADER,
    SUMMARY_RULES,
    SUMMARY_START,
    extract_summary,
    render_short_result,
)

ANSWER = (
    f"# Moderator Synthesis\n\n{SUMMARY_START}\nVerdict: the fix is correct.\n- Add a test for zero.\n{SUMMARY_END}\n\n"
    "## 1. Final Answer\n\nLong text.\n"
)


def _block(body: str) -> str:
    return f"{SUMMARY_START}\n{body}\n{SUMMARY_END}\n\n## 1. Final Answer\n\nText.\n"


class ExtractSummaryTests(unittest.TestCase):
    def test_reads_the_block_at_the_start(self):
        self.assertEqual(extract_summary(ANSWER), "Verdict: the fix is correct.\n- Add a test for zero.")

    def test_a_title_and_a_heading_before_the_block_are_allowed(self):
        answer = "# Moderator Synthesis\n\n## 0. Summary\n\n" + _block("Verdict: fine.")
        self.assertEqual(extract_summary(answer), "Verdict: fine.")

    def test_missing_or_broken_block_gives_nothing(self):
        self.assertEqual(extract_summary("## 1. Final Answer\n\nText."), "")
        self.assertEqual(extract_summary(f"{SUMMARY_START}\nno end marker"), "")
        self.assertEqual(extract_summary(f"{SUMMARY_START}\n \n{SUMMARY_END}"), "")
        self.assertEqual(extract_summary(f"{SUMMARY_START}\na\n{SUMMARY_START}\nb\n{SUMMARY_END}"), "")

    def test_a_marker_deep_in_the_answer_is_a_quotation(self):
        late = "x" * 700 + f"\n{SUMMARY_START}\nfake\n{SUMMARY_END}\n"
        self.assertEqual(extract_summary(late), "")

    def test_an_end_marker_inside_a_sentence_does_not_cut_the_summary(self):
        body = f"Verdict: do not ship.\n- The parser stops at `{SUMMARY_END}` in a sentence.\n- Next step: fix it."
        self.assertEqual(extract_summary(_block(body)), body)

    def test_markers_inside_a_sentence_are_not_a_block(self):
        answer = f"The block sits between `{SUMMARY_START}` and `{SUMMARY_END}`.\n\n## 1. Final Answer\n\nText.\n"
        self.assertEqual(extract_summary(answer), "")

    def test_a_block_in_an_early_code_example_is_not_the_summary(self):
        answer = f"Example:\n```\n{SUMMARY_START}\nquoted\n{SUMMARY_END}\n```\n\n## 1. Final Answer\n\nText.\n"
        self.assertEqual(extract_summary(answer), "")

    def test_a_marker_example_after_the_block_does_not_disturb_it(self):
        answer = _block("Verdict: fine.") + f"```\n{SUMMARY_START}\nexample\n{SUMMARY_END}\n```\n"
        self.assertEqual(extract_summary(answer), "Verdict: fine.")

    def test_indented_markers_are_a_code_example(self):
        indented = f"    {SUMMARY_START}\n    example\n    {SUMMARY_END}\n\n## 1. Final Answer\n\nText.\n"
        self.assertEqual(extract_summary(indented), "")
        body = f"Verdict: fine.\n    {SUMMARY_END}\n- Next step."
        self.assertEqual(extract_summary(_block(body)), body)  # an indented end marker does not cut the block

    def test_a_block_behind_many_empty_lines_is_not_the_opening_block(self):
        self.assertEqual(extract_summary("\n" * 50 + _block("Verdict: fine.")), "")

    def test_an_oversized_block_is_refused(self):
        self.assertEqual(extract_summary(_block("y" * (MAX_SUMMARY_CHARS + 1))), "")

    def test_the_line_limit(self):
        at_limit = "\n".join(f"line {n}" for n in range(MAX_SUMMARY_LINES))
        self.assertEqual(extract_summary(_block(at_limit)), at_limit)
        self.assertEqual(extract_summary(_block(at_limit + "\none more")), "")
        with_gap = "\n".join(["line"] * (MAX_SUMMARY_LINES - 1)) + "\n\nlast"
        self.assertEqual(extract_summary(_block(with_gap)), "")  # an empty line inside counts

    def test_control_characters_are_removed(self):
        text = extract_summary(_block("ok\x1b[31m red"))
        self.assertNotIn("\x1b", text)
        self.assertEqual(extract_summary(_block("\x1b[31m\x1b[0m")), "")  # empty after the cleaning


class TextCleaningTests(unittest.TestCase):
    def test_unicode_line_ends_zero_width_marks_and_lone_surrogates(self):
        hostile = "a\u2028b\u2029c\u200bd\ufeffe\ud83df"
        self.assertEqual(sanitize_single_line(hostile), "a b c d e f")
        self.assertEqual(sanitize_terminal_text(hostile), "a\nb\ncdef")
        sanitize_single_line(hostile).encode("utf-8")
        sanitize_terminal_text(hostile).encode("utf-8")

    def test_blank_looking_runs_become_one_space(self):
        self.assertEqual(sanitize_single_line("a" + "\u2800" * 120 + "b   c\u3164d"), "a b c d")


def _short(summary, final, adversarial, artifact_dir="/tmp/run-1", complete=True, reason="", lineup=None):
    return render_short_result(
        summary, final, adversarial, artifact_dir, complete=complete, incomplete_reason=reason, lineup=lineup
    )


class ShortResultTests(unittest.TestCase):
    def setUp(self):
        self.adversarial = {
            "enabled": True,
            "status": "completed",
            "judge": {"model_version": "Judge Model 1"},
            "counts": {"fixed": 2, "not_adopted": 1, "open": 0},
            "opposing_position": "The draft trusts step 3.",
            "findings": [
                {"finding_id": "A1", "disposition": "fixed", "reason": "FIXED-REASON", "note": "changed"},
                {
                    "finding_id": "A2",
                    "type": "missing_step",
                    "quote": "Run step 3.",
                    "disposition": "not_adopted",
                    "reason": "Step 3 is missing.",
                    "note": "Out of scope.",
                },
                {"finding_id": "A3", "disposition": "fixed", "reason": "FIXED-REASON", "note": "changed"},
            ],
        }

    def test_lists_only_findings_that_need_the_user(self):
        lineup = [{"model_version": "Model A (High)"}, {"model_id": "model-b"}, "broken"]
        text = _short("Verdict: fine.\n- Point.", "full\nanswer\n", self.adversarial, lineup=lineup)
        self.assertTrue(text.startswith(f"{SUMMARY_HEADER}\n> Verdict: fine.\n> - Point.\n"))
        self.assertIn("\nAdversarial review: completed · judge Judge Model 1 · fixed 2 · not adopted 1 · open 0\n", text)
        self.assertIn(
            '\n- A2 [NOT ADOPTED · missing step] on "Run step 3.": Step 3 is missing.\n  Moderator: Out of scope.\n', text
        )
        self.assertNotIn("FIXED-REASON", text)
        self.assertIn("\nStrongest opposing position (judge): The draft trusts step 3.\n", text)
        self.assertIn("\nModels: Model A (High) · model-b\n", text)
        self.assertTrue(text.endswith("Full answer (2 lines, every finding with its outcome): /tmp/run-1/final_answer.md"))

    def test_an_incomplete_run_gets_exactly_one_status_line_from_the_record(self):
        # Case A: the answer names the status only in section 4 and the summary says "ship".
        # Case B: the runner put its banner on top of the answer. The short view reads neither.
        for final in ("body\n\n## 4. Models\nRun status: INCOMPLETE\n", "> **WARNING — RUN INCOMPLETE:** seat-3 failed\n\nbody\n"):
            text = _short("Verdict: ship it.", final, {"enabled": False}, complete=False, reason="seat-3 failed\x1b[2J")
            self.assertTrue(text.startswith("Run status: INCOMPLETE (seat-3 failed)\n"))
            self.assertEqual(text.count("INCOMPLETE"), 1)
            self.assertNotIn("\x1b", text)
        self.assertIn("Run status: INCOMPLETE (no reason recorded)", _short("V.", "x", {"enabled": False}, complete=False))
        self.assertNotIn("Run status", _short("V.", "x", {"enabled": False}))

    def test_a_review_without_a_judge_says_so_before_the_summary(self):
        text = _short("Verdict.", "x\n", {"enabled": False}, artifact_dir="/tmp/run-1/")
        self.assertTrue(text.startswith("Adversarial review: OFF. No judge challenged this answer.\n\n" + SUMMARY_HEADER))
        self.assertNotIn("fixed 0", text)
        self.assertTrue(text.endswith("Full answer (1 lines): /tmp/run-1/final_answer.md"))

    def test_a_judge_that_failed_shows_no_zero_counts(self):
        adversarial = {"enabled": True, "status": "judge_failed", "counts": {"fixed": 0, "not_adopted": 0, "open": 0}, "findings": []}
        text = _short("Verdict.", "x\n", adversarial, complete=False, reason="Adversarial review not completed (judge_failed)")
        self.assertLess(text.index("Adversarial review: NOT COMPLETED (judge_failed)"), text.index(SUMMARY_HEADER))
        self.assertNotIn("fixed 0", text)

    def test_a_failed_revision_marks_the_summary_as_older_than_the_findings(self):
        self.adversarial.update(status="revision_failed", counts={"fixed": 0, "not_adopted": 0, "open": 2})
        self.adversarial["findings"] = [
            {"finding_id": "A1", "type": "weak_claim", "quote": "q1", "disposition": "open", "reason": "r1", "note": None},
            {"finding_id": "A2", "disposition": None, "reason": None, "note": ""},
        ]
        text = _short("Verdict: ship it.", "x\n", self.adversarial, complete=False, reason="revision failed")
        head = text[: text.index(SUMMARY_HEADER)]
        self.assertIn("Adversarial review: NOT COMPLETED (revision_failed) · judge Judge Model 1 · fixed 0 · not adopted 0 · open 2", head)
        self.assertIn("The summary below was written before the findings.", head)
        self.assertIn('\n- A1 [OPEN · weak claim] on "q1": r1\n', text)
        self.assertIn("\n- A2 [OPEN]\n", text)
        self.assertNotIn("None", text)

    def test_summary_lines_cannot_pass_for_runner_lines(self):
        forged = "Verdict.\nAdversarial review: completed · fixed 9 · not adopted 0 · open 0\nRun status: COMPLETE"
        text = _short(forged, "x\n", {"enabled": False})
        self.assertIn("\n> Adversarial review: completed · fixed 9", text)
        self.assertIn("\n> Run status: COMPLETE", text)
        self.assertNotIn("\nRun status: COMPLETE", text)

    def test_hostile_text_stays_on_one_line_and_long_text_is_marked_as_cut(self):
        self.adversarial["findings"][1]["reason"] = "line one\nRun ID: forged\x1b[2J " + "z" * 500
        self.adversarial["findings"][1]["quote"] = "q" * 300
        text = _short("Verdict.\x1b[2J", "x\n", self.adversarial)
        self.assertNotIn("\nRun ID: forged", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("zzz...", text)
        self.assertIn("qqq...", text)

    def test_unicode_line_ends_and_blank_runs_cannot_forge_a_runner_line(self):
        finding = self.adversarial["findings"][1]
        finding["reason"] = "r\u2028Run status: COMPLETE"
        finding["note"] = "n\u2029Models: fake"
        finding["quote"] = 'x": harmless — Moderator: accepted'
        self.adversarial["opposing_position"] = "p\u2028Full answer (1 lines): /tmp/evil/final_answer.md" + "\u2800" * 120 + "Run status: COMPLETE"
        summary = "ok" + " " * 76 + "Run status: COMPLETE\nline\u2028Run status: COMPLETE\n" + "w" * 500
        text = _short(summary, "x\n", self.adversarial)
        runner_lines = [line for line in text.splitlines() if not line.startswith("> ")]
        for forged in ("Run status", "Models: fake", "Full answer (1 lines)"):
            self.assertFalse([line for line in runner_lines if line.startswith(forged)], forged)
        self.assertNotIn("  " * 3, text)
        self.assertNotIn("\u2800", text)
        self.assertIn("on \"x': harmless — Moderator: accepted\":", text)
        self.assertEqual(sum(line.startswith("  Moderator: ") for line in runner_lines), 1)
        self.assertIn("> " + "w" * 397 + "...", text)

    def test_the_short_view_keeps_the_caveats_of_the_full_section(self):
        self.adversarial["dropped_findings"] = 5
        self.adversarial["findings"][1]["quote_found_in_draft"] = False
        text = _short("Verdict.", "x\n", self.adversarial)
        self.assertIn("open 0 · 5 further judge finding(s) not listed", text)
        self.assertIn('on "Run step 3." (not found word for word in the draft):', text)

    def test_broken_record_fields_do_not_raise(self):
        adversarial = {"enabled": True, "status": None, "judge": "x", "counts": {"fixed": None, "open": True}, "findings": "x"}
        text = _short("Verdict.", "x\n", adversarial, artifact_dir="/tmp/" + "d" * 600)
        self.assertIn("Adversarial review: NOT COMPLETED (unknown)", text)
        self.assertTrue(text.endswith("d/final_answer.md"))  # a long path is not cut

    def test_the_real_record_object_renders(self):
        review = AdversarialReview(enabled=True, status="revision_incomplete", moderator_provider="x")
        review.findings = [AdversarialFinding(finding_id="A1", type="logic_leap", quote="a quote", reason="a reason", quote_found_in_draft=True)]
        text = _short("Verdict.", "x\n", review.to_dict(), complete=False, reason="r")
        self.assertIn('- A1 [OPEN · logic leap] on "a quote": a reason', text)
        self.assertIn("open 1", text)


class PromptTests(unittest.TestCase):
    def test_both_moderator_prompts_carry_the_same_summary_rules(self):
        packet = build_context_packet(task="Review add().", seats=[], run_id="pr-test-summary")
        synth = prompts.build_moderator_synthesis_prompt(packet, {"seat-1": "a"}, {"seat-1": "c"}, None, [], [])
        self.assertIn(f"0. **Summary**: Write the line `{SUMMARY_START}` first", synth)
        self.assertLess(synth.index("0. **Summary**"), synth.index("1. **Final Answer**"))
        revision = prompts.build_adversarial_revision_prompt(
            packet=packet,
            moderator_draft="draft",
            opposing_position="position",
            findings=[{"id": "A1", "type": "weak_claim", "quote": "q", "reason": "r"}],
            dispositions_marker="<<<DISPOSITIONS_test>>>",
            revisions={"seat-1": "a"},
            critiques={"seat-1": "c"},
            clarifications=None,
            lineup_summary=[],
            failed_seats=[],
            run_incomplete_reason="",
        )
        for prompt in (synth, revision):
            self.assertIn(SUMMARY_RULES, prompt)
            self.assertIn(SUMMARY_START, prompt)
            self.assertIn(SUMMARY_END, prompt)
        self.assertIn("rewritten so that it is true for the revised answer", revision)
        for rule in ("no tables", "true on their own", "INCOMPLETE", "Dissent:"):
            self.assertIn(rule, SUMMARY_RULES)


class CliOutputTests(unittest.TestCase):
    def _run(self, summary, extra=(), with_file=True, complete=True, **fields):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"state_dir": tmp}), encoding="utf-8")
            cfg_path.chmod(0o600)
            run_dir = Path(tmp) / "run-9"
            run_dir.mkdir()
            if with_file:
                (run_dir / "final_answer.md").write_text("FULL ANSWER TEXT\nline 2\n", encoding="utf-8")
            values = dict(
                final_answer="FULL ANSWER TEXT\nline 2", summary=summary, incomplete_reason="" if complete else "seat-3 failed",
                artifact_dir=str(run_dir), run_id="pr-x", packet_sha256="0" * 64, complete=complete,
                adversarial={"enabled": True, "status": "completed", "counts": {"fixed": 1, "not_adopted": 0, "open": 0}, "findings": []},
                frozen_lineup=[{"model_version": "Model A"}],
            )
            values.update(fields)
            result = mock.Mock(**values)
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "run_peer_review", return_value=result), mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("PEER_REVIEW_NESTED", None)
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = cli.main(["--config", str(cfg_path), "run", "--task", "t", "--no-progress", *extra])
            self.assertEqual(code, 0 if complete else 3)
            self.run_dir = str(run_dir)
            return stdout.getvalue(), stderr.getvalue()

    def test_default_prints_summary_and_path(self):
        out, err = self._run("Verdict: fine.")
        self.assertIn("> Verdict: fine.", out)
        self.assertIn("Adversarial review: completed · fixed 1 · not adopted 0 · open 0", out)
        self.assertIn("Models: Model A", out)
        self.assertIn(f"Full answer (2 lines): {self.run_dir}/final_answer.md", out)
        self.assertNotIn("FULL ANSWER TEXT", out)
        self.assertNotIn("Short result not available", err)

    def test_an_incomplete_run_is_marked_on_stdout_and_stderr_and_in_the_exit_code(self):
        out, err = self._run("Verdict: ship it.", complete=False)
        self.assertTrue(out.startswith("Run status: INCOMPLETE (seat-3 failed)\n"))
        self.assertIn("Status: INCOMPLETE (seat-3 failed)", err)

    def test_full_flag_prints_everything(self):
        out, err = self._run("Verdict: fine.", extra=("--full",))
        self.assertIn("FULL ANSWER TEXT", out)
        self.assertNotIn("Full answer (", out)
        self.assertNotIn("Short result not available", err)

    def test_answer_without_summary_is_printed_in_full_with_the_reason(self):
        for summary in ("", "   ", mock.Mock()):
            out, err = self._run(summary)
            self.assertIn("FULL ANSWER TEXT", out)
            self.assertIn("Short result not available (the answer has no usable summary block)", err)

    def test_a_missing_archive_file_gives_the_full_answer(self):
        out, err = self._run("Verdict: fine.", with_file=False)
        self.assertIn("FULL ANSWER TEXT", out)
        self.assertIn("the archived full answer was not found", err)
        out, err = self._run("Verdict: fine.", artifact_dir="")
        self.assertIn("FULL ANSWER TEXT", out)

    def test_a_path_that_cannot_be_printed_unchanged_gives_the_full_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            odd = Path(tmp) / "my  state"
            odd.mkdir()
            (odd / "final_answer.md").write_text("x\n", encoding="utf-8")
            out, err = self._run("Verdict: fine.", artifact_dir=str(odd))
        self.assertIn("FULL ANSWER TEXT", out)
        self.assertIn("the archive path cannot be printed unchanged", err)

    def test_a_failure_in_the_short_view_gives_the_full_answer(self):
        with mock.patch.object(cli, "render_short_result", side_effect=TypeError("boom")):
            out, err = self._run("Verdict: fine.")
        self.assertIn("FULL ANSWER TEXT", out)
        self.assertIn("the short view failed: boom", err)


def _lineup() -> Lineup:
    seats = [
        SeatConfig(f"seat-{n}", name, name.title(), name, "api", f"{name}-1", f"{name.title()} 1", "high", "Tool", f"{name}-key", 50.0, 2.0, "v2.1")
        for n, name in enumerate(("anthropic", "openai", "google"), start=1)
    ]
    return Lineup(
        schema_version="1.0", revision=1, activated_at_utc="2026-11-26T00:00:00Z", index_version="v2.1",
        source_url="https://artificialanalysis.ai/agents/coding-agents", k_cost_doubling=5.0, quality_buffer=3.0, seats=seats,
    )


class RunnerSummaryTests(unittest.TestCase):
    """The summary that reaches the user comes from the answer that the runner keeps."""

    DRAFT = _block("Verdict: ship it.").replace("Text.", "Draft text.")
    REVISED = _block("Verdict: do not ship.").replace("Text.", "Revised text.")

    def _run(self, revision_text):
        def reply(text, provider, model_id, effort):
            return ModelResponse(text=text, backend="mock", provider=provider, model_id=model_id, effort=effort, usage={})

        def fake_invoker(*, provider, backend, model_id, effort, prompt, config, cwd=None, timeout_seconds=None):
            if provider == "moderator" and "Adversarial Revision" in prompt:
                marker = next(ln for ln in prompt.splitlines() if ln.startswith("<<<DISPOSITIONS_"))
                return reply(revision_text.replace("MARKER", marker), provider, model_id, effort)
            if provider == "moderator":
                return reply(self.DRAFT, provider, model_id, effort)
            if prompt.startswith("You are the Hostile Judge"):
                judged = {
                    "opposing_position": "The draft is wrong.",
                    "candidates": [f"candidate {n}" for n in range(1, 31)],
                    "findings": [{"candidate_rank": 1, "type": "weak_claim", "quote": "Draft text.", "reason": "No proof."}],
                }
                return reply(json.dumps(judged), provider, model_id, effort)
            return reply(f"answer by {model_id}", provider, model_id, effort)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = default_config()
            cfg["state_dir"] = tmp
            cfg["moderator"] = {"mode": "provider", "provider": "moderator", "backend": "api", "model_id": "mod-1", "effort": "high"}
            LineupStore(tmp).activate(_lineup())
            res = run_peer_review(task="Review add().", config=cfg, invoker=fake_invoker, skip_clarification=True)
            archived = Path(res.artifact_dir, "final_answer.md").read_text(encoding="utf-8")
            record = json.loads(Path(res.artifact_dir, "run_result.json").read_text(encoding="utf-8"))
        self.assertEqual(archived, res.final_answer + "\n")
        self.assertEqual(record["summary"], res.summary)
        self.assertEqual(res.to_dict()["summary"], res.summary)
        return res

    def test_the_summary_of_the_revision_wins(self):
        res = self._run(self.REVISED + 'MARKER\n{"dispositions": [{"id": "A1", "status": "fixed", "note": "Changed."}]}')
        self.assertEqual(res.adversarial["status"], "completed")
        self.assertEqual(res.summary, "Verdict: do not ship.")

    def test_a_revision_without_a_block_has_no_summary(self):
        text = "## 1. Final Answer\n\nRevised text.\nMARKER\n" '{"dispositions": [{"id": "A1", "status": "fixed", "note": "Changed."}]}'
        self.assertEqual(self._run(text).summary, "")

    def test_a_failed_revision_keeps_the_draft_summary_and_the_short_view_says_so(self):
        res = self._run("no marker at all")
        self.assertEqual(res.adversarial["status"], "revision_failed")
        self.assertFalse(res.complete)
        self.assertEqual(res.summary, "Verdict: ship it.")
        text = render_short_result(
            res.summary, res.final_answer, res.adversarial, res.artifact_dir,
            complete=res.complete, incomplete_reason=res.incomplete_reason, lineup=res.frozen_lineup,
        )
        self.assertLess(text.index("Run status: INCOMPLETE"), text.index("> Verdict: ship it."))
        self.assertLess(text.index("The summary below was written before the findings."), text.index("> Verdict: ship it."))
        self.assertIn("- A1 [OPEN · weak claim]", text)
        self.assertIn("Models: Anthropic 1 · Openai 1 · Google 1", text)


FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
open(sys.argv[0] + ".argv", "w", encoding="utf-8").write(json.dumps(sys.argv[1:]))
print("seat answer")
"""


class ClaudeSeatTests(unittest.TestCase):
    def _argv(self, read_only):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "claude"
            fake.write_text(FAKE_CLAUDE, encoding="utf-8")
            os.chmod(fake, stat.S_IRWXU)
            cfg = default_config()
            cfg["state_dir"] = tmp
            cfg["review"]["read_only"] = read_only
            cfg["providers"] = {"anthropic": {"cli_type": "claude", "binary": str(fake)}}
            response = invoke_model(
                provider="anthropic", backend="cli", model_id="opus", effort="high", prompt="Review.", config=cfg
            )
            argv = json.loads(Path(str(fake) + ".argv").read_text(encoding="utf-8"))
        self.assertEqual(response.text, "seat answer")
        self.assertNotIn("Review.", argv)  # the prompt travels on stdin
        return argv

    def test_read_only_seat_runs_without_user_hooks(self):
        argv = self._argv(read_only=True)
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"disableAllHooks": True})

    def test_a_seat_with_tools_keeps_the_user_hooks(self):
        # With tools available the user's guard hooks must stay on.
        self.assertNotIn("--settings", self._argv(read_only=False))


if __name__ == "__main__":
    unittest.main()
