"""Tests for the Fence Rule (fourth finding type) and the long candidate list of the judge (default: on)."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from peer_review import cli
from peer_review.adversarial import (
    LONG_LIST_FILENAME,
    UNREADABLE_CANDIDATE,
    AdversarialReview,
    long_list_enabled,
    parse_judge_candidates,
    parse_judge_output,
    parse_judge_reply,
    render_adversarial_section,
)
from peer_review.config import default_config, load_config
from peer_review.lineup_store import LineupStore
from peer_review.review_runner import run_peer_review
from test_adversarial_review import ALL_DISPOSED, DRAFT, REVISED, THREE_FINDINGS, Harness, _lineup, _marker

FENCE_HEAD = "FENCE RULE (Chesterton's Fence)"
FENCE_QUESTION = '"Why does the old thing exist?"'


def _long_output(candidate_count: int = 35, ranks=(2, 17, 31)) -> str:
    quotes = ("The fix is safe for all inputs.", "Caught the sign bug.", "Use `return a + b`.")
    return json.dumps(
        {
            "opposing_position": "The fix is unproven.",
            "candidates": [f"cand {n}" for n in range(1, candidate_count + 1)],
            "findings": [
                {"candidate_rank": rank, "type": "weak_claim", "quote": quote, "reason": f"Reason for rank {rank}."}
                for rank, quote in zip(ranks, quotes)
            ],
        }
    )


def _run(harness: Harness, tmp: str, **kwargs):
    cfg = default_config()
    cfg["state_dir"] = tmp
    cfg["moderator"] = {"mode": "provider", "provider": "anthropic", "backend": "api", "model_id": "mod-1", "effort": "high"}
    cfg["review"].update(kwargs.pop("review", {}))
    LineupStore(tmp).activate(_lineup())
    return run_peer_review(task="Fix the bug in add()", config=cfg, invoker=harness, **kwargs)


class FenceRuleTest(unittest.TestCase):
    def test_solvers_and_moderator_get_the_rule_and_the_judge_gets_the_fourth_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = Harness()
            _run(harness, tmp)
            for stage in ("round1", "revision", "synthesis", "adv_revision"):
                for _, _, prompt in harness.stage_calls(stage):
                    self.assertIn(FENCE_HEAD, prompt, stage)
                    self.assertIn(FENCE_QUESTION, prompt, stage)
                    self.assertIn("`unknown — verify before removing`", prompt, stage)
            judge_prompt = harness.stage_calls("judge")[0][2]
            self.assertIn("exactly these four types", judge_prompt)
            self.assertIn("- `unexamined_fence`: the draft recommends removing, replacing, or disabling", judge_prompt)
            self.assertIn("weak_claim|logic_leap|missing_step|unexamined_fence", judge_prompt)
            self.assertIn("STEP 2 — Collect", judge_prompt)  # default: the long candidate list
        with tempfile.TemporaryDirectory() as tmp:
            harness = Harness()
            _run(harness, tmp, adversarial_short_list=True)
            short_prompt = harness.stage_calls("judge")[0][2]
            self.assertIn("exactly these four types", short_prompt)
            self.assertIn("weak_claim|logic_leap|missing_step|unexamined_fence", short_prompt)
            self.assertNotIn("STEP 2 — Collect", short_prompt)  # short list: findings only
            self.assertNotIn('"candidates"', short_prompt)
            self.assertNotIn("candidate_rank", short_prompt)

    def test_unexamined_fence_finding_is_kept_labelled_and_needs_a_disposition(self) -> None:
        judge = json.dumps(
            {
                "opposing_position": "The old subtraction may be intended.",
                "candidates": [f"cand {n}" for n in range(1, 31)],
                "findings": [
                    {"candidate_rank": 4, "type": "Unexamined-Fence", "quote": "Use `return a + b`.", "reason": "Nobody asked why `a - b` was there."},
                ],
            }
        )
        position, findings, dropped = parse_judge_output(judge, DRAFT)
        self.assertEqual((findings[0].type, dropped), ("unexamined_fence", 0))
        with tempfile.TemporaryDirectory() as tmp:
            harness = Harness(
                judge=lambda provider, prompt: judge,
                revision=lambda prompt: f"{REVISED}\n{_marker(prompt)}\n"
                + json.dumps({"dispositions": [{"id": "A1", "status": "fixed", "note": "Stated the reason: unknown, verify first."}]}),
            )
            res = _run(harness, tmp)
            self.assertTrue(res.complete, res.incomplete_reason)
            self.assertIn("**A1 · Unexamined fence · FIXED**", res.final_answer)
            self.assertEqual(res.adversarial["findings"][0]["type"], "unexamined_fence")


class LongListModeTest(unittest.TestCase):
    def test_long_list_is_the_default_and_the_short_list_is_the_opt_out(self) -> None:
        self.assertIs(default_config()["review"]["adversarial_long_list"], True)
        self.assertTrue(long_list_enabled({}))
        self.assertFalse(long_list_enabled({"review": {"adversarial_long_list": False}}))
        self.assertTrue(long_list_enabled({"review": {"adversarial_long_list": False}}, force_long=True))
        self.assertFalse(long_list_enabled({}, force_short=True))
        for bad in ({"review": {"adversarial_long_list": "false"}}, {"review": {"adversarial_long_list": 0}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                long_list_enabled(bad)
        with self.assertRaises(ValueError):
            long_list_enabled({}, force_long=True, force_short=True)

        with tempfile.TemporaryDirectory() as tmp:
            # No argument and no config key: the judge writes the candidate list.
            res = _run(Harness(), tmp)
            self.assertTrue(res.complete, res.incomplete_reason)
            self.assertTrue(res.adversarial["long_list"])
            self.assertEqual(res.adversarial["long_list_protocol"]["candidate_count"], 35)
            self.assertTrue((Path(res.artifact_dir) / LONG_LIST_FILENAME).exists())
            self.assertIn("- **Long list:** 35 candidate(s).", res.final_answer)
        with tempfile.TemporaryDirectory() as tmp:
            # The compatibility argument switches the list on even when the config says false.
            res = _run(Harness(), tmp, review={"adversarial_long_list": False}, adversarial_long_list=True)
            self.assertTrue(res.adversarial["long_list"])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            _run(Harness(), tmp, adversarial_long_list=True, adversarial_short_list=True)

    def test_short_list_by_argument_and_by_config_runs_without_candidates(self) -> None:
        short_answer = json.dumps({key: value for key, value in THREE_FINDINGS.items() if key != "candidates"})
        for kwargs in ({"adversarial_short_list": True}, {"review": {"adversarial_long_list": False}}):
            for judge_answer in (short_answer, json.dumps(THREE_FINDINGS)):
                with self.subTest(kwargs=kwargs, judge_answer=judge_answer[:40]), tempfile.TemporaryDirectory() as tmp:
                    harness = Harness(judge=lambda provider, prompt, answer=judge_answer: answer)
                    res = _run(harness, tmp, **kwargs)
                    self.assertNotIn("STEP 2 — Collect", harness.stage_calls("judge")[0][2])
                    self.assertTrue(res.complete, res.incomplete_reason)
                    self.assertEqual(res.adversarial["status"], "completed")
                    self.assertEqual(res.adversarial["counts"], {"fixed": 2, "not_adopted": 1, "open": 0})
                    self.assertFalse(res.adversarial["long_list"])
                    self.assertEqual(res.adversarial["candidates"], [])
                    self.assertNotIn("long_list_protocol", res.adversarial)
                    # No rank is kept without the list, also when the judge sends one.
                    self.assertEqual({f["candidate_rank"] for f in res.adversarial["findings"]}, {None})
                    self.assertFalse((Path(res.artifact_dir) / LONG_LIST_FILENAME).exists())
                    self.assertNotIn("Long list", res.final_answer)
                    self.assertNotIn("Candidate rank", res.final_answer)

    def test_no_record_and_no_list_when_the_adversarial_step_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run(Harness(), tmp, skip_adversarial=True, adversarial_long_list=True)
            self.assertEqual(res.adversarial["status"], "disabled")
            self.assertFalse(res.adversarial["long_list"])
            self.assertFalse((Path(res.artifact_dir) / LONG_LIST_FILENAME).exists())

    def test_long_list_run_records_the_rank_of_every_adopted_finding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = Harness(judge=lambda provider, prompt: _long_output())
            res = _run(harness, tmp)  # default: no argument, no config key

            judge_prompt = harness.stage_calls("judge")[0][2]
            self.assertIn("STEP 2 — Collect: List between 30 and 50 candidate defects", judge_prompt)
            self.assertIn("The first ten are what any reviewer would say: keep searching past them.", judge_prompt)
            self.assertIn("Every finding names a different candidate.", judge_prompt)
            self.assertIn("Do not sort, merge, or reorder the list afterwards.", judge_prompt)
            self.assertIn("STEP 3 — Sift: Select the at most 12 strongest candidates", judge_prompt)
            self.assertIn('"candidate_rank": 1', judge_prompt)
            for leaked in ("DEBATE-", "Peer Critique", "Revised Solution"):
                self.assertNotIn(leaked, judge_prompt)
            # The Moderator still handles only the findings, never the candidate list.
            revision_prompt = harness.stage_calls("adv_revision")[0][2]
            self.assertNotIn("cand 5", revision_prompt)
            self.assertNotIn("candidate_rank", revision_prompt)

            self.assertTrue(res.complete, res.incomplete_reason)
            protocol = res.adversarial["long_list_protocol"]
            # ALL_DISPOSED: A1 fixed (rank 2), A2 not adopted (rank 17), A3 fixed (rank 31).
            self.assertEqual(protocol["candidate_count"], 35)
            self.assertTrue(protocol["meets_minimum"])
            self.assertEqual(protocol["first_page_size"], 12)
            self.assertEqual((protocol["selected_total"], protocol["selected_late"], protocol["selected_unranked"]), (3, 2, 0))
            self.assertEqual((protocol["adopted_total"], protocol["adopted_late"], protocol["adopted_unranked"]), (2, 1, 0))
            self.assertEqual(protocol["adopted_ranks"], [2, 31])
            # The three fields of the first record format keep their names and values.
            self.assertEqual(
                [{key: item[key] for key in ("id", "candidate_rank", "disposition")} for item in protocol["findings"]],
                [
                    {"id": "A1", "candidate_rank": 2, "disposition": "fixed"},
                    {"id": "A2", "candidate_rank": 17, "disposition": "not_adopted"},
                    {"id": "A3", "candidate_rank": 31, "disposition": "fixed"},
                ],
            )
            self.assertEqual(
                protocol["findings"],
                [
                    {"id": "A1", "candidate_rank": 2, "disposition": "fixed", "candidate_rank_raw": 2, "rank_issue": "", "earliest_rank": 2},
                    {"id": "A2", "candidate_rank": 17, "disposition": "not_adopted", "candidate_rank_raw": 17, "rank_issue": "", "earliest_rank": 17},
                    {"id": "A3", "candidate_rank": 31, "disposition": "fixed", "candidate_rank_raw": 31, "rank_issue": "", "earliest_rank": 31},
                ],
            )
            self.assertEqual((protocol["late_from_rank"], protocol["not_adopted_total"], protocol["open_total"]), (13, 1, 0))
            self.assertEqual((protocol["valid_for_measurement"], protocol["invalid_reasons"]), (True, []))
            self.assertIn("self-report", protocol["rank_semantics"])

            record = json.loads((Path(res.artifact_dir) / LONG_LIST_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(record["run_id"], res.run_id)
            self.assertEqual(record["packet_sha256"], res.packet_sha256)
            self.assertEqual(record["adversarial_status"], "completed")
            self.assertEqual(record["judge"]["seat_id"], "seat-3")
            self.assertEqual(len(record["candidates"]), 35)
            self.assertEqual(record["adopted_late"], 1)
            self.assertTrue(record["run_complete"])
            self.assertTrue(record["answer_changed"])
            self.assertEqual(
                [(a["seat_id"], a["outcome"], a["candidate_count_raw"]) for a in record["attempts"]],
                [("seat-3", "accepted", 35)],
            )

            final = res.final_answer
            self.assertIn(
                "- **Long list:** 35 candidate(s). From rank 13 or later: 2 of 3 finding(s), "
                "1 of 2 adopted (fixed) finding(s).",
                final,
            )
            # The section says what a rank is and what a late rank does not show.
            self.assertIn("A rank is the judge's own list position (self-report), not an observed order of discovery", final)
            self.assertIn("a late rank does not show that a judge without the list would have missed the point", final)
            self.assertNotIn("Long list check", final)
            self.assertIn("- Candidate rank: 17 of 35", final)
            self.assertIn("**Candidates the judge did not select (listed only", final)
            self.assertIn("- 3. cand 3", final)
            self.assertIn("- 35. cand 35", final)
            for selected in ("- 2. cand 2", "- 17. cand 17", "- 31. cand 31"):
                self.assertNotIn(selected, final)

    def test_invalid_ranks_count_as_unranked_and_short_lists_are_flagged(self) -> None:
        raw = json.dumps(
            {
                "opposing_position": "Unproven.",
                "candidates": ["a", "b", "c"],
                "findings": [
                    {"candidate_rank": "2", "type": "weak_claim", "quote": "q", "reason": "r1"},
                    {"candidate_rank": 0, "type": "weak_claim", "quote": "q", "reason": "r2"},
                    {"candidate_rank": 4, "type": "weak_claim", "quote": "q", "reason": "r3"},
                    {"candidate_rank": True, "type": "weak_claim", "quote": "q", "reason": "r4"},
                    {"candidate_rank": 3, "type": "weak_claim", "quote": "q", "reason": "r5"},
                    {"type": "weak_claim", "quote": "q", "reason": "r6"},
                ],
            }
        )
        candidates = parse_judge_candidates(raw)
        _, findings, _ = parse_judge_output(raw, DRAFT, candidate_count=len(candidates))
        self.assertEqual([f.candidate_rank for f in findings], [None, None, None, None, 3, None])
        # Without long-list mode no rank is ever kept.
        _, plain, _ = parse_judge_output(raw, DRAFT)
        self.assertEqual({f.candidate_rank for f in plain}, {None})

        with tempfile.TemporaryDirectory() as tmp:
            harness = Harness(
                judge=lambda provider, prompt: _long_output(candidate_count=5, ranks=(1, 9, 4)),
            )
            res = _run(harness, tmp, adversarial_long_list=True)
            protocol = res.adversarial["long_list_protocol"]
            self.assertFalse(protocol["meets_minimum"])
            self.assertEqual((protocol["selected_unranked"], protocol["adopted_unranked"], protocol["adopted_late"]), (1, 0, 0))
            self.assertIn("5 candidate(s) (below the minimum of 30)", res.final_answer)
            self.assertIn("- Candidate rank: unknown (the judge named no valid rank)", res.final_answer)

    def test_candidates_are_bounded_sanitized_and_keep_their_positions(self) -> None:
        raw = json.dumps(
            {
                "opposing_position": "x",
                "candidates": ["first\nline token=supersecretvalue123", {"bad": 1}, "", "x" * 500] + [f"c{n}" for n in range(60)],
                "findings": [],
            }
        )
        candidates = parse_judge_candidates(raw)
        self.assertEqual(len(candidates), 50)
        self.assertNotIn("\n", candidates[0])
        self.assertNotIn("supersecretvalue123", candidates[0])
        self.assertEqual(candidates[1:3], [UNREADABLE_CANDIDATE, UNREADABLE_CANDIDATE])
        self.assertLessEqual(len(candidates[3]), 200)
        self.assertEqual(candidates[4], "c0")  # positions did not shift
        for broken in ("no json", json.dumps({"opposing_position": "x", "findings": []}), json.dumps({"candidates": "a, b"})):
            with self.assertRaises(ValueError):
                parse_judge_candidates(broken)

    def test_missing_candidate_list_is_a_judge_failure_and_the_second_rival_is_tried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def judge(provider, prompt):
                if provider == "google":
                    return json.dumps({"opposing_position": "x", "findings": []})  # ignored the long-list format
                return _long_output()

            harness = Harness(judge=judge)
            res = _run(harness, tmp, adversarial_long_list=True)
            self.assertEqual([c[1] for c in harness.stage_calls("judge")], ["google", "openai"])
            self.assertEqual(res.adversarial["judge"]["seat_id"], "seat-2")
            self.assertEqual(res.adversarial["long_list_protocol"]["candidate_count"], 35)
            self.assertEqual([f["stage"] for f in res.failed_seats], ["adversarial_judge"])
            self.assertFalse(res.complete)  # a failed participant always marks the run INCOMPLETE

    def test_long_list_without_findings_still_writes_the_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw = json.dumps({"opposing_position": "Nothing holds.", "candidates": [f"c{n}" for n in range(30)], "findings": []})
            res = _run(Harness(judge=lambda provider, prompt: raw), tmp, adversarial_long_list=True)
            self.assertTrue(res.complete, res.incomplete_reason)
            record = json.loads((Path(res.artifact_dir) / LONG_LIST_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual((record["candidate_count"], record["adopted_total"], record["adopted_late"]), (30, 0, 0))
            self.assertTrue(record["meets_minimum"])
            self.assertIn("- 30. c29", res.final_answer)


QUOTE = "The fix is safe for all inputs."


def _reply(candidates: list, ranks: tuple):
    """Parse a long-list judge answer with one finding per given rank (`...` = no rank field)."""
    findings = []
    for index, rank in enumerate(ranks, start=1):
        item = {"type": "weak_claim", "quote": QUOTE, "reason": f"Reason {index}."}
        if rank is not ...:
            item["candidate_rank"] = rank
        findings.append(item)
    raw = json.dumps({"opposing_position": "Unproven.", "candidates": candidates, "findings": findings})
    return parse_judge_reply(raw, DRAFT, True)


def _review(reply, dispositions: tuple, status: str = "completed") -> AdversarialReview:
    for finding, disposition in zip(reply.findings, dispositions, strict=True):
        finding.disposition = disposition
        finding.note = "A note."
    return AdversarialReview(
        enabled=True,
        status=status,
        judge={"seat_id": "seat-3", "creator": "Google"},
        moderator_provider="anthropic",
        opposing_position=reply.opposing_position,
        findings=reply.findings,
        dropped_findings=reply.dropped_malformed + reply.dropped_over_limit,
        dropped_malformed=reply.dropped_malformed,
        dropped_over_limit=reply.dropped_over_limit,
        long_list=True,
        candidates=reply.candidates,
        candidate_count_raw=reply.candidate_count_raw,
    )


def _cands(count: int) -> list[str]:
    return [f"cand {n}" for n in range(1, count + 1)]


class LongListValidationTest(unittest.TestCase):
    def test_a_rank_named_by_two_findings_is_kept_for_neither(self) -> None:
        reply = _reply(_cands(35), (17, 17, 20))
        self.assertEqual([f.candidate_rank for f in reply.findings], [None, None, 20])
        self.assertEqual([f.candidate_rank_raw for f in reply.findings], [17, 17, 20])
        self.assertEqual([f.rank_issue for f in reply.findings], ["duplicate", "duplicate", ""])
        # Both adopted: the doubled rank is not counted twice as "late", and not once either.
        protocol = _review(reply, ("fixed", "fixed", "fixed")).long_list_protocol()
        self.assertEqual((protocol["adopted_total"], protocol["adopted_late"], protocol["adopted_unranked"]), (3, 1, 2))
        self.assertEqual((protocol["adopted_ranks"], protocol["rank_issues"]), ([20], {"duplicate": 2}))
        self.assertEqual((protocol["valid_for_measurement"], protocol["invalid_reasons"]), (False, ["rank_duplicate"]))
        # Conflict on one rank (one adopted, one not): no finding "wins" the rank.
        protocol = _review(_reply(_cands(35), (17, 17, 20)), ("fixed", "not_adopted", "fixed")).long_list_protocol()
        self.assertEqual((protocol["selected_unranked"], protocol["adopted_unranked"], protocol["adopted_late"]), (2, 1, 1))

        with tempfile.TemporaryDirectory() as tmp:
            # In a run, the record and the rendered section give the same numbers.
            res = _run(Harness(judge=lambda provider, prompt: _long_output(ranks=(17, 17, 31))), tmp)
            self.assertEqual(res.adversarial["status"], "completed")
            record = json.loads((Path(res.artifact_dir) / LONG_LIST_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual((record["selected_late"], record["adopted_late"], record["adopted_total"], record["adopted_ranks"]), (1, 1, 2, [31]))
            final = res.final_answer
            self.assertIn("From rank 13 or later: 1 of 3 finding(s), 1 of 2 adopted (fixed) finding(s).", final)
            self.assertEqual(
                final.count("- Candidate rank: unknown (the judge named no valid rank): more than one finding names this rank; the judge wrote 17"),
                2,
            )
            self.assertIn("- **Long list check:** do not count these numbers as a measurement (rank_duplicate).", final)
            self.assertNotIn("- 17. cand 17", final)  # named by findings, so not "not selected"
            self.assertIn("- 16. cand 16", final)

    def test_a_candidate_text_listed_twice_counts_at_its_first_position(self) -> None:
        candidates = _cands(35)
        candidates[16] = "  CAND   2 "  # rank 17 repeats rank 2 (case and spacing differ)
        reply = _reply(candidates, (17, 30))
        first = reply.findings[0]
        self.assertEqual((first.candidate_rank, first.earliest_rank, first.rank_issue), (17, 2, ""))
        review = _review(reply, ("fixed", "not_adopted"))
        protocol = review.long_list_protocol()
        self.assertEqual(protocol["candidates_duplicate_text"], [[2, 17]])
        # Adopted on rank 17, but the same defect already stood on rank 2: not a late adoption.
        self.assertEqual((protocol["adopted_total"], protocol["adopted_late"], protocol["selected_late"]), (1, 0, 1))
        self.assertEqual((protocol["adopted_ranks"], protocol["adopted_counted_ranks"]), ([17], [2]))
        self.assertEqual(protocol["findings"][0]["earliest_rank"], 2)
        section = render_adversarial_section(review, "0" * 64)
        self.assertIn('- Candidate rank: 17 of 35 · listed as: "CAND 2" · same text as candidate 2, so it counts as rank 2', section)

    def test_empty_and_fully_unreadable_candidate_lists_are_refused(self) -> None:
        for name, candidates in (("empty", []), ("thirty unreadable", [None, {}, False, 0, "", "   "] * 5)):
            raw = json.dumps({"opposing_position": "x", "candidates": candidates, "findings": []})
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    parse_judge_candidates(raw)
                with self.assertRaises(ValueError):
                    parse_judge_reply(raw, DRAFT, True)
                with tempfile.TemporaryDirectory() as tmp:
                    harness = Harness(judge=lambda provider, prompt, raw=raw: raw if provider == "google" else _long_output())
                    res = _run(harness, tmp)
                    # Not "completed without a list": the second rival is tried, the failure is kept.
                    self.assertEqual([c[1] for c in harness.stage_calls("judge")], ["google", "openai"])
                    self.assertEqual(res.adversarial["judge"]["seat_id"], "seat-2")
                    self.assertFalse(res.complete)
                    attempts = res.adversarial["judge_attempts"]
                    self.assertEqual(
                        [(a["outcome"], a["error_kind"], a["candidate_count_raw"]) for a in attempts],
                        [("failed", "output_rejected", len(candidates)), ("accepted", "", 35)],
                    )

    def test_placeholders_do_not_count_towards_the_minimum_and_carry_no_rank(self) -> None:
        candidates = [None] * 29 + _cands(6)  # 35 entries, 6 readable (ranks 30 to 35)
        reply = _reply(candidates, (3, 31))
        self.assertEqual(reply.candidates[:29], [UNREADABLE_CANDIDATE] * 29)
        self.assertEqual([(f.candidate_rank, f.rank_issue) for f in reply.findings], [(None, "placeholder"), (31, "")])
        review = _review(reply, ("fixed", "fixed"))
        protocol = review.long_list_protocol()
        self.assertEqual((protocol["candidate_count"], protocol["candidates_readable"], protocol["meets_minimum"]), (35, 6, False))
        # The finding on the placeholder is adopted, but it is not a "late" adoption.
        self.assertEqual((protocol["adopted_late"], protocol["adopted_unranked"]), (1, 1))
        self.assertEqual(protocol["invalid_reasons"], ["below_minimum", "rank_placeholder"])
        section = render_adversarial_section(review, "0" * 64)
        self.assertIn("- **Long list:** 35 candidate(s), 6 of them readable (below the minimum of 30).", section)
        self.assertIn("the rank points at an unreadable candidate; the judge wrote 3", section)
        self.assertNotIn("- 3. (unreadable entry)", section)

    def test_ranks_beyond_the_cut_outside_the_list_and_non_integers_are_told_apart(self) -> None:
        reply = _reply(_cands(70), (55, 71, 17.0, 50, "7", ...))
        self.assertEqual((len(reply.candidates), reply.candidate_count_raw), (50, 70))
        self.assertEqual(
            [(f.candidate_rank, f.candidate_rank_raw, f.rank_issue) for f in reply.findings],
            [(None, 55, "beyond_cut"), (None, 71, "out_of_range"), (None, "17.0", "not_integer"), (50, 50, ""), (None, "7", "not_integer"), (None, None, "missing")],
        )
        review = _review(reply, ("fixed",) * 6)
        protocol = review.long_list_protocol()
        self.assertEqual((protocol["candidate_count"], protocol["candidate_count_raw"], protocol["candidates_truncated"]), (50, 70, True))
        # The adopted finding on rank 55 is not lost without a trace: it is unranked, with its reason.
        self.assertEqual((protocol["adopted_total"], protocol["adopted_late"], protocol["adopted_unranked"]), (6, 1, 5))
        self.assertEqual(protocol["rank_issues"], {"beyond_cut": 1, "out_of_range": 1, "not_integer": 2, "missing": 1})
        self.assertEqual(
            protocol["invalid_reasons"],
            ["candidates_truncated", "rank_beyond_cut", "rank_missing", "rank_not_integer", "rank_out_of_range"],
        )
        section = render_adversarial_section(review, "0" * 64)
        self.assertIn("- **Long list:** 50 candidate(s). The judge listed 70; the first 50 are kept.", section)
        self.assertIn("the rank lies beyond the 50 stored candidates; the judge wrote 55", section)

    def test_boundaries_of_the_list_length_and_of_the_late_rank(self) -> None:
        for count, meets, truncated, kept in ((29, False, False, 29), (30, True, False, 30), (50, True, False, 50), (51, True, True, 50)):
            with self.subTest(count=count):
                protocol = _review(_reply(_cands(count), ()), ()).long_list_protocol()
                self.assertEqual(
                    (protocol["meets_minimum"], protocol["candidates_truncated"], protocol["candidate_count"], protocol["candidate_count_raw"]),
                    (meets, truncated, kept, count),
                )
                self.assertEqual(protocol["valid_for_measurement"], meets and not truncated)
        # "Late" is rank 13 or later: rank 12 is not late, rank 13 is.
        protocol = _review(_reply(_cands(30), (12, 13)), ("fixed", "fixed")).long_list_protocol()
        self.assertEqual((protocol["first_page_size"], protocol["late_from_rank"]), (12, 13))
        self.assertEqual((protocol["adopted_late"], protocol["adopted_ranks"]), (1, [12, 13]))
        protocol = _review(_reply(_cands(30), (12,)), ("fixed",)).long_list_protocol()
        self.assertEqual(protocol["adopted_late"], 0)

    def test_open_findings_are_counted_apart_from_rejected_ones(self) -> None:
        protocol = _review(_reply(_cands(30), (1, 14, 15, 16)), ("fixed", "not_adopted", "open", "open")).long_list_protocol()
        self.assertEqual((protocol["adopted_total"], protocol["not_adopted_total"], protocol["open_total"]), (1, 1, 2))
        self.assertEqual((protocol["selected_late"], protocol["adopted_late"]), (3, 0))
        # A finding nobody decided is not a rejection: the record is flagged.
        self.assertEqual((protocol["valid_for_measurement"], protocol["invalid_reasons"]), (False, ["open_findings"]))
        protocol = _review(_reply(_cands(30), (1, 14)), ("fixed", "not_adopted")).long_list_protocol()
        self.assertEqual((protocol["valid_for_measurement"], protocol["open_total"]), (True, 0))

    def test_non_text_candidates_are_placeholders_not_the_words_false_or_zero(self) -> None:
        reply = _reply([False, 0, 1.5, ["x"]] + _cands(30), ())
        self.assertEqual(reply.candidates[:4], [UNREADABLE_CANDIDATE] * 4)
        self.assertEqual(reply.candidates[4], "cand 1")


class LongListSwitchTest(unittest.TestCase):
    def test_cli_flags_reach_the_runner_and_exclude_each_other(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"state_dir": tmp}), encoding="utf-8")
            cfg_path.chmod(0o600)
            seen: list[tuple[bool, bool]] = []

            def fake_run(**kwargs):
                seen.append((kwargs["adversarial_long_list"], kwargs["adversarial_short_list"]))
                return mock.Mock(
                    final_answer="ok", incomplete_reason="", artifact_dir=tmp, run_id="pr-x",
                    packet_sha256="0" * 64, complete=True, adversarial={"status": "completed"},
                )

            base = ["--config", str(cfg_path), "run", "--task", "t", "--no-progress"]
            stderr = io.StringIO()
            with mock.patch.object(cli, "run_peer_review", side_effect=fake_run), mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("PEER_REVIEW_NESTED", None)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    self.assertEqual(cli.main(base), 0)
                    self.assertEqual(cli.main(base + ["--short-list"]), 0)
                    self.assertEqual(cli.main(base + ["--long-list"]), 0)  # still accepted
                    with self.assertRaises(SystemExit) as both:
                        cli.main(base + ["--long-list", "--short-list"])
            self.assertEqual(seen, [(False, False), (False, True), (True, False)])
            self.assertEqual(both.exception.code, 2)
            help_out = io.StringIO()
            with contextlib.redirect_stdout(help_out), self.assertRaises(SystemExit):
                cli.main(["run", "--help"])
            self.assertIn("--short-list", help_out.getvalue())
            self.assertIn("--long-list", help_out.getvalue())

    def test_cli_status_note_names_a_missing_list_and_a_flagged_record(self) -> None:
        self.assertEqual(cli._long_list_note({"status": "completed"}), "")
        self.assertEqual(
            cli._long_list_note({"long_list_protocol": {"candidate_count": 0, "invalid_reasons": ["no_candidate_list"]}}),
            " | Long list: no candidate list recorded",
        )
        note = cli._long_list_note(
            {"long_list_protocol": {"candidate_count": 5, "adopted_late": 0, "adopted_total": 2, "first_page_size": 12, "invalid_reasons": ["below_minimum"]}}
        )
        self.assertEqual(
            note,
            " | Long list: 5 candidates, 0 of 2 adopted findings from rank 13 or later (record flagged: see adversarial_long_list.json)",
        )

    def test_config_key_is_validated_and_the_example_configs_carry_the_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"state_dir": tmp, "review": {"adversarial_long_list": "no"}}), encoding="utf-8")
            cfg_path.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(cfg_path)
            cfg_path.write_text(json.dumps({"state_dir": tmp, "review": {"adversarial_long_list": False}}), encoding="utf-8")
            self.assertFalse(long_list_enabled(load_config(cfg_path)))
            cfg_path.write_text(json.dumps({"state_dir": tmp}), encoding="utf-8")
            self.assertTrue(long_list_enabled(load_config(cfg_path)))
        examples = Path(__file__).resolve().parent.parent / "examples"
        for name in ("config.api.example.json", "config.cli.example.json"):
            review = json.loads((examples / name).read_text(encoding="utf-8"))["review"]
            self.assertIs(review["adversarial_long_list"], True, name)


if __name__ == "__main__":
    unittest.main()
